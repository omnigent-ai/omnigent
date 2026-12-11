"""File change approval tests for Codex forwarder."""

from __future__ import annotations

import asyncio
from unittest import mock

from omnigent.harnesses.codex_native import forwarder as fwd

APP_CHANGE = {"path": "/repo/app.py", "kind": {"type": "add"}, "diff": "print('hi')\n"}


def _started(item: dict) -> dict:
    return {
        "method": "item/started",
        "params": {"threadId": "thr_1", "turnId": "turn_1", "item": item},
    }


def _file_change_approval(item_id: str) -> dict:
    return {
        "id": 7,
        "method": fwd._CODEX_FILE_CHANGE_REQUEST_APPROVAL_METHOD,
        "params": {"threadId": "thr_1", "turnId": "turn_1", "itemId": item_id, "startedAtMs": 0},
    }


def _forward(events: list[dict]) -> list[object]:
    """Run events through the forwarder, recording user-message recovery, calls and approvals."""
    posts: list[object] = []

    async def ensure_user_message_posted(*_args: object) -> None:
        posts.append("user_message")

    async def post_tool_call_item(
        _client: object, _session_id: str, _params: object, item: dict
    ) -> str:
        posts.append(
            ("tool_call", item["id"], [change["path"] for change in item.get("changes", [])])
        )
        return item["id"]

    async def maybe_handle_codex_request(*_args: object, event: dict, **_kwargs: object) -> bool:
        posts.append(("approval", event["params"]["itemId"]))
        return True

    class CodexClient:
        """Records the forwarder's own answers to Codex; the server's are the patched approvals."""

        async def respond(self, request_id: object, result: dict) -> None:
            posts.append(("responded", request_id, result))

    async def forward_all() -> None:
        state = fwd._CodexForwarderState()
        state.mcp_startup_settled = True
        for event in events:
            await fwd._handle_event(
                None,
                session_id="conv_1",
                bridge_dir=None,
                event=event,
                usage_coalescer=fwd._SessionUsageCoalescer(None, "conv_1"),
                elicitation_tracker=fwd._CodexElicitationTaskTracker(),
                expected_thread_id="thr_1",
                codex_client=CodexClient(),
                forwarder_state=state,
            )

    with (
        mock.patch.object(fwd, "_ensure_user_message_posted", ensure_user_message_posted),
        mock.patch.object(fwd, "_post_tool_call_item", post_tool_call_item),
        mock.patch.object(fwd, "_maybe_handle_codex_request", maybe_handle_codex_request),
    ):
        asyncio.run(forward_all())
    return posts


def test_a_file_change_is_in_history_before_its_approval() -> None:
    posts = _forward(
        [
            _started({"type": "fileChange", "id": "call_1", "changes": [APP_CHANGE]}),
            _file_change_approval("call_1"),
        ]
    )

    assert posts == [
        "user_message",
        ("tool_call", "call_1", ["/repo/app.py"]),
        ("approval", "call_1"),
    ]


def test_a_file_change_started_without_changes_is_posted_with_its_streamed_patch() -> None:
    test_change = {"path": "/repo/test_app.py", "kind": {"type": "add"}, "diff": "assert True\n"}
    patch_updated = {
        "method": fwd._CODEX_FILE_CHANGE_PATCH_UPDATED_METHOD,
        "params": {
            "threadId": "thr_1",
            "turnId": "turn_1",
            "itemId": "call_1",
            "changes": [APP_CHANGE],
        },
    }
    second_patch_updated = {
        "method": fwd._CODEX_FILE_CHANGE_PATCH_UPDATED_METHOD,
        "params": {
            **patch_updated["params"],
            "changes": [{**APP_CHANGE, "diff": "print('bye')\n"}, test_change],
        },
    }

    posts = _forward(
        [
            _started({"type": "fileChange", "id": "call_1", "changes": []}),
            patch_updated,
            second_patch_updated,
            _file_change_approval("call_1"),
        ]
    )

    assert posts == [
        "user_message",
        ("tool_call", "call_1", ["/repo/app.py", "/repo/test_app.py"]),
        ("approval", "call_1"),
    ]


