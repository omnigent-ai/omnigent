"""Session lifecycle tests for Claude-native forwarding."""

from __future__ import annotations

import asyncio
import itertools
import json
import threading
import time
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from anyio._backends._asyncio import CancelScope

import omnigent.harnesses.claude_native.forwarder as forwarder
from omnigent.harnesses.claude_native.bridge import (
    BRIDGE_ID_LABEL_KEY,
    prepare_bridge_dir,
    read_active_session_id,
    record_hook_event,
    write_active_session_id,
    write_tmux_target,
)
from tests.harnesses.claude_native.forwarder._support import (
    _get_recorded_request,
    _start_recording_server,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "project_available", [True, False], ids=["project-available", "project-not-found"]
)
@pytest.mark.parametrize("as_role", [False, True], ids=["ordinary", "role"])
async def test_clear_hook_rotates_active_session_without_reprocessing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project_available: bool,
    as_role: bool,
) -> None:
    """
    Claude ``/clear`` creates a fresh Omnigent session and consumes the hook.

    This exercises the rotation transaction directly: create the new
    session with the old title and project, bind the same runner,
    transfer the terminal, rewrite the active bridge session, clear the
    old runner binding, and keep the hook cursor past the clear record
    so the next poll does not fork again from the same hook line. A
    project the server reports as not found (deleted, or owned by another
    user) gets one unfiled retry and the same transaction.
    """
    role_labels = (
        {
            "omnigent.project_identity_id": "identity_role",
            "omnigent.role_approval_required": "1",
            "omnigent.role_continuation_source": "conv_old",
        }
        if as_role
        else {}
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    (bridge_dir / "transcript_forwarder.json").write_text("{}", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
        },
    )
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock the Omnigent session-rotation endpoints.

        :param request: Incoming request.
        :returns: Canned Omnigent response.
        """
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {
                        "omnigent.ui": "terminal",
                        BRIDGE_ID_LABEL_KEY: "bridge_shared",
                        **role_labels,
                    },
                    "title": "Fix login flow",
                    "project_id": "proj_alpha",
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions":
            if project_available or "project_id" not in body:
                return httpx.Response(201, json={"id": "conv_new"})
            return httpx.Response(404, json={"error": {"message": "Project not found"}})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_new":
            assert body == {"runner_id": "runner_one"}
            return httpx.Response(200, json={"id": "conv_new"})
        if (
            request.method == "POST"
            and request.url.path
            == "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer"
        ):
            assert body == {"target_session_id": "conv_new"}
            return httpx.Response(200, json={"id": "terminal_claude_main"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_old":
            assert body == {
                "runner_id": "",
                "labels": {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"},
            }
            return httpx.Response(200, json={"id": "conv_old"})
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_new",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_new"
    assert rotated_again is None
    assert read_active_session_id(bridge_dir) == "conv_new"
    assert not (bridge_dir / "transcript_forwarder.json").exists()
    assert (bridge_dir / "hook_forwarder.json").exists()
    unfiled_body = {
        "agent_id": "ag_claude",
        "labels": {
            "omnigent.ui": "terminal",
            BRIDGE_ID_LABEL_KEY: "bridge_shared",
            **role_labels,
        },
        "title": "Fix login flow",
    }
    filed_body = {**unfiled_body, "project_id": "proj_alpha", "workspace": None, "git": None}
    creates = [("POST", "/v1/sessions", filed_body)]
    if not project_available:
        creates.append(("POST", "/v1/sessions", unfiled_body))
    assert calls == [
        ("GET", "/v1/sessions/conv_old", None),
        *creates,
        ("PATCH", "/v1/sessions/conv_new", {"runner_id": "runner_one"}),
        (
            "POST",
            "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer",
            {"target_session_id": "conv_new"},
        ),
        (
            "PATCH",
            "/v1/sessions/conv_old",
            {"runner_id": "", "labels": {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"}},
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("measured_resume_prefix", [False, True])
@pytest.mark.parametrize("transcript_delayed", [False, True])
@pytest.mark.parametrize("transfer_rejected", [False, True])
async def test_clear_after_resume_preserves_input_recorded_before_cursor_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    measured_resume_prefix: bool,
    transcript_delayed: bool,
    transfer_rejected: bool,
) -> None:
    """A fresh cleared transcript must not inherit its parent's skip-prefix policy."""
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    old_transcript = tmp_path / "old.jsonl"
    old_transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "old-input",
                "message": {"role": "user", "content": "old history"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    old_content = old_transcript.read_text(encoding="utf-8")
    parent_prefix = old_transcript.stat().st_size
    forwarder._write_forward_state(
        bridge_dir,
        forwarder.TranscriptForwardState(
            transcript_path=old_transcript,
            line_cursor=0,
            byte_offset=parent_prefix,
            cursor_fingerprint=forwarder._jsonl_cursor_fingerprint(old_transcript, parent_prefix),
        ),
    )
    transcript = tmp_path / "new.jsonl"
    native_record = (
        json.dumps(
            {
                "type": "user",
                "uuid": "after-clear",
                "message": {"role": "user", "content": "new input"},
            }
        )
        + "\n"
    )
    if not transcript_delayed:
        transcript.write_text(native_record, encoding="utf-8")
    target_session = "conv_old" if transfer_rejected else "conv_new"
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "SessionStart", "source": "clear", "transcript_path": str(transcript)},
    )
    mirrored: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "agent",
                    "runner_id": "runner",
                    "labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"},
                },
            )
        body = json.loads(request.content) if request.content else {}
        if request.method == "POST" and request.url.path == "/v1/sessions":
            return httpx.Response(201, json={"id": "conv_new"})
        if request.url.path.endswith("/transfer") and transfer_rejected:
            return httpx.Response(400, json={"detail": "terminal transfer rejected"})
        if (
            request.method == "POST"
            and request.url.path == f"/v1/sessions/{target_session}/events"
        ):
            assert body["type"] == "external_conversation_item"
            mirrored.append(body)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://ap"
    ) as client:
        hooks = await forwarder._ensure_hook_state(
            bridge_dir, start_at_end=False, session_id="conv_old"
        )
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client, session_id="conv_old", bridge_dir=bridge_dir, state=hooks
        )
        assert rotated_to == (None if transfer_rejected else "conv_new")
        assert read_active_session_id(bridge_dir) == target_session
        if transcript_delayed:
            transcript.write_text(native_record, encoding="utf-8")
        state = await forwarder._ensure_state_for_transcript(
            bridge_dir=bridge_dir,
            state=None,
            transcript_path=transcript,
            start_at_end=True,
            start_at_offset=parent_prefix if measured_resume_prefix else None,
            session_id=target_session,
        )
        assert state.byte_offset == 0
        for _ in range(2):
            state = await forwarder._forward_available_items(
                client=client,
                session_id=target_session,
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                state=state,
                retry_tracker=forwarder._PostRetryTracker(),
                dedupe=forwarder._ForwardDedupeState(),
            )
    assert [event["data"]["source_id"] for event in mirrored] == ["after-clear:0:message"]
    assert transcript.read_text(encoding="utf-8") == native_record

    assert old_transcript.read_text(encoding="utf-8") == old_content


