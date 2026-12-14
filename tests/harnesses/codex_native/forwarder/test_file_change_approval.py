"""File change approval tests for Codex forwarder."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native import forwarder as fwd

APP_CHANGE = {"path": "/repo/app.py", "kind": {"type": "add"}, "diff": "print('hi')\n"}
_HOOK_PATH = "/hooks/codex-elicitation-request"


class _SessionServer:
    """
    Omnigent HTTP stub that records every POST and answers like the server.

    Approval hooks are accepted; event posts get 200 unless their item type is in
    *rejected_item_types*, which get a permanent 413 like an oversized event.
    """

    def __init__(self, rejected_item_types: frozenset[str] = frozenset()) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self._rejected_item_types = rejected_item_types

    async def post(
        self, url: str, *, json: dict[str, Any], timeout: object = None
    ) -> httpx.Response:
        del timeout
        self.posts.append((url, json))
        request = httpx.Request("POST", url)
        if url.endswith(_HOOK_PATH):
            return httpx.Response(200, json={"decision": "accept"}, request=request)
        if json.get("data", {}).get("item_type") in self._rejected_item_types:
            return httpx.Response(413, request=request)
        return httpx.Response(200, request=request)

    def delivered(self) -> list[object]:
        """Summarize the posts, e.g. ``["user_message", ("function_call", [...]), "approval"]``."""
        summary: list[object] = []
        for url, body in self.posts:
            if url.endswith(_HOOK_PATH):
                summary.append("approval")
                continue
            item_type = body["data"]["item_type"]
            item_data = body["data"]["item_data"]
            if item_type == "message" and item_data.get("role") == "user":
                summary.append("user_message")
            elif item_type == "function_call":
                arguments = json.loads(item_data["arguments"])
                summary.append(("function_call", item_data["call_id"], arguments.get("changes")))
            else:
                summary.append(item_type)
        return summary


class _CodexAppServer:
    """Codex app-server stub that resumes with the turn's user message and records answers."""

    def __init__(self, *, hang: bool = False) -> None:
        self.requests: list[str] = []
        self.responses: list[tuple[object, dict[str, Any]]] = []
        self._hang = hang

    async def request(self, method: str, _params: dict[str, Any]) -> dict[str, Any]:
        self.requests.append(method)
        if self._hang:
            await asyncio.Event().wait()
        user_message = {
            "type": "userMessage",
            "id": "item-1",
            "content": [{"type": "text", "text": "edit app.py"}],
        }
        return {"result": {"thread": {"turns": [{"id": "turn_1", "items": [user_message]}]}}}

    async def respond(self, request_id: object, result: dict[str, Any]) -> None:
        self.responses.append((request_id, result))


def _params(**extra: object) -> dict[str, Any]:
    return {"threadId": "thr_1", "turnId": "turn_1", **extra}


def _started(item: dict[str, Any]) -> dict[str, Any]:
    return {"method": "item/started", "params": _params(item=item)}


def _completed(item: dict[str, Any]) -> dict[str, Any]:
    return {"method": "item/completed", "params": _params(item=item)}


def _patch_updated(changes: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "method": fwd._CODEX_FILE_CHANGE_PATCH_UPDATED_METHOD,
        "params": _params(itemId="call_1", changes=changes),
    }


def _file_change_approval() -> dict[str, Any]:
    return {
        "id": 7,
        "method": fwd._CODEX_FILE_CHANGE_REQUEST_APPROVAL_METHOD,
        "params": _params(itemId="call_1", startedAtMs=0),
    }


async def _forward(
    events: list[dict[str, Any]], server: _SessionServer, codex: _CodexAppServer, bridge_dir: Path
) -> None:
    """Run events through the forwarder, waiting for each approval it forwards to be answered."""
    state = fwd._CodexForwarderState(codex_client=codex)  # type: ignore[arg-type]  # stub
    state.mcp_startup_settled = True
    tracker = fwd._CodexElicitationTaskTracker()
    for event in events:
        await fwd._handle_event(
            server,  # type: ignore[arg-type]  # stub implements the one used method
            session_id="conv_1",
            bridge_dir=bridge_dir,
            event=event,
            usage_coalescer=fwd._SessionUsageCoalescer(server, "conv_1"),  # type: ignore[arg-type]
            elicitation_tracker=tracker,
            expected_thread_id="thr_1",
            codex_client=codex,  # type: ignore[arg-type]
            forwarder_state=state,
        )
        # A forwarded approval is answered before Codex sends the item's later events.
        await asyncio.gather(*list(tracker._pending))


