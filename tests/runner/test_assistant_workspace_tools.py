"""Otto's workspace tools: registration, runner dispatch, schemas, and the proxy to the server."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from omnigent.runner.assistant_workspace_tools import ASSISTANT_WORKSPACE_ROUTE_NAMES
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import (
    _NATIVE_RELAY_BUILTIN_TOOLS,
    execute_tool,
    should_dispatch_locally,
)
from omnigent.server.assistant_messages import (
    CARD_ACTIONS_MAX,
    CARD_COMMENT_MAX_CHARS,
    CARD_DO_ACTIONS,
    CARD_FIELDS_MAX,
    CARD_SIGN_OFF_LABELS,
    REF_LABEL_MAX_CHARS,
    TELL_DIRECTIONS,
    TELL_REFS_MAX,
    TELL_TEXT_MAX_CHARS,
)
from omnigent.server.assistant_project_reads import PAGE_MAX
from omnigent.server.assistant_settings import FLAG_REASON_MAX_CHARS
from omnigent.server.assistant_write_limits import (
    LABEL_KEY_MAX_CHARS,
    PROJECT_NAME_MAX_CHARS,
    TICKET_DESCRIPTION_MAX_CHARS,
    TICKET_LABELS_MAX,
    TICKET_TITLE_MAX_CHARS,
)
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent.tools.builtins.assistant_workspace import (
    ASSISTANT_WORKSPACE_TOOL_NAMES,
    ASSISTANT_WORKSPACE_TOOLS,
    PROJECT_READ_PAGE_MAX,
)
from omnigent.tools.manager import ToolManager

_ON = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(assistant=True))
_OFF = AgentSpec(spec_version=1)
_SOURCE = "conv_otto_session"
Handler = Callable[[httpx.Request], httpx.Response]


def _names(spec: AgentSpec) -> set[str]:
    return {schema["function"]["name"] for schema in ToolManager(spec).get_tool_schemas()}


def _client(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")


def _recorder(
    status: int = 200, body: object | None = None
) -> tuple[list[httpx.Request], Handler]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body if body is not None else {"ok": True})

    return seen, handle


async def _run(
    tool_name: str,
    arguments: dict[str, Any] | str,
    handler: Handler,
    *,
    spec: AgentSpec | None = _ON,
) -> str:
    text = arguments if isinstance(arguments, str) else json.dumps(arguments)
    async with _client(handler) as client:
        return await execute_tool(
            tool_name=tool_name,
            arguments=text,
            server_client=client,
            conversation_id=_SOURCE,
            agent_spec=spec,
        )


# Registration and dispatch


def test_the_workspace_tools_register_only_for_an_agent_that_opts_into_the_assistant_group() -> (
    None
):
    assert _names(_ON) >= ASSISTANT_WORKSPACE_TOOL_NAMES
    assert not ASSISTANT_WORKSPACE_TOOL_NAMES & _names(_OFF)


def test_the_tools_have_the_contract_names() -> None:
    assert {
        "assistant_overview",
        "assistant_project_read",
        "assistant_needs_you",
        "assistant_flag",
        "assistant_unflag",
        "assistant_set_notifications",
        "tell_person",
        "assistant_propose",
        "assistant_project_create",
        "assistant_ticket_create",
        "assistant_ticket_update",
        "assistant_role_session_open",
        "assistant_sessions_archive",
        "assistant_sign_off",
        "assistant_answer_prompt",
        "assistant_mandate_proposal",
        "assistant_session_mode",
    } == ASSISTANT_WORKSPACE_TOOL_NAMES
    assert ASSISTANT_WORKSPACE_ROUTE_NAMES == ASSISTANT_WORKSPACE_TOOL_NAMES


def test_the_runner_dispatches_them_only_for_the_opted_in_agent() -> None:
    for name in ASSISTANT_WORKSPACE_TOOL_NAMES:
        assert should_dispatch_locally(name, _ON), name
        assert not should_dispatch_locally(name, _OFF), name
        assert not should_dispatch_locally(name, None), name
    assert ASSISTANT_WORKSPACE_TOOL_NAMES <= _NATIVE_RELAY_BUILTIN_TOOLS


async def test_an_agent_without_the_group_gets_no_request_for_the_workspace_tools() -> None:
    seen, handler = _recorder()

    await _run("assistant_overview", {}, handler, spec=_OFF)

    assert seen == []


# Schemas, pinned to the server's bounds


def _parameters(name: str) -> dict[str, Any]:
    (tool,) = [tool for tool in ASSISTANT_WORKSPACE_TOOLS if tool.name() == name]
    return tool().get_schema()["function"]["parameters"]


def test_every_schema_takes_only_its_named_arguments() -> None:
    for tool in ASSISTANT_WORKSPACE_TOOLS:
        schema = tool().get_schema()["function"]
        assert schema["name"] == tool.name()
        assert schema["parameters"]["type"] == "object"
        assert schema["parameters"]["additionalProperties"] is False


def test_the_schema_bounds_match_the_server_bounds() -> None:
    assert PROJECT_READ_PAGE_MAX == PAGE_MAX
    project_read = _parameters("assistant_project_read")["properties"]["limit"]
    assert project_read["maximum"] == PAGE_MAX
    flag_reason = _parameters("assistant_flag")["properties"]["reason"]
    assert flag_reason["maxLength"] == FLAG_REASON_MAX_CHARS
    tell = _parameters("tell_person")["properties"]
    assert tell["text"]["maxLength"] == TELL_TEXT_MAX_CHARS
    assert tell["refs"]["maxItems"] == TELL_REFS_MAX
    assert tell["refs"]["items"]["properties"]["direction"]["enum"] == list(TELL_DIRECTIONS)
    assert tell["refs"]["items"]["properties"]["label"]["maxLength"] == REF_LABEL_MAX_CHARS
    card = _parameters("assistant_propose")["properties"]
    assert card["fields"]["maxItems"] == CARD_FIELDS_MAX
    assert card["actions"]["maxItems"] == CARD_ACTIONS_MAX
    person_action = card["do"]["properties"]
    assert person_action["action"]["enum"] == list(CARD_DO_ACTIONS)
    assert person_action["label"]["enum"] == list(CARD_SIGN_OFF_LABELS)
    assert person_action["text"]["maxLength"] == CARD_COMMENT_MAX_CHARS
    project_name = _parameters("assistant_project_create")["properties"]["name"]
    assert project_name["maxLength"] == PROJECT_NAME_MAX_CHARS
    ticket = _parameters("assistant_ticket_create")["properties"]
    assert ticket["title"]["maxLength"] == TICKET_TITLE_MAX_CHARS
    assert ticket["description"]["maxLength"] == TICKET_DESCRIPTION_MAX_CHARS
    assert ticket["labels"]["maxItems"] == TICKET_LABELS_MAX
    assert ticket["labels"]["items"]["properties"]["key"]["maxLength"] == LABEL_KEY_MAX_CHARS


def test_the_required_arguments_are_the_contract_arguments() -> None:
    assert _parameters("assistant_project_read")["required"] == ["project", "view"]
    assert _parameters("assistant_flag")["required"] == ["ref", "reason"]
    assert _parameters("assistant_unflag")["required"] == ["id"]
    assert _parameters("tell_person")["required"] == ["text"]
    assert _parameters("assistant_propose")["required"] == ["kind", "title"]


# The proxy


async def test_overview_and_needs_you_are_read_with_the_source_session() -> None:
    seen, handler = _recorder()

    overview = await _run("assistant_overview", {}, handler)
    needs_you = await _run("assistant_needs_you", {"limit": 5}, handler)

    assert json.loads(overview) == {"ok": True}
    assert json.loads(needs_you) == {"ok": True}
    assert [(r.method, r.url.path) for r in seen] == [
        ("GET", "/v1/assistant/agent/overview"),
        ("GET", "/v1/assistant/agent/needs-you"),
    ]
    assert seen[0].headers[ORCHESTRATION_SOURCE_HEADER] == _SOURCE
    assert seen[1].url.params["limit"] == "5"


async def test_a_project_read_sends_its_arguments_as_query_parameters() -> None:
    seen, handler = _recorder()

    await _run(
        "assistant_project_read",
        {"project": "Board", "view": "tickets", "stage_id": "todo", "limit": 10, "evil": "x"},
        handler,
    )

    (request,) = seen
    assert request.url.path == "/v1/assistant/agent/project"
    assert dict(request.url.params) == {
        "project": "Board",
        "view": "tickets",
        "stage_id": "todo",
        "limit": "10",
    }


async def test_writes_send_only_their_named_fields_as_json() -> None:
    seen, handler = _recorder()

    await _run(
        "assistant_flag",
        {"ref": {"kind": "project", "id": "p1"}, "reason": "Look", "extra": True},
        handler,
    )
    await _run("assistant_unflag", {"id": "flagged:project:p1"}, handler)
    await _run(
        "assistant_set_notifications", {"sound": True, "quiet_hours": {"enabled": False}}, handler
    )
    await _run(
        "tell_person",
        {
            "text": "Done.",
            "refs": [{"direction": "from", "label": "x", "mail_seq": 3}],
            "extra": 1,
        },
        handler,
    )
    sign_off = {"action": "sign_off", "project": "p1", "ticket": "t1", "label": "risk-ok"}
    await _run("assistant_propose", {"kind": "you_do_it", "title": "Go", "do": sign_off}, handler)

    methods_and_paths = [(r.method, r.url.path) for r in seen]
    assert methods_and_paths == [
        ("POST", "/v1/assistant/agent/flags"),
        ("POST", "/v1/assistant/agent/unflag"),
        ("PATCH", "/v1/assistant/agent/notifications"),
        ("POST", "/v1/assistant/agent/tell"),
        ("POST", "/v1/assistant/agent/propose"),
    ]
    bodies = [json.loads(r.content) for r in seen]
    assert bodies[0] == {"ref": {"kind": "project", "id": "p1"}, "reason": "Look"}
    assert bodies[1] == {"id": "flagged:project:p1"}
    assert bodies[2] == {"sound": True, "quiet_hours": {"enabled": False}}
    assert bodies[3] == {
        "text": "Done.",
        "refs": [{"direction": "from", "label": "x", "mail_seq": 3}],
    }
    assert bodies[4] == {"kind": "you_do_it", "title": "Go", "do": sign_off}
    assert all(r.headers[ORCHESTRATION_SOURCE_HEADER] == _SOURCE for r in seen)


async def test_a_refusal_is_returned_as_a_tool_error_with_its_status_and_detail() -> None:
    _, handler = _recorder(status=403, body={"error": {"message": "Only Otto"}})

    out = json.loads(await _run("assistant_overview", {}, handler))

    assert out["error"] == "assistant_overview refused (403)"
    assert out["detail"] == {"error": {"message": "Only Otto"}}


async def test_a_missing_route_says_the_tools_are_not_on_this_server() -> None:
    _, handler = _recorder(status=404, body={"error": {"message": "Not found."}})

    out = json.loads(await _run("assistant_needs_you", {}, handler))

    assert "not available on this server" in out["error"]


async def test_a_lost_answer_from_tell_person_is_unconfirmed_and_never_resent() -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection dropped", request=request)

    out = json.loads(await _run("tell_person", {"text": "Hello"}, unreachable))

    assert out["delivery"] == "unconfirmed"
    assert "do not resend" in out["error"]


async def test_a_lost_answer_from_a_read_asks_for_a_retry() -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection dropped", request=request)

    out = json.loads(await _run("assistant_overview", {}, unreachable))

    assert "try again" in out["error"]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [("{not json", "malformed JSON"), ("[1, 2]", "must be a JSON object")],
)
async def test_malformed_arguments_are_refused_before_any_request(
    arguments: str, message: str
) -> None:
    seen, handler = _recorder()

    out = json.loads(await _run("assistant_flag", arguments, handler))

    assert message in out["error"]
    assert seen == []


async def test_a_call_without_a_server_or_a_session_is_refused() -> None:
    out = json.loads(
        await execute_tool(
            tool_name="assistant_overview",
            arguments="{}",
            server_client=None,
            conversation_id=_SOURCE,
            agent_spec=_ON,
        )
    )

    assert "requires a session with server access" in out["error"]


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("assistant_project_create", {"name": "Docs", "requested_by": "serena-test Lead"}),
        ("assistant_sessions_archive", {"session_ids": ["s1", "s2"], "requested_by": "x"}),
        (
            "assistant_role_session_open",
            {"project": "p1", "identity_id": "role1", "requested_by": "serena-test Lead"},
        ),
        (
            "assistant_ticket_update",
            {
                "project": "p1",
                "ticket_id": "t1",
                "title": "Export drops rows (fixed)",
                "stage_id": "done",
                "add_labels": [{"key": "area", "value": "export"}],
                "remove_labels": ["triage"],
                "requested_by": "serena-test Lead",
            },
        ),
        (
            "assistant_ticket_create",
            {
                "project": "p1",
                "title": "Export drops rows",
                "description": "Page two",
                "labels": [{"key": "kind", "value": "bug"}, {"key": "triage"}],
                "requested_by": "serena-test Lead",
            },
        ),
    ],
)
async def test_a_write_sends_exactly_the_arguments_its_card_shows(
    name: str, arguments: dict[str, Any]
) -> None:
    seen, handler = _recorder()

    await _run(name, {**arguments, "extra": "dropped"}, handler)

    assert json.loads(seen[-1].content) == arguments