@pytest.mark.asyncio
async def test_clear_hook_rotation_survives_old_runner_clear_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Old runner-binding cleanup failure must not retry the fork.

    Once the terminal transfer succeeds and the bridge active session is
    updated, retrying the whole rotation would create duplicate fresh
    sessions from the same ``/clear`` hook. The stale old runner binding
    is cleanup only; the executor active-session guard prevents stale
    old-session writes from reaching tmux.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
        },
    )
    create_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock Omnigent rotation endpoints with a failing old-session cleanup.

        :param request: Incoming request.
        :returns: Canned Omnigent response.
        """
        nonlocal create_count
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"},
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions":
            create_count += 1
            return httpx.Response(201, json={"id": "conv_new"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_new":
            assert body == {"runner_id": "runner_one"}
            return httpx.Response(200, json={"id": "conv_new"})
        if (
            request.method == "POST"
            and request.url.path
            == "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer"
        ):
            assert body == {"target_session_id": "conv_new"}
            return httpx.Response(200, json={"id": "terminal_claude_main"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_old":
            assert body == {
                "runner_id": "",
                "labels": {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"},
            }
            return httpx.Response(503, json={"error": {"message": "temporary failure"}})
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_new",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_new"
    assert rotated_again is None
    assert create_count == 1
    assert read_active_session_id(bridge_dir) == "conv_new"


@pytest.mark.asyncio
async def test_clear_hook_transfer_failure_does_not_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A terminal-transfer failure during /clear must NOT spin into a session loop.

    Regression guard for the unbounded-session-creation bug: when the terminal
    transfer fails (e.g. 400 because the target already owns a terminal), the
    rotation must still consume the clear hook so the forwarder's next poll does
    not re-rotate and create another replacement session every tick.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "SessionStart", "source": "clear"},
    )
    create_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        """Mock rotation endpoints with a failing terminal transfer."""
        nonlocal create_count
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"},
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions":
            create_count += 1
            return httpx.Response(201, json={"id": "conv_new"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_new":
            return httpx.Response(200, json={"id": "conv_new"})
        if (
            request.method == "POST"
            and request.url.path
            == "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer"
        ):
            # The failure that triggered the production loop.
            return httpx.Response(400, json={"error": {"message": "Terminal already exists"}})
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        # The transfer 400 is swallowed: rotation reports no new session...
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        # ...and a second poll must NOT re-rotate (the clear hook was consumed).
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to is None
    assert rotated_again is None
    # Exactly one replacement-session create — not one per poll.
    assert create_count == 1


@pytest.mark.asyncio
async def test_post_clear_supersession_notifies_old_session() -> None:
    """
    A /clear rotation notifies the superseded (old) conversation.

    It POSTs, in order, (1) ``external_session_status: idle`` so the old
    chat's spinner stops once its terminal moves away, (2) a persisted
    assistant ``message`` item linking to the new conversation so a reload
    explains the clear, and (3) a transient ``external_session_superseded``
    redirect event so a live viewer auto-follows. All three are addressed
    to the OLD conversation.
    """
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Record each POST and return a benign success."""
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"queued": False, "item_id": "item_x"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder._post_clear_supersession(
            client,
            old_session_id="conv_old",
            new_session_id="conv_new",
            agent_name="claude-native-ui",
        )

    assert len(calls) == 3
    # Every post is addressed to the OLD conversation.
    assert all(
        (method, path) == ("POST", "/v1/sessions/conv_old/events") for method, path, _ in calls
    )

    _, _, status_body = calls[0]
    assert status_body == {
        "type": "external_session_status",
        "data": {"status": "idle"},
    }

    _, _, notice_body = calls[1]
    assert notice_body is not None
    assert notice_body["type"] == "external_conversation_item"
    assert notice_body["data"]["item_type"] == "message"
    item_data = notice_body["data"]["item_data"]
    assert item_data["role"] == "assistant"
    assert item_data["agent"] == "claude-native-ui"
    notice_text = item_data["content"][0]["text"]
    assert "/clear" in notice_text
    assert "/c/conv_new" in notice_text

    _, _, event_body = calls[2]
    assert event_body == {
        "type": "external_session_superseded",
        "data": {"target_conversation_id": "conv_new"},
    }


