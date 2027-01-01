"""Runner dispatch and native-relay coverage for a scheduled run's reported outcome."""

from __future__ import annotations

import json

import httpx
import pytest

from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas, execute_tool
from omnigent.spec.types import AgentSpec


@pytest.mark.parametrize("spec", [AgentSpec(spec_version=1), None])
def test_native_relay_offers_the_scheduled_run_report(spec: AgentSpec | None) -> None:
    schemas = build_native_relay_tool_schemas(spec)

    report = next(schema for schema in schemas if schema["name"] == "sys_scheduled_run_report")

    assert report["parameters"]["required"] == ["outcome", "reason"]
    assert report["parameters"]["properties"]["outcome"]["enum"] == ["blocked", "failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "posted", "expected"),
    [
        (
            {"outcome": "blocked", "reason": "No read access to the tracker"},
            True,
            {"recorded": True, "run_id": "run_1"},
        ),
        ({"outcome": "done", "reason": "x"}, False, "outcome must be"),
        ({"outcome": "failed", "reason": "two\nlines"}, False, "single line"),
        ({"outcome": "failed", "reason": " "}, False, "requires a 'reason'"),
        ({"outcome": "failed", "reason": "x" * 201}, False, "requires a 'reason'"),
    ],
)
async def test_the_report_posts_only_a_valid_one_line_outcome(
    arguments: dict[str, str], posted: bool, expected: dict[str, object] | str
) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"recorded": True, "run_id": "run_1"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as server_client:
        output = json.loads(
            await execute_tool(
                tool_name="sys_scheduled_run_report",
                arguments=json.dumps(arguments),
                server_client=server_client,
                conversation_id="conv_current",
                agent_spec=AgentSpec(spec_version=1),
            )
        )

    if isinstance(expected, dict):
        assert output == expected
    else:
        assert expected in output["error"]
    assert [(r.url.path, json.loads(r.content)) for r in requests] == (
        [("/v1/sessions/conv_current/scheduled-run-outcome", arguments)] if posted else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        # A server older than the route answers as for any unknown path.
        (
            405,
            {"detail": "Method Not Allowed"},
            {"recorded": False, "reason": "server_unsupported"},
        ),
        (404, {"detail": "Not Found"}, {"recorded": False, "reason": "server_unsupported"}),
        # The route's own 404, for a session the caller can't reach, stays an error.
        (404, {"error": {"code": "not_found", "message": "Session not found"}}, None),
    ],
)
async def test_an_older_server_reports_nothing_recorded(
    status: int, body: dict[str, object], expected: dict[str, object] | None
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(status, json=body)),
        base_url="http://server",
    ) as server_client:
        output = json.loads(
            await execute_tool(
                tool_name="sys_scheduled_run_report",
                arguments=json.dumps({"outcome": "failed", "reason": "The build broke"}),
                server_client=server_client,
                conversation_id="conv_current",
                agent_spec=AgentSpec(spec_version=1),
            )
        )

    if expected is None:
        assert output["error"] == f"sys_scheduled_run_report returned {status}"
    else:
        assert output == expected