@pytest.mark.asyncio
async def test_a_file_change_is_in_history_after_its_user_message_before_its_approval_and_once(
    tmp_path: Path,
) -> None:
    server, codex = _SessionServer(), _CodexAppServer()
    item = {"type": "fileChange", "id": "call_1", "changes": [APP_CHANGE]}

    await _forward(
        [_started(item), _file_change_approval(), _completed({**item, "status": "completed"})],
        server,
        codex,
        tmp_path,
    )

    delivered = server.delivered()
    assert delivered[:3] == ["user_message", ("function_call", "call_1", [APP_CHANGE]), "approval"]
    assert [entry for entry in delivered if entry[0] == "function_call"] == [
        ("function_call", "call_1", [APP_CHANGE])
    ]
    assert "function_call_output" in delivered[3:]
    assert codex.responses == [(7, {"decision": "accept"})]


@pytest.mark.asyncio
async def test_a_file_change_started_without_changes_is_posted_with_its_whole_streamed_patch(
    tmp_path: Path,
) -> None:
    server, codex = _SessionServer(), _CodexAppServer()
    updated_app = {**APP_CHANGE, "diff": "print('bye')\n"}
    test_change = {"path": "/repo/test_app.py", "kind": {"type": "add"}, "diff": "assert True\n"}

    await _forward(
        [
            _started({"type": "fileChange", "id": "call_1", "changes": []}),
            _patch_updated([APP_CHANGE]),
            _patch_updated([updated_app, test_change]),
            _file_change_approval(),
        ],
        server,
        codex,
        tmp_path,
    )

    assert server.delivered() == [
        "user_message",
        ("function_call", "call_1", [updated_app, test_change]),
        "approval",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("events", "rejected_item_types"),
    [
        ([_started({"type": "fileChange", "id": "call_1", "changes": []})], frozenset()),
        ([], frozenset()),
        (
            [_started({"type": "fileChange", "id": "call_1", "changes": [APP_CHANGE]})],
            frozenset({"function_call"}),
        ),
    ],
    ids=["no_changes", "start_missed", "call_rejected"],
)
async def test_a_file_change_whose_call_is_not_in_history_is_still_forwarded(
    tmp_path: Path, events: list[dict[str, Any]], rejected_item_types: frozenset[str]
) -> None:
    server, codex = _SessionServer(rejected_item_types), _CodexAppServer()

    await _forward([*events, _file_change_approval()], server, codex, tmp_path)

    assert server.delivered()[-1] == "approval"
    assert codex.responses == [(7, {"decision": "accept"})]


@pytest.mark.asyncio
async def test_a_turns_user_message_is_recovered_once_for_its_started_calls(
    tmp_path: Path,
) -> None:
    server, codex = _SessionServer(), _CodexAppServer()

    await _forward(
        [
            _started({"type": "commandExecution", "id": "call_1", "command": "ls"}),
            _started({"type": "commandExecution", "id": "call_2", "command": "pwd"}),
        ],
        server,
        codex,
        tmp_path,
    )

    assert codex.requests == ["thread/resume"]
    assert server.delivered() == [
        "user_message",
        ("function_call", "call_1", None),
        ("function_call", "call_2", None),
    ]


@pytest.mark.asyncio
async def test_a_hung_user_message_recovery_still_posts_the_started_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fwd, "_USER_MESSAGE_RECOVERY_TIMEOUT_SECONDS", 0.01)
    server, codex = _SessionServer(), _CodexAppServer(hang=True)

    async with asyncio.timeout(5):
        await _forward(
            [_started({"type": "commandExecution", "id": "call_1", "command": "ls"})],
            server,
            codex,
            tmp_path,
        )

    assert server.delivered() == [("function_call", "call_1", None)]