@pytest.mark.asyncio
async def test_post_clear_supersession_skips_when_old_equals_new() -> None:
    """
    The notify is a no-op when the old and new ids collapse to one.

    A defensive guard: addressing the "you were cleared" banner + redirect
    at the live session id would dump them onto the active chat.
    """
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail loudly — no POST should happen."""
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        await forwarder._post_clear_supersession(
            client,
            old_session_id="conv_same",
            new_session_id="conv_same",
            agent_name="claude-native-ui",
        )

    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("redirect_statuses", "redirect_posts"),
    [
        pytest.param([500, 500, 500], 3, id="server keeps failing"),
        pytest.param([500, 200], 2, id="server recovers"),
        pytest.param([404], 1, id="refused"),
        pytest.param([None], 1, id="unreachable"),
    ],
)
async def test_post_clear_supersession_swallows_post_failure(
    monkeypatch: pytest.MonkeyPatch, redirect_statuses: list[int | None], redirect_posts: int
) -> None:
    """
    A failed notice/redirect POST is swallowed, not raised.

    The rotation has already completed and reset forwarder state by the
    time this runs, so a notification error must not break the poll loop.
    A server error is retried a few times; a refusal is not,
    nor is a server that can't be reached, which would stall the poll loop.
    """
    monkeypatch.setattr("omnigent.native._native_supersession._REDIRECT_RETRY_SECONDS", 0)
    redirects: list[int | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """Fail the status and notice POSTs; answer the redirect as scripted."""
        if json.loads(request.content)["type"] != "external_session_superseded":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        status = redirect_statuses[len(redirects)]
        redirects.append(status)
        if status is None:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(status, json={})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        # Must not raise despite the failed POSTs.
        await forwarder._post_clear_supersession(
            client,
            old_session_id="conv_old",
            new_session_id="conv_new",
            agent_name="claude-native-ui",
        )

    assert len(redirects) == redirect_posts


@pytest.mark.asyncio
async def test_clear_hook_consumes_hook_rotated_session_without_duplicate_fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Forwarder does not fork again when the SessionStart hook already did.

    The synchronous hook rotates before printing Claude's welcome URL.
    It annotates the hook record so the background forwarder only
    advances its durable cursor and resets transcript state.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_new")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "clear",
            "omnigent_clear_rotated_to": "conv_new",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Fail if the forwarder tries to create another replacement session.

        :param request: Incoming request.
        :returns: Never returns.
        """
        raise AssertionError(f"unexpected Omnigent request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_new",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_new",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_clear(
            client=client,
            session_id="conv_new",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_new"
    assert rotated_again is None
    assert read_active_session_id(bridge_dir) == "conv_new"
    assert (bridge_dir / "hook_forwarder.json").exists()


@pytest.mark.asyncio
async def test_fork_hook_creates_omnigent_fork_and_consumes_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Claude ``/fork`` creates an Omnigent fork and consumes the hook.

    This exercises the branch/fork transaction directly: fork the AP
    session, bind the same runner, transfer the terminal, rewrite the
    active bridge session, clear the old runner binding, and advance
    the hook cursor so the same hook line is not processed again.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    (bridge_dir / "transcript_forwarder.json").write_text("{}", encoding="utf-8")
    transcript_path = tmp_path / "fork.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "attachment",
                "timestamp": "2026-05-27T22:53:13.245Z",
                "sessionId": "claude_fork",
                "forkedFrom": {"sessionId": "claude_old"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.time.time", lambda: 1779922393.245
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "resume",
            "session_id": "claude_fork",
            "transcript_path": str(transcript_path),
            "omnigent_previous_claude_session_id": "claude_old",
            "omnigent_claude_session_was_seen": False,
        },
    )
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock the Omnigent fork-rotation endpoints.

        :param request: Incoming request.
        :returns: Canned Omnigent response.
        """
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        if request.method == "GET" and request.url.path == "/v1/sessions/conv_old":
            return httpx.Response(
                200,
                json={
                    "id": "conv_old",
                    "agent_id": "ag_claude",
                    "runner_id": "runner_one",
                    "labels": {
                        "omnigent.ui": "terminal",
                        BRIDGE_ID_LABEL_KEY: "bridge_shared",
                    },
                },
            )
        if request.method == "POST" and request.url.path == "/v1/sessions/conv_old/fork":
            assert body == {}
            return httpx.Response(201, json={"id": "conv_fork"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_fork":
            assert body == {"runner_id": "runner_one"}
            return httpx.Response(200, json={"id": "conv_fork"})
        if (
            request.method == "POST"
            and request.url.path
            == "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer"
        ):
            assert body == {"target_session_id": "conv_fork"}
            return httpx.Response(200, json={"id": "terminal_claude_main"})
        if request.method == "PATCH" and request.url.path == "/v1/sessions/conv_old":
            assert body == {"runner_id": ""}
            return httpx.Response(200, json={"id": "conv_old"})
        raise AssertionError(f"unexpected request: {request.method} {request.url.path}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_fork",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_fork",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_fork"
    assert rotated_again is None
    assert read_active_session_id(bridge_dir) == "conv_fork"
    transcript_state = json.loads(
        (bridge_dir / "transcript_forwarder.json").read_text(encoding="utf-8")
    )
    assert transcript_state["transcript_path"] == str(transcript_path)
    assert transcript_state["byte_offset"] == transcript_path.stat().st_size
    assert (bridge_dir / "hook_forwarder.json").exists()
    assert calls == [
        ("GET", "/v1/sessions/conv_old", None),
        ("POST", "/v1/sessions/conv_old/fork", {}),
        ("PATCH", "/v1/sessions/conv_fork", {"runner_id": "runner_one"}),
        (
            "POST",
            "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer",
            {"target_session_id": "conv_fork"},
        ),
        ("PATCH", "/v1/sessions/conv_old", {"runner_id": ""}),
    ]


@pytest.mark.asyncio
async def test_fork_hook_consumes_hook_rotated_session_without_duplicate_fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Forwarder does not fork again when the SessionStart hook already did.

    The synchronous hook annotates the branch record with the forked AP
    session id. The background forwarder only advances its durable
    cursor and seeds transcript state past Claude's copied fork
    history.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    write_active_session_id(bridge_dir, "conv_fork")
    transcript_path = tmp_path / "fork.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "message": {"role": "user", "content": "already copied"},
                "sessionId": "claude_fork",
                "forkedFrom": {"sessionId": "claude_old"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "resume",
            "transcript_path": str(transcript_path),
            "omnigent_fork_detected": True,
            "omnigent_fork_rotated_to": "conv_fork",
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Fail if the forwarder tries to create another fork.

        :param request: Incoming request.
        :returns: Never returns.
        """
        raise AssertionError(f"unexpected Omnigent request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_fork",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_fork",
            bridge_dir=bridge_dir,
            state=hook_state,
        )
        replay_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_fork",
        )
        rotated_again = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_fork",
            bridge_dir=bridge_dir,
            state=replay_state,
        )

    assert rotated_to == "conv_fork"
    assert rotated_again is None
    assert read_active_session_id(bridge_dir) == "conv_fork"
    transcript_state = json.loads(
        (bridge_dir / "transcript_forwarder.json").read_text(encoding="utf-8")
    )
    assert transcript_state["transcript_path"] == str(transcript_path)
    assert transcript_state["byte_offset"] == transcript_path.stat().st_size
    assert (bridge_dir / "hook_forwarder.json").exists()