def test_a_file_change_that_lists_no_changes_by_its_approval_is_declined() -> None:
    posts = _forward(
        [
            _started({"type": "fileChange", "id": "call_1", "changes": []}),
            _file_change_approval("call_1"),
        ]
    )

    assert posts == [("responded", 7, {"decision": "decline"})]


def test_a_file_change_whose_start_was_missed_is_forwarded() -> None:
    assert _forward([_file_change_approval("call_1")]) == [("approval", "call_1")]


def test_a_turns_user_message_is_recovered_once_for_its_started_calls() -> None:
    posts = _forward(
        [
            _started({"type": "commandExecution", "id": "call_1", "command": "ls"}),
            _started({"type": "commandExecution", "id": "call_2", "command": "pwd"}),
        ]
    )

    assert posts == ["user_message", ("tool_call", "call_1", []), ("tool_call", "call_2", [])]


def test_a_started_call_is_posted_after_its_turns_user_message() -> None:
    posts: list[str] = []

    async def ensure_user_message_posted(*_args: object) -> None:
        posts.append("user_message")

    async def post_tool_call_item(*_args: object) -> str:
        posts.append("tool_call")
        return "call_1"

    item = {"type": "fileChange", "id": "call_1", "changes": [{"path": "/repo/app.py"}]}

    with (
        mock.patch.object(fwd, "_ensure_user_message_posted", ensure_user_message_posted),
        mock.patch.object(fwd, "_post_tool_call_item", post_tool_call_item),
    ):
        asyncio.run(
            fwd._post_started_tool_call(
                None, "conv_1", {"threadId": "thr_1", "turnId": "turn_1", "item": item}, item, None
            )
        )

    assert posts == ["user_message", "tool_call"]


def test_a_hung_user_message_recovery_still_posts_the_started_call() -> None:
    calls: list[str] = []

    class HungCodexClient:
        async def request(self, *_args: object) -> dict:
            await asyncio.Event().wait()
            return {}

    async def post_tool_call_item(
        _client: object, _session_id: str, _params: object, item: dict
    ) -> str:
        calls.append(item["id"])
        return item["id"]

    item = {"type": "commandExecution", "id": "call_1", "command": "ls"}
    state = fwd._CodexForwarderState(codex_client=HungCodexClient())

    async def post_with_deadline() -> None:
        async with asyncio.timeout(5):
            await fwd._post_started_tool_call(
                None,
                "conv_1",
                {"threadId": "thr_1", "turnId": "turn_1", "item": item},
                item,
                state,
            )

    with (
        mock.patch.object(fwd, "_USER_MESSAGE_RECOVERY_TIMEOUT_SECONDS", 0.01),
        mock.patch.object(fwd, "_post_tool_call_item", post_tool_call_item),
    ):
        asyncio.run(post_with_deadline())

    assert calls == ["call_1"]


def test_a_file_change_posted_at_start_is_not_posted_again_at_completion() -> None:
    calls: list[str] = []
    outputs: list[str] = []

    async def ensure_user_message_posted(*_args: object) -> None:
        return None

    async def post_tool_call_item(
        _client: object, _session_id: str, _params: object, item: dict, **_kwargs: object
    ) -> str:
        calls.append(item["id"])
        return item["id"]

    async def post_external_item(*_args: object, item_type: str, **_kwargs: object) -> None:
        outputs.append(item_type)

    item = {
        "type": "fileChange",
        "id": "call_1",
        "changes": [{"path": "/repo/app.py", "kind": {"type": "add"}}],
    }
    params = {"threadId": "thr_1", "turnId": "turn_1", "item": item}
    state = fwd._CodexForwarderState()

    async def start_then_complete() -> None:
        await fwd._post_started_tool_call(None, "conv_1", params, item, state)
        await fwd._post_tool_item(
            None, "conv_1", params, item, forwarder_state=state, source_id="src_1"
        )

    with (
        mock.patch.object(fwd, "_ensure_user_message_posted", ensure_user_message_posted),
        mock.patch.object(fwd, "_post_tool_call_item", post_tool_call_item),
        mock.patch.object(fwd, "_post_external_item", post_external_item),
    ):
        asyncio.run(start_then_complete())

    assert calls == ["call_1"]
    assert outputs == ["function_call_output"]
