"""``GET /v1/sessions/{id}/export?format=jsonl`` and the export's output control."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime import get_conversation_store
from omnigent.server.data_controls import OUTPUT_OMITTED, DataControls, IncludeOutputs
from omnigent.server.routes._sessions.helpers import _persist_session_status_error_labels
from omnigent.server.routes.sessions import routes_items
from omnigent.server.schemas import ErrorDetail
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

_ITEMS = [
    {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Count the rows"}]},
    },
    {
        "type": "function_call",
        "data": {
            "agent": "analyst",
            "name": "sys_os_shell",
            "arguments": json.dumps({"command": "wc -l sales.csv"}),
            "call_id": "call_1",
        },
    },
    {
        "type": "function_call_output",
        "data": {"call_id": "call_1", "output": "1501 sales.csv"},
    },
    {
        "type": "message",
        "data": {
            "role": "assistant",
            "agent": "analyst",
            "content": [{"type": "output_text", "text": "1,500 rows plus a header."}],
        },
    },
]


async def _session(client: httpx.AsyncClient) -> str:
    agent = await create_test_agent(client)
    created = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "initial_items": _ITEMS}
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


# What a native startup failure quoted from the terminal before it exited.
_CAPTURED_OUTPUT = "EXPORT_OUTPUT_MARKER"
_ERROR_ID = f"err_{'c' * 32}"


async def _fail_with_captured_output(session_id: str) -> None:
    """Record a startup failure whose text quotes terminal output, as the status relay does."""
    await _persist_session_status_error_labels(
        session_id,
        ErrorDetail(
            code="native_start_failed",
            title="Pi exited during launch",
            message=f"Pi exited.\nLast output:\n{_CAPTURED_OUTPUT}\nError ID: {_ERROR_ID}",
            cause=f"Pi printed {_CAPTURED_OUTPUT}",
            remediation=f"Check {_CAPTURED_OUTPUT}",
        ),
        get_conversation_store(),
    )


async def _export(
    client: httpx.AsyncClient, session_id: str, **params: str
) -> tuple[httpx.Response, list[dict[str, Any]]]:
    response = await client.get(
        f"/v1/sessions/{session_id}/export", params={"format": "jsonl", **params}
    )
    assert response.status_code == 200, response.text
    return response, [json.loads(line) for line in response.text.splitlines()]


async def test_exports_the_transcript_the_session_api_serves(client: httpx.AsyncClient) -> None:
    """The export is the session snapshot plus every item, as the old client-built file was."""
    session_id = await _session(client)
    await _fail_with_captured_output(session_id)

    response, lines = await _export(client, session_id)

    assert (await client.get("/v1/info")).json()["session_export"] is True
    assert response.headers["content-type"].startswith("application/jsonl")
    assert response.headers["content-disposition"].startswith(
        f'attachment; filename="{session_id}.jsonl"'
    )
    meta, *records = lines
    assert meta["record_type"] == "session_meta"
    assert meta["id"] == session_id
    assert meta["outputs_omitted"] is False
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert meta["last_task_error"] == snapshot["last_task_error"]
    assert meta["labels"] == snapshot["labels"]
    assert _CAPTURED_OUTPUT in meta["last_task_error"]["cause"]
    items = (await client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})).json()
    assert records == [{"record_type": "item", **item} for item in items["data"]]
    assert records[2]["output"] == "1501 sales.csv"


@pytest.mark.parametrize(
    ("include_outputs", "requested", "omitted"),
    [
        (IncludeOutputs.REQUEST, "false", True),
        (IncludeOutputs.NEVER, "true", True),
        (IncludeOutputs.NEVER, "false", True),
    ],
    ids=["request-asks-to-omit", "never-overrides-request", "never-and-request-agree"],
)
async def test_leaves_tool_outputs_out(
    app: FastAPI,
    client: httpx.AsyncClient,
    include_outputs: IncludeOutputs,
    requested: str,
    omitted: bool,
) -> None:
    """Outputs are replaced whenever the request or the deployment says so."""
    app.state.data_controls = DataControls(include_outputs=include_outputs)
    session_id = await _session(client)
    await _fail_with_captured_output(session_id)
    snapshot = (await client.get(f"/v1/sessions/{session_id}")).json()
    assert _CAPTURED_OUTPUT in snapshot["last_task_error"]["message"]

    response, (meta, *records) = await _export(client, session_id, outputs=requested)

    assert meta["outputs_omitted"] is omitted
    # The session line keeps what failed and its error ID, not what it printed.
    assert meta["last_task_error"] == {
        "code": snapshot["last_task_error"]["code"],
        "title": "Pi exited during launch",
        "message": f"{OUTPUT_OMITTED} Error ID: {_ERROR_ID}.",
    }
    assert meta["labels"]["omnigent.last_task_error_code"] == "native_start_failed"
    assert _CAPTURED_OUTPUT not in response.text
    # The session API itself still shows the full diagnostics.
    assert (await client.get(f"/v1/sessions/{session_id}")).json() == snapshot
    assert [record["type"] for record in records] == [item["type"] for item in _ITEMS]
    assert records[2]["call_id"] == "call_1"
    assert records[2]["output"] == OUTPUT_OMITTED
    # What the agent ran and said stays; only what the tool returned goes.
    assert json.loads(records[1]["arguments"]) == {"command": "wc -l sales.csv"}
    assert records[3]["content"][0]["text"] == "1,500 rows plus a header."
    assert "1501 sales.csv" not in response.text


async def test_info_reports_the_data_controls(app: FastAPI, client: httpx.AsyncClient) -> None:
    """Clients read the controls from ``/v1/info`` to label exports and hide downloads."""
    assert (await client.get("/v1/info")).json()["data_controls"] == {
        "include_outputs": "request",
        "allow_downloads": True,
        "content_security_policy": "off",
    }
    app.state.data_controls = DataControls(
        include_outputs=IncludeOutputs.NEVER, allow_downloads=False
    )
    assert (await client.get("/v1/info")).json()["data_controls"] == {
        "include_outputs": "never",
        "allow_downloads": False,
        "content_security_policy": "off",
    }


async def test_rejects_an_unknown_session_or_format(client: httpx.AsyncClient) -> None:
    missing = await client.get("/v1/sessions/conv_missing/export", params={"format": "jsonl"})
    assert missing.status_code == 404
    session_id = await _session(client)
    for params in ({"format": "csv"}, {}):
        response = await client.get(f"/v1/sessions/{session_id}/export", params=params)
        assert response.status_code == 422, params


async def test_reads_every_store_page_in_order(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session longer than one store page exports whole and in order."""
    monkeypatch.setattr(routes_items, "_EXPORT_PAGE_SIZE", 3)
    session_id = await _session(client)

    _response, (_meta, *records) = await _export(client, session_id)

    assert [record["type"] for record in records] == [item["type"] for item in _ITEMS]