def _history_message(position: int, role: str, text: str) -> dict[str, Any]:
    """
    Build one message item as the Sessions API lists it.

    :param position: Order in the session, e.g. ``3``.
    :param role: ``"user"`` or ``"assistant"``.
    :param text: Message text, e.g. ``"Second prompt"``.
    :returns: The item, e.g. ``{"id": "msg_3", "response_id": "resp_3", ...}``.
    """
    part_type = "input_text" if role == "user" else "output_text"
    return {
        "id": f"msg_{position}",
        "type": "message",
        "role": role,
        "response_id": f"resp_{position}",
        "content": [{"type": part_type, "text": text}],
    }


_TERMINAL_REWIND_HISTORY = [
    _history_message(1, "user", "First prompt"),
    _history_message(2, "assistant", "First answer"),
    _history_message(3, "user", "Second prompt"),
    _history_message(4, "assistant", "Second answer"),
    _history_message(5, "user", "Third prompt"),
    _history_message(6, "assistant", "Third answer"),
]


def _list_terminal_rewind_history(
    params: httpx.QueryParams, history: Sequence[dict[str, Any]]
) -> dict[str, Any]:
    """
    Page *history* newest first, as the server does.

    :param params: Items query, e.g. ``order=desc&limit=2&after=msg_5``.
    :param history: Messages oldest first, e.g. ``_TERMINAL_REWIND_HISTORY``.
    :returns: The list page.
    """
    assert params["order"] == "desc"
    items = list(reversed(history))
    item_ids = [item["id"] for item in items]
    # The ``after`` cursor follows the sort order, so it pages to older items here.
    if "after" in params:
        items = items[item_ids.index(params["after"]) + 1 :]
    limit = int(params["limit"])
    page = items[:limit]
    return {
        "data": page,
        "has_more": len(items) > limit,
        "last_id": page[-1]["id"] if page else None,
    }


def _pane_showing(draft: str | None) -> str:
    """
    Render Claude Code's pane with *draft* in its input box.

    :param draft: Input-box text, e.g. ``"Second prompt"``, or ``None`` for
        a pane showing a dialog instead of the input box.
    :returns: The captured pane text.
    """
    if draft is None:
        return "  Search prompts: "
    rule = "─" * 42
    return "\n".join([rule, f"❯ {draft}", rule, "  ? for shortcuts"])


async def _observe_terminal_prompt_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    draft: str | None,
    next_prompt_id: str = "prompt-rewound",
    submitted: bool = False,
    later_drafts: Sequence[str | None] = (),
    submitted_later: bool = False,
    watch: forwarder._TerminalRewindWatch | None = None,
    history: Sequence[dict[str, Any]] = _TERMINAL_REWIND_HISTORY,
    failed_history_reads: int = 0,
    fork_status: int = 201,
    old_patch_failures: Sequence[int | httpx.HTTPError] = (),
) -> tuple[str | None, list[tuple[str, str, dict[str, Any] | None]], Path]:
    """
    Let the forwarder see one statusLine prompt id, then *next_prompt_id*.

    :param tmp_path: Pytest temporary directory.
    :param monkeypatch: Pytest monkeypatch fixture.
    :param draft: Input-box text the pane shows after the change, or ``None``
        for no input box.
    :param next_prompt_id: Prompt id of the second statusLine render.
    :param submitted: Whether a hook reports that prompt id, as a sent prompt does.
    :param later_drafts: Input-box text of each later poll without a statusLine
        change, made until one rotates.
    :param submitted_later: Whether a hook reports the prompt id before those polls.
    :param watch: Watch to observe with, so the caller can inspect it.
    :param history: Chat messages oldest first.
    :param failed_history_reads: How many items reads fail with a 503 first.
    :param fork_status: Status of the fork request, e.g. ``422`` from an
        older server.
    :param old_patch_failures: Status, or transport error, of each of the old
        session's first PATCHes before they succeed, e.g. ``[429]``.
    :returns: The rotation result, the requests made, and the bridge dir.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_shared", workspace=tmp_path)
    write_tmux_target(bridge_dir, socket_path=tmp_path / "tmux.sock", tmux_target="main")
    pane = {"text": _pane_showing(draft)}
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane", lambda *_args: pane["text"]
    )
    calls: list[tuple[str, str, dict[str, Any] | None]] = []
    history_reads = itertools.count()
    old_patch_replies = list(old_patch_failures)

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Mock the Omnigent session, items and rotation endpoints.

        :param request: Incoming request.
        :returns: Canned Omnigent response.
        """
        path = request.url.path
        if request.method == "GET":
            calls.append(("GET", path, dict(request.url.params)))
            if path == "/v1/sessions/conv_old/items":
                if next(history_reads) < failed_history_reads:
                    return httpx.Response(503, json={})
                page = _list_terminal_rewind_history(request.url.params, history)
                return httpx.Response(200, json=page)
            assert path == "/v1/sessions/conv_old"
            return httpx.Response(
                200,
                json={"id": "conv_old", "agent_id": "ag_claude", "runner_id": "runner_one"},
            )
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, path, body))
        if path == "/v1/sessions/conv_old/fork":
            return httpx.Response(fork_status, json={"id": "conv_fork"})
        if request.method == "PATCH" and path == "/v1/sessions/conv_old" and old_patch_replies:
            failure = old_patch_replies.pop(0)
            if isinstance(failure, httpx.HTTPError):
                raise failure
            return httpx.Response(failure, json={})
        return httpx.Response(200, json={})

    if watch is None:
        watch = forwarder._TerminalRewindWatch()
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        for prompt_id in ("prompt-before", next_prompt_id):
            raw_status = {
                "context_window": {"context_window_size": 200_000},
                "prompt_id": prompt_id,
            }
            (bridge_dir / "context_raw.json").write_text(json.dumps(raw_status), encoding="utf-8")
            forwarder.sync_raw_status_context(bridge_dir, None)
            if submitted and prompt_id == next_prompt_id:
                record_hook_event(
                    bridge_dir,
                    {"hook_event_name": "UserPromptSubmit", "prompt_id": prompt_id},
                )
            rotated_to = await forwarder._maybe_rotate_session_on_terminal_rewind(
                client=client,
                session_id="conv_old",
                bridge_dir=bridge_dir,
                watch=watch,
                agent_name="claude-native-ui",
            )
            if prompt_id == "prompt-before":
                assert rotated_to is None
                assert calls == []
        if submitted_later:
            record_hook_event(
                bridge_dir,
                {"hook_event_name": "UserPromptSubmit", "prompt_id": next_prompt_id},
            )
        for later_draft in later_drafts:
            if rotated_to is not None:
                break
            pane["text"] = _pane_showing(later_draft)
            rotated_to = await forwarder._maybe_rotate_session_on_terminal_rewind(
                client=client,
                session_id="conv_old",
                bridge_dir=bridge_dir,
                watch=watch,
                agent_name="claude-native-ui",
            )
    return rotated_to, calls, bridge_dir


_TERMINAL_REWIND_NOTICE = (
    "This conversation was rewound with `/rewind` in the terminal. "
    "Continue in [the rewound chat](/c/{session_id}). "
    "You can also send a message here to resume this conversation."
)
_OLD_SESSION_RELEASE = {"runner_id": "", "labels": {BRIDGE_ID_LABEL_KEY: "conv_old-cleared"}}


@pytest.mark.asyncio
async def test_terminal_rewind_moves_the_chat_to_a_fork_before_the_restored_prompt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A terminal ``/rewind`` restore forks the chat just before the restored prompt.

    Claude Code reports a new prompt id that no hook mentions and puts the
    restored prompt back in the input box. The forwarder finds that prompt
    in the chat, paging back to its start to rule out a repeat, and forks the
    chat just before it with the chat's sharing. The fork is named after the live bridge before the
    runner binds it, so the runner waits for the terminal transfer. The old
    chat moves to its own bridge dir, as after ``/clear``.
    """
    monkeypatch.setattr(forwarder, "_REWIND_SEARCH_PAGE_SIZE", 2)

    rotated_to, calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path, monkeypatch, draft="Second prompt"
    )

    assert rotated_to == "conv_fork"
    assert read_active_session_id(bridge_dir) == "conv_fork"
    items_path = "/v1/sessions/conv_old/items"
    assert calls[:9] == [
        ("GET", items_path, {"type": "message", "order": "desc", "limit": "2"}),
        ("GET", items_path, {"type": "message", "order": "desc", "limit": "2", "after": "msg_5"}),
        ("GET", items_path, {"type": "message", "order": "desc", "limit": "2", "after": "msg_3"}),
        ("GET", "/v1/sessions/conv_old", {}),
        (
            "POST",
            "/v1/sessions/conv_old/fork",
            {"before_item_id": "msg_3", "share_as_source": True},
        ),
        ("PATCH", "/v1/sessions/conv_fork", {"labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"}}),
        ("PATCH", "/v1/sessions/conv_fork", {"runner_id": "runner_one"}),
        (
            "POST",
            "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer",
            {"target_session_id": "conv_fork"},
        ),
        ("PATCH", "/v1/sessions/conv_old", _OLD_SESSION_RELEASE),
    ]
    events = [body for method, path, body in calls[9:]]
    assert all(path == "/v1/sessions/conv_old/events" for _, path, _ in calls[9:])
    assert [event["type"] for event in events] == [
        "external_session_status",
        "external_conversation_item",
        "external_session_superseded",
    ]
    assert events[1]["data"]["item_data"]["content"][0]["text"] == (
        _TERMINAL_REWIND_NOTICE.format(session_id="conv_fork")
    )
    assert events[2]["data"] == {"target_conversation_id": "conv_fork"}


@pytest.mark.asyncio
async def test_terminal_rewind_to_the_first_prompt_forks_an_empty_chat_with_its_sharing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring the first prompt forks before it too, so the empty chat keeps the sharing."""
    rotated_to, calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path, monkeypatch, draft="First prompt"
    )

    assert rotated_to == "conv_fork"
    assert read_active_session_id(bridge_dir) == "conv_fork"
    writes = [(method, path, body) for method, path, body in calls if method != "GET"]
    assert writes[:5] == [
        (
            "POST",
            "/v1/sessions/conv_old/fork",
            {"before_item_id": "msg_1", "share_as_source": True},
        ),
        ("PATCH", "/v1/sessions/conv_fork", {"labels": {BRIDGE_ID_LABEL_KEY: "bridge_shared"}}),
        ("PATCH", "/v1/sessions/conv_fork", {"runner_id": "runner_one"}),
        (
            "POST",
            "/v1/sessions/conv_old/resources/terminals/terminal_claude_main/transfer",
            {"target_session_id": "conv_fork"},
        ),
        ("PATCH", "/v1/sessions/conv_old", _OLD_SESSION_RELEASE),
    ]
    assert writes[6][2]["data"]["item_data"]["content"][0]["text"] == (
        _TERMINAL_REWIND_NOTICE.format(session_id="conv_fork")
    )


@pytest.mark.asyncio
async def test_terminal_rewind_waits_for_the_input_box_to_refill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The statusLine can report the restore before the input box shows the prompt again."""
    watch = forwarder._TerminalRewindWatch()

    rotated_to, _calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path, monkeypatch, draft="", later_drafts=[None, "Second prompt"], watch=watch
    )

    assert rotated_to == "conv_fork"
    assert read_active_session_id(bridge_dir) == "conv_fork"
    assert watch.draft_wait_until is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("submitted_later", "draft_wait_s"),
    [(True, 5.0), (False, -1.0)],
    ids=["prompt-sent", "wait-over"],
)
async def test_terminal_prompt_change_settles_before_a_later_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    submitted_later: bool,
    draft_wait_s: float,
) -> None:
    """A prompt id a hook reports, or whose wait ran out, stops reading the input box."""
    monkeypatch.setattr(forwarder, "_REWIND_DRAFT_WAIT_S", draft_wait_s)
    watch = forwarder._TerminalRewindWatch()

    rotated_to, calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path,
        monkeypatch,
        draft="",
        later_drafts=["Second prompt"],
        submitted_later=submitted_later,
        watch=watch,
    )

    assert rotated_to is None
    assert calls == []
    assert read_active_session_id(bridge_dir) == "conv_old"
    assert watch.draft_wait_until is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("draft", "next_prompt_id", "submitted"),
    [
        ("Second prompt", "prompt-rewound", True),
        ("", "prompt-rewound", False),
        ("A new prompt", "prompt-rewound", False),
        ("Second prompt", "prompt-before", False),
    ],
    ids=["sent-prompt", "empty-input", "unknown-draft", "same-prompt-id"],
)
async def test_terminal_prompt_change_without_a_restore_keeps_the_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    draft: str | None,
    next_prompt_id: str,
    submitted: bool,
) -> None:
    """Only a new, unsent prompt id with a chat prompt back in the input box rewinds."""
    rotated_to, calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path, monkeypatch, draft=draft, next_prompt_id=next_prompt_id, submitted=submitted
    )

    assert rotated_to is None
    assert read_active_session_id(bridge_dir) == "conv_old"
    assert all(method == "GET" for method, _, _ in calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("search_pages", [10, 1], ids=["both-read", "older-one-unread"])
async def test_terminal_rewind_to_a_repeated_prompt_keeps_the_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    search_pages: int,
) -> None:
    """
    The input box cannot tell which of two identical prompts was restored, so nothing forks.

    A search that stops before the chat's first message cannot rule out an older copy either.
    """
    monkeypatch.setattr(forwarder, "_REWIND_SEARCH_PAGE_SIZE", 2)
    monkeypatch.setattr(forwarder, "_REWIND_SEARCH_PAGES", search_pages)
    history = [
        *_TERMINAL_REWIND_HISTORY,
        _history_message(7, "user", "Second prompt"),
        _history_message(8, "assistant", "Second answer again"),
    ]

    rotated_to, calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path, monkeypatch, draft="Second prompt", history=history
    )

    assert rotated_to is None
    assert read_active_session_id(bridge_dir) == "conv_old"
    assert all(method == "GET" for method, _, _ in calls)


@pytest.mark.asyncio
async def test_terminal_rewind_retries_a_failed_chat_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed history read leaves the restore pending, so the next poll still forks once."""
    rotated_to, calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path,
        monkeypatch,
        draft="Second prompt",
        later_drafts=["Second prompt"],
        failed_history_reads=1,
    )

    assert rotated_to == "conv_fork"
    assert read_active_session_id(bridge_dir) == "conv_fork"
    fork_requests = [body for method, path, body in calls if path.endswith("/fork")]
    assert fork_requests == [{"before_item_id": "msg_3", "share_as_source": True}]


@pytest.mark.asyncio
async def test_terminal_rewind_on_an_older_server_keeps_the_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An older server refuses the fork's new fields; the chat keeps its history for good."""
    watch = forwarder._TerminalRewindWatch()

    rotated_to, calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path,
        monkeypatch,
        draft="Second prompt",
        later_drafts=["Second prompt"],
        fork_status=422,
        watch=watch,
    )

    assert rotated_to is None
    assert read_active_session_id(bridge_dir) == "conv_old"
    assert [(method, path) for method, path, _ in calls if method != "GET"] == [
        ("POST", "/v1/sessions/conv_old/fork")
    ]
    assert watch.draft_wait_until is None


@pytest.mark.asyncio
async def test_terminal_rewind_waits_out_a_rate_limit_on_the_old_chat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rate-limited release is sent again, so the old chat leaves the live bridge."""
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("omnigent.util.http_retry._sleep", record_sleep)

    rotated_to, calls, _bridge_dir = await _observe_terminal_prompt_change(
        tmp_path, monkeypatch, draft="Second prompt", old_patch_failures=[429]
    )

    assert rotated_to == "conv_fork"
    old_patches = [
        body
        for method, path, body in calls
        if (method, path) == ("PATCH", "/v1/sessions/conv_old")
    ]
    assert old_patches == [_OLD_SESSION_RELEASE, _OLD_SESSION_RELEASE]
    assert len(sleeps) == 1


@pytest.mark.asyncio
async def test_terminal_rewind_still_points_the_old_chat_on_when_its_release_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the terminal has moved, a failed release still leaves the old chat its notice."""
    rotated_to, calls, bridge_dir = await _observe_terminal_prompt_change(
        tmp_path,
        monkeypatch,
        draft="Second prompt",
        old_patch_failures=[httpx.ConnectError("server unreachable")],
    )

    assert rotated_to == "conv_fork"
    assert read_active_session_id(bridge_dir) == "conv_fork"
    assert [body["type"] for _, path, body in calls if path == "/v1/sessions/conv_old/events"] == [
        "external_session_status",
        "external_conversation_item",
        "external_session_superseded",
    ]


@pytest.mark.asyncio
async def test_resume_seen_claude_fork_does_not_create_second_omnigent_fork(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Resuming an already-seen Claude branch does not create another Omnigent fork.

    Claude branch transcripts retain ``forkedFrom`` metadata forever.
    This test fails if the forwarder treats that historical marker
    alone as a fresh `/fork` command after the hook recorded that the
    incoming Claude session had already been seen.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir(
        "conv_old",
        bridge_id="bridge_shared",
        workspace=tmp_path,
    )
    transcript_path = tmp_path / "fork.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "attachment",
                "timestamp": "2026-05-27T22:53:13.245Z",
                "sessionId": "claude_fork",
                "forkedFrom": {"sessionId": "claude_old"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "resume",
            "session_id": "claude_fork",
            "transcript_path": str(transcript_path),
            "omnigent_previous_claude_session_id": "claude_old",
            "omnigent_claude_session_was_seen": True,
        },
    )

    def handler(request: httpx.Request) -> httpx.Response:
        """
        Fail if the forwarder tries to create another Omnigent fork.

        :param request: Incoming request.
        :returns: Never returns.
        """
        raise AssertionError(f"unexpected Omnigent request: {request.method} {request.url}")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="http://ap") as client:
        hook_state = await forwarder._ensure_hook_state(
            bridge_dir,
            start_at_end=False,
            session_id="conv_old",
        )
        rotated_to = await forwarder._maybe_rotate_session_on_fork(
            client=client,
            session_id="conv_old",
            bridge_dir=bridge_dir,
            state=hook_state,
        )

    assert rotated_to is None
    assert read_active_session_id(bridge_dir) == "conv_old"


@pytest.mark.asyncio
async def test_forwarder_mirrors_external_session_id_after_hook_event(
    tmp_path: Path,
) -> None:
    """
    Forwarder PATCHes the Omnigent conversation with Claude's session id.

    After the bridge records a hook event carrying ``session_id``
    (every hook from Claude does), the forwarder's first loop pass
    PATCHes ``/v1/sessions/{id}`` with the captured value as
    ``external_session_id``. This is the mirror PR 2's resume flow
    depends on — without it, cold-resume has no way to recover the
    claude-side session that the bridge captured locally.
    """
    bridge_dir = tmp_path / "bridge"
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "a1b2c3d4-1234-5678-9abc-def012345678",
            "transcript_path": str(tmp_path / "session.jsonl"),
        },
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_abc",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        patch_request = await _get_recorded_request(server, method="PATCH")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # Path proves the PATCH targets the right session, and that it skips the
    # response's spawn-tree usage aggregate, which can outlast the client
    # timeout on a big tree.
    assert patch_request["path"] == "/v1/sessions/conv_abc?include_usage=false"
    # Body asserts the captured Claude id flowed through unchanged.
    # If the bridge state read returned the wrong key or the
    # request body construction dropped the field, the assertion
    # against the literal uuid catches it.
    assert patch_request["body"] == {
        "external_session_id": "a1b2c3d4-1234-5678-9abc-def012345678",
    }


@pytest.mark.asyncio
async def test_forwarder_mirrors_external_session_id_at_most_once(
    tmp_path: Path,
) -> None:
    """
    The mirror PATCH is one-shot per forwarder process.

    The forwarder loop polls every ``poll_interval_s``. Without the
    in-process latch the bridge state file still says
    ``claude_session_id=...`` on every tick, so the loop would
    PATCH on every iteration — hammering the server and racing the
    store's overwrite-protection on every poll. This test pumps the
    loop through multiple iterations (transcript posts) and asserts
    no second PATCH ever arrives.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    # Two assistant messages so the loop has work to do across at
    # least two ticks (the existing forwarder tests show this is
    # plenty for the loop to run multiple poll iterations).
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-1",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "first"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-2",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "second"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # ``StopFailure`` (not ``Stop``) so the hook still produces one status
    # POST — ``Stop`` no longer maps to a status (idle comes from PTY pane
    # activity). Its ``session_id`` is what the mirror PATCH latches onto;
    # the failed status is the third POST the loop-pump below consumes.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "StopFailure",
            "session_id": "claude-sid-once",
            "transcript_path": str(transcript_path),
        },
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_once",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # The first PATCH MUST land — covered by the previous test;
        # consume it so it doesn't pollute the residual-queue check.
        first_patch = await _get_recorded_request(server, method="PATCH")
        assert first_patch["body"]["external_session_id"] == "claude-sid-once"
        # Pump several POST requests through the loop — proves the
        # loop ran multiple iterations after the first PATCH. The
        # bridge state still carries claude_session_id; the only
        # reason no second PATCH arrives is the in-process latch.
        for _ in range(3):
            await _get_recorded_request(server, method="POST")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    # Drain whatever is left in the queue and assert no PATCH
    # snuck in. (queue.empty() with FIFO + post-cancel teardown
    # gives a consistent snapshot.)
    leftover_patches: list[dict[str, Any]] = []
    while not server.requests.empty():
        item = server.requests.get_nowait()
        if item.get("method") == "PATCH":
            leftover_patches.append(item)
    # If the latch broke, multiple PATCH requests would accumulate
    # across the ~3 iterations we forced. Asserting on the literal
    # list (not just length) gives a useful diff in failure output.
    assert leftover_patches == []


def _start_failing_patch_server(
    failures: int | None = None,
) -> tuple[ThreadingHTTPServer, threading.Thread, str, list[float]]:
    """
    Start a server that answers POSTs with 202 and PATCHes with 503.

    :param failures: How many PATCHes fail before the rest succeed with 200,
        or ``None`` to fail every PATCH.
    :returns: ``(server, thread, base_url, patch_times)``; ``patch_times``
        collects the monotonic arrival time of each PATCH.
    """
    patch_times: list[float] = []

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            del format, args

        def _reply(self, status: int) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(status)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def do_POST(self) -> None:
            self._reply(202)

        def do_PATCH(self) -> None:
            patch_times.append(time.monotonic())
            failing = failures is None or len(patch_times) <= failures
            self._reply(503 if failing else 200)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, thread, f"http://{host}:{port}", patch_times


@pytest.mark.asyncio
async def test_forwarder_backs_off_external_session_id_mirror_after_transient_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A transient mirror failure waits out a backoff instead of retrying every poll.

    The mirror PATCH runs inline before transcript forwarding, so retrying it
    on every poll while the server keeps failing (or timing out) would hold
    live output behind each attempt. The loop still retries after the backoff,
    because cold resume needs the value to land eventually.
    """
    monkeypatch.setattr(forwarder, "_EXTERNAL_SESSION_ID_RETRY_BASE_S", 0.3)
    monkeypatch.setattr(forwarder, "_EXTERNAL_SESSION_ID_RETRY_MAX_S", 0.3)
    bridge_dir = tmp_path / "bridge"
    (tmp_path / "session.jsonl").write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-sid-backoff",
            "transcript_path": str(tmp_path / "session.jsonl"),
        },
    )
    server, thread, base_url, patch_times = _start_failing_patch_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_backoff",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # ~1 s of 10 ms polls: every-poll retries would send dozens of PATCHes;
        # a 0.3 s backoff allows about four.
        await asyncio.sleep(1.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert 2 <= len(patch_times) <= 5, patch_times
    gaps = [later - earlier for earlier, later in itertools.pairwise(patch_times)]
    assert min(gaps) >= 0.25, gaps


@pytest.mark.asyncio
async def test_forwarder_stops_when_connect_races_with_external_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful TCP connection must not consume the forwarder's cancellation."""
    bridge_dir = tmp_path / "bridge"
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "SessionStart", "session_id": "claude-sid-cancel"},
    )
    server, thread, base_url, _ = _start_failing_patch_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_cancel",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0,
        )
    )
    original_cancel = CancelScope.cancel
    injected = False

    def cancel(scope: CancelScope, *args: Any, **kwargs: Any) -> None:
        nonlocal injected
        original_cancel(scope, *args, **kwargs)
        if not injected and scope._host_task is task and asyncio.current_task() is not task:
            # AnyIO cancels the parent after a connection succeeds. Cancel it
            # again before it resumes, so both requests share one exception.
            injected = True
            task.cancel()

    monkeypatch.setattr(CancelScope, "cancel", cancel)
    try:
        done, _ = await asyncio.wait({task}, timeout=1)
        assert injected, "The connection did not reach its cancellation scope"
        assert task in done, "The forwarder ignored its pending cancellation"
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


@pytest.mark.asyncio
async def test_forwarder_mirror_lands_once_the_server_recovers_then_stops(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    After transient mirror failures, the PATCH lands once the server answers, then stops.

    Cold resume needs ``external_session_id`` on the row, so failures may delay
    the mirror but never give it up, and a landed mirror is never re-sent.
    """
    monkeypatch.setattr(forwarder, "_EXTERNAL_SESSION_ID_RETRY_BASE_S", 0.02, raising=False)
    monkeypatch.setattr(forwarder, "_EXTERNAL_SESSION_ID_RETRY_MAX_S", 0.05, raising=False)
    bridge_dir = tmp_path / "bridge"
    (tmp_path / "session.jsonl").write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-sid-recovers",
            "transcript_path": str(tmp_path / "session.jsonl"),
        },
    )
    server, thread, base_url, patch_times = _start_failing_patch_server(failures=2)
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_recovers",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        deadline = time.monotonic() + 10.0
        while len(patch_times) < 3 and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert len(patch_times) == 3, patch_times
        # Latched: dozens of polls later, the landed mirror is not sent again.
        await asyncio.sleep(0.5)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert len(patch_times) == 3, patch_times


@pytest.mark.asyncio
async def test_forwarder_mirrors_external_session_id_captured_after_start(
    tmp_path: Path,
) -> None:
    """
    Polls before Claude reports its session id do not delay the mirror.

    The backoff applies only to failed PATCHes; until the bridge captures an
    id there is no request to back off from, so the mirror lands on the first
    poll after the id appears.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "SessionStart", "transcript_path": str(transcript_path)},
    )
    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_late",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    try:
        # Many polls with no captured id.
        await asyncio.sleep(0.3)
        record_hook_event(
            bridge_dir,
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "claude-sid-late",
                "transcript_path": str(transcript_path),
            },
        )
        patch_request = await _get_recorded_request(server, method="PATCH", timeout_s=1.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert patch_request["body"] == {"external_session_id": "claude-sid-late"}


@pytest.mark.asyncio
async def test_forwarder_does_not_mirror_when_hook_payload_lacks_session_id(
    tmp_path: Path,
) -> None:
    """
    No PATCH when the bridge has not captured a Claude session id.

    If the hook payload arrives without ``session_id`` (or the
    first poll happens before any hook record exists), the bridge
    state file has no ``claude_session_id`` field and the forwarder
    has nothing to mirror. The PATCH must not fire — otherwise we'd
    send a null/empty external_session_id and the route would 400.
    """
    bridge_dir = tmp_path / "bridge"
    # Hook event WITHOUT session_id so bridge state's
    # ``claude_session_id`` stays unset. The transcript_path field
    # is still present so the rest of the loop has something to
    # poll.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "transcript_path": str(tmp_path / "session.jsonl"),
        },
    )
    # Empty transcript file — the loop runs but produces no
    # transcript posts either.
    (tmp_path / "session.jsonl").write_text("", encoding="utf-8")

    server, thread, base_url = _start_recording_server()
    task = asyncio.create_task(
        forwarder.forward_claude_transcript_to_session(
            base_url=base_url,
            headers={},
            session_id="conv_nopatch",
            bridge_dir=bridge_dir,
            agent_name="claude-native-ui",
            start_at_end=False,
            poll_interval_s=0.01,
        )
    )
    # Let the loop run a few poll cycles. We can't await a request
    # since none should arrive, so sleep just long enough for the
    # loop to have iterated several times — well above the
    # 10 ms poll interval, well below any reasonable test budget.
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    server.shutdown()
    server.server_close()
    thread.join(timeout=5.0)

    drained: list[dict[str, Any]] = []
    while not server.requests.empty():
        drained.append(server.requests.get_nowait())
    methods = [request["method"] for request in drained]
    # If the forwarder sent ANY PATCH despite missing
    # claude_session_id, the bridge-state-read short-circuit broke
    # — a regression that would route empty/null
    # external_session_id values to the server.
    assert "PATCH" not in methods, f"unexpected PATCH(es): {drained}"
