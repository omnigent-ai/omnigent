"""A Claude native prompt that is gone from the terminal closes its web card.

Claude Code leaves a ``PermissionRequest`` hook running when the user answers ``Yes`` (or an
``AskUserQuestion``) in its terminal, and SIGTERMs it when they refuse. These tests cover the
hook reporting its termination, the runner closing prompts whose dialog is gone, and the server
closing terminal-mirrored prompts when a status edge proves the dialog went away.
"""

from __future__ import annotations

import asyncio
import functools
import io
import json
import os
import signal
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.harnesses.claude_native import bridge, hook
from omnigent.native import owner_claim
from omnigent.runner.app import create_runner_app
from omnigent.runner.resource_registry import (
    CLAUDE_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
)
from omnigent.runtime import pending_elicitations, session_stream
from omnigent.server import _elicitation_registry as registry
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.routes._sessions import common, orchestration
from omnigent.server.routes.sessions import routes_events, routes_hooks
from omnigent.server.schemas import ElicitationRequestParams
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

SESSION_ID = "conv_stale_prompt"
OWNER = "owner@example.test"
PERMISSION_POLICY = "claude_native_permission"
MCP_POLICY = "claude_native_mcp_elicitation"


def _claude_id(letter: str) -> str:
    return "elicit_claude_" + letter * 32


CLAUDE_ID_A = _claude_id("a")


@pytest.fixture
def server(tmp_path: Path) -> Iterator[Any]:
    registry.reset_for_tests()
    pending_elicitations.reset_for_tests()
    uri = f"sqlite:///{tmp_path / 'stale.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    session = conversations.create_conversation(workspace=str(tmp_path))
    permissions.grant(OWNER, session.id, LEVEL_OWNER)
    router = APIRouter()
    common = {
        "conversation_store": conversations,
        "agent_store": SqlAlchemyAgentStore(uri),
        "auth_provider": UnifiedAuthProvider(source="header", local_single_user=False),
        "permission_store": permissions,
    }
    routes_events.register_events_routes(router, **common)
    routes_hooks.register_hooks_routes(router, **common)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def omnigent_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=error.http_status,
            content={"error": {**error.details, "code": error.code, "message": error.message}},
        )

    app.include_router(router, prefix="/v1")
    with TestClient(app) as client:
        child = conversations.create_conversation(
            workspace=str(tmp_path), parent_conversation_id=session.id
        )
        permissions.grant(OWNER, child.id, LEVEL_OWNER)
        yield SimpleNamespace(
            client=client, session_id=session.id, child_id=child.id, conversations=conversations
        )
    registry.reset_for_tests()
    pending_elicitations.reset_for_tests()


# --------------------------------------------------------------------------------------------
# Approval-wait marker
# --------------------------------------------------------------------------------------------


def _bridge_dir(tmp_path: Path) -> Path:
    bridge_dir = tmp_path / "claude-native" / "digest"
    bridge_dir.mkdir(parents=True)
    (bridge_dir.parent / "approval-waits").mkdir()
    (bridge_dir / "bridge.json").write_text(
        json.dumps({"active_session_id": SESSION_ID, "conversation_id": SESSION_ID})
    )
    return bridge_dir


def test_owner_claim_extra_lines_are_validated_and_read_back(tmp_path: Path) -> None:
    owner_claim.write_owner_claim(
        tmp_path,
        filename="claim",
        extra={"ok": "1", "": "x", "empty": "", "bad=key": "x", "bad\nkey": "x", "multi": "a\nb"},
    )

    claim, fields = owner_claim.read_owner_claim_fields(tmp_path, filename="claim")  # type: ignore[misc]

    assert fields["ok"] == "1"
    assert not {"", "empty", "bad", "multi"} & set(fields)
    assert owner_claim.read_owner_claim(tmp_path, filename="claim") == claim
    assert claim.pid == os.getpid()
    assert owner_claim.read_owner_claim_fields(tmp_path, filename="missing") is None


def test_approval_wait_marker_records_the_elicitation_and_stays_compatible(tmp_path: Path) -> None:
    bridge_dir = _bridge_dir(tmp_path)
    marker = bridge.approval_wait_marker_path(SESSION_ID, bridge_dir=bridge_dir)
    before = time.monotonic()

    with bridge.hold_approval_wait_marker(marker, elicitation_id=CLAUDE_ID_A, kind="permission"):
        [found] = bridge.fresh_approval_wait_elicitations(SESSION_ID, bridge_dir=bridge_dir)
        assert found.elicitation_id == CLAUDE_ID_A
        assert found.kind == "permission"
        assert found.pid == os.getpid()
        assert found.started_at is not None and before <= found.started_at <= time.monotonic()
        assert bridge.fresh_approval_wait_markers(SESSION_ID, bridge_dir=bridge_dir) == [
            found.name
        ]
        claim = owner_claim.read_owner_claim(marker.parent, filename=marker.name)
        assert claim is not None and claim.pid == os.getpid()

    assert not marker.exists()
    assert bridge.fresh_approval_wait_elicitations(SESSION_ID, bridge_dir=bridge_dir) == []


def test_a_marker_without_an_elicitation_id_still_holds_input_but_names_nothing(
    tmp_path: Path,
) -> None:
    bridge_dir = _bridge_dir(tmp_path)
    marker = bridge.approval_wait_marker_path(SESSION_ID, bridge_dir=bridge_dir)

    with bridge.hold_approval_wait_marker(marker):
        assert bridge.fresh_approval_wait_markers(SESSION_ID, bridge_dir=bridge_dir) == [
            marker.name
        ]
        assert bridge.fresh_approval_wait_elicitations(SESSION_ID, bridge_dir=bridge_dir) == []


def test_markers_with_a_mismatched_pid_or_an_invalid_id_name_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "approval-waits"
    root.mkdir()
    monkeypatch.setattr(bridge, "_APPROVAL_WAIT_ROOT", root)
    monkeypatch.setattr("omnigent.inner._proc.process_alive", lambda pid: True)
    now = time.monotonic()
    _write_wait(root, 101, _claude_id("1"), now)
    _write_wait(root, 102, _claude_id("2"), now, file_pid=999)  # the file names another pid
    _write_wait(root, 103, "elicit_claude_nothex", now)
    _write_wait(root, 104, "elicit_evaluate_" + "a" * 32, now)

    found = bridge.fresh_approval_wait_elicitations(SESSION_ID)

    assert [marker.elicitation_id for marker in found] == [_claude_id("1")]


def test_a_marker_whose_owner_is_gone_names_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "approval-waits"
    root.mkdir()
    monkeypatch.setattr(bridge, "_APPROVAL_WAIT_ROOT", root)
    monkeypatch.setattr("omnigent.inner._proc.process_alive", lambda pid: False)
    _write_wait(root, 101, _claude_id("1"), time.monotonic())

    assert bridge.fresh_approval_wait_elicitations(SESSION_ID) == []


# --------------------------------------------------------------------------------------------
# Hook
# --------------------------------------------------------------------------------------------

FIXED_ID = _claude_id("f")
POLICY_URL = "http://127.0.0.1:9/v1/sessions/conv_stale_prompt/hooks/permission-request"
EVENTS_URL = "http://127.0.0.1:9/v1/sessions/conv_stale_prompt/events"


class _FakeHttpxClient:
    """Stands in for ``httpx.Client``; each test sets what the parked POST does."""

    posts: list[tuple[str, dict[str, Any]]] = []
    on_construct: Any = None
    on_policy_post: Any = None
    event_statuses: list[int] = []
    event_headers: list[dict[str, str]] = []

    def __init__(self, **kwargs: Any) -> None:
        self.headers = dict(kwargs.get("headers") or {})
        if _FakeHttpxClient.on_construct is not None:
            _FakeHttpxClient.on_construct()

    def __enter__(self) -> _FakeHttpxClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def post(self, url: str, json: dict[str, Any] | None = None) -> httpx.Response:
        _FakeHttpxClient.posts.append((url, json or {}))
        if url == EVENTS_URL:
            _FakeHttpxClient.event_headers.append(self.headers)
            code = (
                _FakeHttpxClient.event_statuses.pop(0) if _FakeHttpxClient.event_statuses else 200
            )
            return httpx.Response(code, request=httpx.Request("POST", url))
        handler = _FakeHttpxClient.on_policy_post
        return (
            handler()
            if handler is not None
            else httpx.Response(200, request=httpx.Request("POST", url))
        )


@pytest.fixture
def fake_httpx(monkeypatch: pytest.MonkeyPatch) -> type[_FakeHttpxClient]:
    _FakeHttpxClient.posts = []
    _FakeHttpxClient.on_construct = None
    _FakeHttpxClient.on_policy_post = None
    _FakeHttpxClient.event_statuses = []
    _FakeHttpxClient.event_headers = []
    monkeypatch.setattr(httpx, "Client", _FakeHttpxClient)
    return _FakeHttpxClient


def _terminate_self_and_block() -> None:
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(10)  # the handler raises out of this sleep


def _handlers() -> dict[int, Any]:
    return {
        signum: signal.getsignal(signum)
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
    }


def _run_hook_wait(tmp_path: Path, **kwargs: Any) -> tuple[httpx.Response | None, Path]:
    marker = bridge.approval_wait_marker_path(SESSION_ID, bridge_dir=_bridge_dir(tmp_path))
    response = hook._post_hook_with_reattach(
        POLICY_URL,
        {"authorization": "initial"},
        {"tool_name": "Bash"},
        "claude permission",
        wait_marker=marker,
        elicitation_id=FIXED_ID,
        resolved_url=EVENTS_URL,
        wait_kind="permission",
        **kwargs,
    )
    return response, marker


def test_sigterm_mid_poll_reports_the_prompt_closed_and_exits_cleanly(
    tmp_path: Path, fake_httpx: type[_FakeHttpxClient], capsys: pytest.CaptureFixture[str]
) -> None:
    fake_httpx.on_policy_post = _terminate_self_and_block
    handlers = _handlers()

    with pytest.raises(SystemExit) as exit_info:
        _run_hook_wait(tmp_path)

    assert exit_info.value.code == 0
    [(policy_url, body), (events_url, resolved)] = fake_httpx.posts
    assert policy_url == POLICY_URL
    assert body["_omnigent_elicitation_id"] == FIXED_ID
    assert events_url == EVENTS_URL
    assert resolved == {
        "type": "external_elicitation_resolved",
        "data": {"elicitation_id": FIXED_ID},
    }
    assert not list((tmp_path / "claude-native" / "approval-waits").iterdir())
    assert _handlers() == handlers
    assert capsys.readouterr().out == ""


def test_the_minted_elicitation_id_is_the_one_reported(
    tmp_path: Path, fake_httpx: type[_FakeHttpxClient]
) -> None:
    fake_httpx.on_policy_post = _terminate_self_and_block
    marker = bridge.approval_wait_marker_path(SESSION_ID, bridge_dir=_bridge_dir(tmp_path))

    with pytest.raises(SystemExit):
        hook._post_hook_with_reattach(
            POLICY_URL, {}, {}, "claude permission", wait_marker=marker, resolved_url=EVENTS_URL
        )

    [(_, body), (_, resolved)] = fake_httpx.posts
    minted = body["_omnigent_elicitation_id"]
    assert minted.startswith("elicit_claude_") and len(minted) == len("elicit_claude_") + 32
    assert resolved["data"]["elicitation_id"] == minted


def test_sigterm_before_the_first_post_posts_nothing(
    tmp_path: Path, fake_httpx: type[_FakeHttpxClient]
) -> None:
    fake_httpx.on_construct = _terminate_self_and_block
    handlers = _handlers()

    with pytest.raises(SystemExit) as exit_info:
        _run_hook_wait(tmp_path)

    assert exit_info.value.code == 0
    assert fake_httpx.posts == []
    assert _handlers() == handlers


def test_a_web_verdict_posts_no_resolve_and_restores_signal_handlers(
    tmp_path: Path, fake_httpx: type[_FakeHttpxClient]
) -> None:
    verdict = httpx.Response(
        200, request=httpx.Request("POST", POLICY_URL), content=b'{"hookSpecificOutput": {}}'
    )
    fake_httpx.on_policy_post = lambda: verdict
    handlers = _handlers()

    response, marker = _run_hook_wait(tmp_path)

    assert response is verdict
    assert [url for url, _ in fake_httpx.posts] == [POLICY_URL]
    assert _handlers() == handlers
    assert not marker.exists()


def test_the_parent_dying_resolves_the_prompt_and_exits(
    tmp_path: Path, fake_httpx: type[_FakeHttpxClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    def getppid() -> int:
        calls["n"] += 1
        return 4242 if calls["n"] == 1 else 1  # reparented to init once Claude is gone

    monkeypatch.setattr(hook.os, "getppid", getppid)
    monkeypatch.setattr(hook, "_PARENT_WATCH_INTERVAL_S", 0.2)
    fake_httpx.on_policy_post = lambda: time.sleep(10)  # type: ignore[func-returns-value]
    handlers = _handlers()

    with pytest.raises(SystemExit) as exit_info:
        _run_hook_wait(tmp_path)

    assert exit_info.value.code == 0
    assert [url for url, _ in fake_httpx.posts] == [POLICY_URL, EVENTS_URL]
    assert _handlers() == handlers


def test_the_watchdog_is_stopped_before_the_resolve_is_posted(
    tmp_path: Path, fake_httpx: type[_FakeHttpxClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    monkeypatch.setattr(
        hook, "_start_parent_death_watchdog", lambda: lambda: order.append("watchdog")
    )
    monkeypatch.setattr(
        hook,
        "_post_external_elicitation_resolved",
        lambda *args, **kwargs: order.append("resolve"),
    )
    fake_httpx.on_policy_post = _terminate_self_and_block

    with pytest.raises(SystemExit):
        _run_hook_wait(tmp_path)

    assert order[:2] == ["watchdog", "resolve"]


def test_the_resolve_retires_the_rejected_bearer_before_renewing(
    fake_httpx: type[_FakeHttpxClient],
) -> None:
    fake_httpx.event_statuses = [401, 200]
    calls: list[tuple[str, dict[str, str] | None]] = []

    def reauth() -> dict[str, str]:
        calls.append(("reauth", None))
        return {"authorization": "fresh"}

    reauth.reject_headers = lambda rejected: calls.append(("reject", dict(rejected)))  # type: ignore[attr-defined]

    hook._post_external_elicitation_resolved(
        EVENTS_URL,
        {"authorization": "stale"},
        FIXED_ID,
        "claude permission",
        trust_env=False,
        reauth=reauth,
    )

    assert calls == [("reject", {"authorization": "stale"}), ("reauth", None)]
    assert fake_httpx.event_headers == [{"authorization": "stale"}, {"authorization": "fresh"}]


def test_the_resolve_uses_the_headers_the_wait_renewed(
    tmp_path: Path, fake_httpx: type[_FakeHttpxClient]
) -> None:
    calls = {"n": 0}

    def policy_post() -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(401, request=httpx.Request("POST", POLICY_URL))
        _terminate_self_and_block()
        raise AssertionError("unreachable")

    fake_httpx.on_policy_post = policy_post

    with pytest.raises(SystemExit):
        _run_hook_wait(tmp_path, reauth=lambda: {"authorization": "renewed"})

    assert fake_httpx.event_headers == [{"authorization": "renewed"}]


def test_a_failing_resolve_never_raises(
    fake_httpx: type[_FakeHttpxClient],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def down(*args: Any, **kwargs: Any) -> None:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(_FakeHttpxClient, "post", down)

    hook._post_external_elicitation_resolved(
        EVENTS_URL, {}, FIXED_ID, "claude permission", trust_env=False, reauth=None
    )

    assert "could not report the closed prompt" in capsys.readouterr().err


def _run_permission_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response: httpx.Response | None,
    tool_name: str,
) -> tuple[str, dict[str, Any]]:
    seen: dict[str, Any] = {}

    def post(*args: Any, **kwargs: Any) -> httpx.Response | None:
        seen.update(kwargs)
        return response

    monkeypatch.setattr(hook, "_post_hook_with_reattach", post)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps({"tool_name": tool_name, "tool_input": {}, "session_id": "claude"})
        ),
    )
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    bridge_dir = _bridge_dir(tmp_path)
    assert (
        hook._main_permission_request(
            ["--bridge-dir", str(bridge_dir), "--omnigent-server-url", "http://127.0.0.1:9"]
        )
        == 0
    )
    return out.getvalue(), seen


def _empty_200(resolved_elsewhere: bool) -> httpx.Response:
    headers = {"X-Omnigent-Elicitation-Resolved-Elsewhere": "1"} if resolved_elsewhere else {}
    return httpx.Response(200, headers=headers)


def test_an_answered_elsewhere_question_is_not_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, seen = _run_permission_hook(tmp_path, monkeypatch, _empty_200(True), "AskUserQuestion")

    assert out == ""
    assert seen["wait_kind"] == "permission"
    assert seen["resolved_url"] == EVENTS_URL


def test_an_unanswered_question_is_still_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, _ = _run_permission_hook(tmp_path, monkeypatch, _empty_200(False), "AskUserQuestion")

    decision = json.loads(out)["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "deny"
    assert decision["message"] == hook._ASK_USER_QUESTION_UNAVAILABLE_MESSAGE


def test_an_unreachable_server_still_denies_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, _ = _run_permission_hook(tmp_path, monkeypatch, None, "AskUserQuestion")

    assert json.loads(out)["hookSpecificOutput"]["decision"]["behavior"] == "deny"


# --------------------------------------------------------------------------------------------
# Runner
# --------------------------------------------------------------------------------------------


def _write_wait(
    root: Path,
    slot: int,
    elicitation_id: str,
    started_at: float,
    kind: str = "permission",
    *,
    file_pid: int | None = None,
) -> None:
    """Write the marker of a hook with pid *slot*; *file_pid* names the file for another pid."""
    name = f"{bridge._approval_wait_digest(SESSION_ID)}.{file_pid or slot}.wait"
    lines = [
        str(slot),
        f"pid_ns={owner_claim.current_pid_namespace() or ''}",
        f"boot={owner_claim.current_boot_id() or ''}",
        f"elicitation_id={elicitation_id}",
        f"started_at={started_at:.6f}",
        f"kind={kind}",
    ]
    (root / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def wait_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "approval-waits"
    root.mkdir()
    monkeypatch.setattr(bridge, "_APPROVAL_WAIT_ROOT", root)
    # The fake hooks' pids are not real processes.
    monkeypatch.setattr("omnigent.inner._proc.process_alive", lambda pid: True)
    return root


async def _settle() -> None:
    """Yield to the loop until the runner's background posts (mock transport) have finished."""
    for _ in range(500):
        await asyncio.sleep(0)


def _run_runner(scenario: Any, *, event_statuses: list[int] | None = None) -> list[dict[str, Any]]:
    """Run *scenario* against a runner app; returns the events it posted to the server.

    :param event_statuses: Status codes the server answers successive event posts with.
    """
    posted: list[dict[str, Any]] = []
    statuses = list(event_statuses or [])

    def server_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"/v1/sessions/{SESSION_ID}/events":
            posted.append(json.loads(request.content))
            if statuses:
                return httpx.Response(statuses.pop(0), json={})
        return httpx.Response(200, json={})

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(server_handler), base_url="http://server.test"
        ) as server:
            registry_ = SessionResourceRegistry()
            # No harness process is needed to exercise the runner's HTTP and status paths.
            process_manager = AsyncMock()
            process_manager.set_respawn_hook = Mock()
            app = create_runner_app(
                process_manager=process_manager, server_client=server, resource_registry=registry_
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://runner.test"
            ) as runner:
                await scenario(registry_, runner)
                await _settle()

    asyncio.run(asyncio.wait_for(run(), timeout=60))
    return [event for event in posted if event.get("type") == "external_elicitation_resolved"]


def _close_dialog(registry_: SessionResourceRegistry, observed_at: float | None = None) -> None:
    """Publish the terminal's unblocked report as the watcher does, with its observation time."""
    registry_._status_observed_at[SESSION_ID] = (
        time.monotonic() if observed_at is None else observed_at
    )
    try:
        registry_._session_status_publisher(SESSION_ID, "running", None)
    finally:
        registry_._status_observed_at.pop(SESSION_ID, None)


def _released(posted: list[dict[str, Any]]) -> list[str]:
    return [event["data"]["elicitation_id"] for event in posted]


def test_a_dialog_closing_releases_markers_started_before_the_edge(wait_root: Path) -> None:
    now = time.monotonic()
    _write_wait(wait_root, 101, _claude_id("b"), now - 5)
    _write_wait(wait_root, 102, _claude_id("c"), now + 1000)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        publish = registry_._session_status_publisher
        publish(SESSION_ID, "running", "permission prompt")
        _close_dialog(registry_)
        # A repeated edge must not post the same id again.
        publish(SESSION_ID, "running", "permission prompt")
        _close_dialog(registry_)

    assert _released(_run_runner(scenario)) == [_claude_id("b")]


def test_a_forwarder_edge_between_does_not_hide_the_real_unblocked_edge(wait_root: Path) -> None:
    _write_wait(wait_root, 101, _claude_id("b"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        publish = registry_._session_status_publisher
        publish(SESSION_ID, "running", "permission prompt")
        # A PreToolUse forwarder edge clears the dialog record but not the terminal's report.
        response = await runner.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={"type": "external_session_status", "data": {"status": "running"}},
        )
        assert response.status_code < 500, response.text
        _close_dialog(registry_)

    assert _released(_run_runner(scenario)) == [_claude_id("b")]


def test_a_marker_started_after_the_watcher_saw_the_edge_is_spared(wait_root: Path) -> None:
    now = time.monotonic()
    _write_wait(wait_root, 101, _claude_id("b"), now - 5)
    _write_wait(wait_root, 102, _claude_id("c"), now - 0.5)  # shown while the edge was queued

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        publish = registry_._session_status_publisher
        publish(SESSION_ID, "running", "permission prompt")
        _close_dialog(registry_, now - 1)  # when the watcher saw the report

    assert _released(_run_runner(scenario)) == [_claude_id("b")]


def test_a_transient_failure_posting_the_release_is_retried(
    wait_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner import app as runner_app

    monkeypatch.setattr(runner_app, "_APPROVAL_WAIT_RESOLVE_RETRY_DELAYS_S", (0.0, 0.0))
    _write_wait(wait_root, 101, _claude_id("b"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        registry_._session_status_publisher(SESSION_ID, "running", "permission prompt")
        _close_dialog(registry_)

    # The server fails once, then accepts: two attempts, both for the same prompt.
    assert _released(_run_runner(scenario, event_statuses=[503, 200])) == [_claude_id("b")] * 2


def test_a_rejected_release_is_not_retried(
    wait_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner import app as runner_app

    monkeypatch.setattr(runner_app, "_APPROVAL_WAIT_RESOLVE_RETRY_DELAYS_S", (0.0, 0.0))
    _write_wait(wait_root, 101, _claude_id("b"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        registry_._session_status_publisher(SESSION_ID, "running", "permission prompt")
        _close_dialog(registry_)

    assert _released(_run_runner(scenario, event_statuses=[400, 200])) == [_claude_id("b")]


def test_an_unblocked_edge_with_no_observation_time_releases_nothing(wait_root: Path) -> None:
    _write_wait(wait_root, 101, _claude_id("b"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        registry_._session_status_publisher(SESSION_ID, "running", "permission prompt")
        # Not through the watcher: nothing says when the report was seen.
        registry_._session_status_publisher(SESSION_ID, "running", None)

    assert _run_runner(scenario) == []


def test_a_failed_release_is_retried_by_the_next_edge_but_not_while_in_flight(
    wait_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runner import app as runner_app

    monkeypatch.setattr(runner_app, "_APPROVAL_WAIT_RESOLVE_RETRY_DELAYS_S", ())
    _write_wait(wait_root, 101, _claude_id("b"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        publish = registry_._session_status_publisher
        publish(SESSION_ID, "running", "permission prompt")
        _close_dialog(registry_)  # the server rejects this one
        await _settle()
        publish(SESSION_ID, "running", "permission prompt")
        _close_dialog(registry_)  # not reported yet, so it is posted again

    assert _released(_run_runner(scenario, event_statuses=[400, 200])) == [_claude_id("b")] * 2


def test_an_inferred_edge_does_not_release_anything(wait_root: Path) -> None:
    _write_wait(wait_root, 101, _claude_id("b"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        publish = registry_._session_status_publisher
        publish(SESSION_ID, "running", "permission prompt")
        publish(SESSION_ID, "running", None, inferred=True)

    assert _run_runner(scenario) == []


def test_a_forwarded_running_edge_does_not_release_a_prompt(wait_root: Path) -> None:
    _write_wait(wait_root, 101, _claude_id("b"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        registry_._session_status_publisher(SESSION_ID, "running", "permission prompt")
        # A PreToolUse forwarder edge carries no reason, but says nothing about the dialog.
        response = await runner.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={"type": "external_session_status", "data": {"status": "running"}},
        )
        assert response.status_code < 500, response.text

    assert _run_runner(scenario) == []


@pytest.mark.parametrize(
    "data",
    [{"status": "idle", "turn_completed": True}, {"status": "failed"}],
    ids=["turn-completed", "failed"],
)
def test_a_forwarded_turn_end_does_not_release_markers(
    wait_root: Path, data: dict[str, Any]
) -> None:
    _write_wait(wait_root, 101, _claude_id("1"), time.monotonic() - 5)
    _write_wait(wait_root, 102, _claude_id("2"), time.monotonic() - 1, kind="mcp_elicitation")

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        response = await runner.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={"type": "external_session_status", "data": data},
        )
        assert response.status_code < 500, response.text

    # The forwarder may be replaying an older turn's Stop; the server decides, with its turn guard.
    assert _run_runner(scenario) == []


def test_an_idle_without_turn_completion_keeps_markers(wait_root: Path) -> None:
    _write_wait(wait_root, 101, _claude_id("1"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        response = await runner.post(
            f"/v1/sessions/{SESSION_ID}/events",
            json={"type": "external_session_status", "data": {"status": "idle"}},
        )
        assert response.status_code < 500, response.text

    assert _run_runner(scenario) == []


def test_deleting_the_session_releases_markers(wait_root: Path) -> None:
    _write_wait(wait_root, 101, _claude_id("1"), time.monotonic() - 5)

    async def scenario(registry_: SessionResourceRegistry, runner: httpx.AsyncClient) -> None:
        response = await runner.delete(f"/v1/sessions/{SESSION_ID}")
        assert response.status_code < 500, response.text

    assert _released(_run_runner(scenario)) == [_claude_id("1")]


# --------------------------------------------------------------------------------------------
# Fast-answer backstop in the terminal watcher
# --------------------------------------------------------------------------------------------

_RULE = "─" * 32
_IDLE_PANE = "\n".join(["● Done.", "", _RULE, "❯ ", _RULE, "  ⏸ manual mode on"])
_PROMPT_PANE = "Bash command\n  ls\n\nDo you want to proceed?\n ❯ 1. Yes\n   2. No\n"
# Non-blank, no dialog Omnigent recognizes, and no composer: a clipped or unknown dialog.
_CLIPPED_PANE = "Bash command\n  ls -la /some/very/long/path\n"


class _Terminal:
    program_status = None
    args: list[str] = []
    socket_path = "socket"
    tmux_target = "target"
    diagnostic_id = "diag"
    running = True

    def __init__(self, pane: str | None, captured_at: float | None) -> None:
        self.pane = pane
        self._last_capture_at = captured_at
        self.lifecycle_trace = SimpleNamespace(
            launch_id="launch", note_activity=lambda: None, note_exit=lambda: None
        )
        self.watcher: dict[str, Any] = {}

    def last_pane_text(self) -> str | None:
        return self.pane

    def start_idle_watcher_thread(self, **kwargs: Any) -> None:
        self.watcher = kwargs


def _tick_terminal(
    terminal: _Terminal,
    *,
    active: bool = True,
    blocked_on: str | None = None,
    lose_terminal_after_tick: bool = False,
) -> list[tuple[str, str]]:
    resolved: list[tuple[str, str]] = []
    ownership = {"owned": True}

    async def run() -> None:
        registry_ = SessionResourceRegistry()
        registry_._terminal_registry = SimpleNamespace(  # type: ignore[assignment]
            get=lambda *args: terminal if ownership["owned"] else object()
        )
        registry_.set_session_status_publisher(lambda *args, **kwargs: None)
        registry_.set_claude_approval_wait_resolver(
            lambda session_id, *, elicitation_id: resolved.append((session_id, elicitation_id))
        )
        poller = SimpleNamespace(
            active=active,
            blocked_on=blocked_on,
            observation_version=0,
            reports_idle=True,
            tick=lambda: None,
            retire=lambda: None,
        )
        registry_._build_claude_native_status_poller = lambda **kwargs: poller  # type: ignore[method-assign]
        registry_._start_terminal_activity_watcher(
            SESSION_ID,
            "claude",
            "main",
            terminal,
            CLAUDE_NATIVE_TERMINAL_ROLE,
            Mock(),  # type: ignore[arg-type]
        )
        terminal.watcher["on_tick"]()
        if lose_terminal_after_tick:
            ownership["owned"] = False  # replaced before the queued report is delivered
        await asyncio.sleep(0.05)

    asyncio.run(run())
    return resolved


def _two_waits(wait_root: Path) -> float:
    now = time.monotonic()
    _write_wait(wait_root, 101, _claude_id("7"), now - 10)
    _write_wait(wait_root, 102, _claude_id("8"), now - 1)
    _write_wait(wait_root, 103, _claude_id("9"), now - 10, kind="mcp_elicitation")
    return now


def test_a_fast_answer_with_no_dialog_on_screen_releases_only_the_aged_permission_marker(
    wait_root: Path,
) -> None:
    now = _two_waits(wait_root)

    resolved = _tick_terminal(_Terminal(_IDLE_PANE, now))

    assert resolved == [(SESSION_ID, _claude_id("7"))]


def test_a_terminal_replaced_before_delivery_reports_nothing(wait_root: Path) -> None:
    now = _two_waits(wait_root)

    assert _tick_terminal(_Terminal(_IDLE_PANE, now), lose_terminal_after_tick=True) == []


def test_a_nonblank_pane_without_a_composer_keeps_the_marker(wait_root: Path) -> None:
    now = _two_waits(wait_root)

    assert _tick_terminal(_Terminal(_CLIPPED_PANE, now)) == []


def test_a_visible_dialog_keeps_the_marker(wait_root: Path) -> None:
    now = _two_waits(wait_root)

    assert _tick_terminal(_Terminal(_PROMPT_PANE, now)) == []


@pytest.mark.parametrize("pane", [None, "   \n"], ids=["no-capture", "blank-capture"])
def test_an_empty_capture_keeps_the_marker(wait_root: Path, pane: str | None) -> None:
    now = _two_waits(wait_root)

    assert _tick_terminal(_Terminal(pane, now)) == []


def test_a_capture_from_before_the_grace_keeps_the_marker(wait_root: Path) -> None:
    now = _two_waits(wait_root)

    assert _tick_terminal(_Terminal(_IDLE_PANE, now - 9)) == []


def test_a_blocked_or_inactive_poller_keeps_the_marker(wait_root: Path) -> None:
    now = _two_waits(wait_root)

    assert _tick_terminal(_Terminal(_IDLE_PANE, now), blocked_on="permission prompt") == []
    assert _tick_terminal(_Terminal(_IDLE_PANE, now), active=False) == []


# --------------------------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------------------------


class _HookRequest:
    """A hook request whose client stays connected, like Claude waiting on its hook."""

    def __init__(self) -> None:
        self.state = SimpleNamespace()

    async def receive(self) -> dict[str, Any]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def _params(policy_name: str) -> ElicitationRequestParams:
    return ElicitationRequestParams(
        mode="form",
        message="Claude wants to call **Bash**",
        requestedSchema=None,
        url=None,
        phase="pre_tool_use",
        policy_name=policy_name,
    )


def _park(
    server: Any,
    elicitation_id: str,
    policy_name: str = PERMISSION_POLICY,
    timeout_s: float = 30.0,
    session_id: str | None = None,
) -> Any:
    request = _HookRequest()
    session_id = session_id or server.session_id
    task = server.client.portal.start_task_soon(
        lambda: orchestration._publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=_params(policy_name),
            timeout_s=timeout_s,
            elicitation_id=elicitation_id,
        )
    )
    deadline = time.monotonic() + 5
    while registry._harness_parked_elicitations.get(elicitation_id) is None:
        assert time.monotonic() < deadline, "the prompt never parked"
        time.sleep(0.01)
    return SimpleNamespace(request=request, task=task)


def _finish(server: Any, elicitation_id: str, park: Any) -> None:
    """End a parked wait the test left open; the event belongs to the server's loop."""
    parked = registry._harness_parked_elicitations[elicitation_id]
    server.client.portal.call(parked.resolved_elsewhere.set)
    park.task.result(timeout=5)


def _age(elicitation_id: str, seconds: float = 1.0) -> None:
    """Make a parked prompt look *seconds* older than the status edge that follows."""
    registry._harness_parked_elicitations[elicitation_id].parked_at -= seconds


def _drain_deferred_clears(server: Any) -> None:
    """Wait for every scheduled grace clear to run, instead of sleeping past the grace."""

    async def drain() -> None:
        tasks = list(common._deferred_elicitation_clear_tasks)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    server.client.portal.call(drain)


def _post_event(
    server: Any, body: dict[str, Any], session_id: str | None = None
) -> httpx.Response:
    return server.client.post(
        f"/v1/sessions/{session_id or server.session_id}/events",
        json=body,
        headers={"X-Forwarded-Email": OWNER},
    )


def _status(
    server: Any, status: str | None = None, session_id: str | None = None, **data: Any
) -> None:
    if status is not None:
        data["status"] = status
    response = _post_event(server, {"type": "external_session_status", "data": data}, session_id)
    assert response.status_code == 202, response.text


def _is_pending(server: Any, elicitation_id: str, session_id: str | None = None) -> bool:
    return (
        pending_elicitations.lookup(
            elicitation_id, conversation_id=session_id or server.session_id
        )
        is not None
    )


def _mirror_into(parent_id: str, child_id: str, elicitation_id: str) -> None:
    """Show a sub-agent's prompt in its parent's stream, as the ancestor mirror does."""
    params = _params(PERMISSION_POLICY).model_dump()
    params["target_session_id"] = child_id
    pending_elicitations.record_publish(
        parent_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "params": params,
        },
    )


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    original = session_stream.publish

    def record(conversation_id: str, event: dict[str, Any], **kwargs: Any) -> int:
        if event.get("type") == "response.elicitation_resolved":
            events.append(event)
        return original(conversation_id, event, **kwargs)

    monkeypatch.setattr(session_stream, "publish", record)
    return events


def _resolutions(events: list[dict[str, Any]], elicitation_id: str) -> list[dict[str, Any]]:
    return [event for event in events if event["elicitation_id"] == elicitation_id]


def test_a_turn_completing_closes_parked_claude_prompts_only(
    server: Any, published: list[dict[str, Any]]
) -> None:
    permission = _park(server, "elicit_claude_" + "a" * 32)
    mcp = _park(server, "elicit_claude_" + "b" * 32, MCP_POLICY)
    policy = _park(server, "elicit_evaluate_" + "c" * 32, "some_policy")

    _status(server, "idle", turn_completed=True)

    assert permission.task.result(timeout=5) is None
    assert mcp.task.result(timeout=5) is None
    assert permission.request.state.elicitation_resolved_elsewhere is True
    assert _resolutions(published, "elicit_claude_" + "a" * 32) == [
        {"type": "response.elicitation_resolved", "elicitation_id": "elicit_claude_" + "a" * 32}
    ]
    assert not _is_pending(server, "elicit_claude_" + "a" * 32)
    assert not _is_pending(server, "elicit_claude_" + "b" * 32)
    assert _is_pending(server, "elicit_evaluate_" + "c" * 32)
    assert not policy.task.done()
    policy_parked = registry._harness_parked_elicitations.get("elicit_evaluate_" + "c" * 32)
    assert policy_parked is not None and not policy_parked.resolved_elsewhere.is_set()
    _finish(server, "elicit_evaluate_" + "c" * 32, policy)


def test_a_failed_status_closes_parked_claude_prompts(server: Any) -> None:
    permission = _park(server, "elicit_claude_" + "a" * 32)

    _status(server, "failed")

    assert permission.task.result(timeout=5) is None
    assert not _is_pending(server, "elicit_claude_" + "a" * 32)


def test_an_idle_without_turn_completion_keeps_the_prompt(server: Any) -> None:
    permission = _park(server, "elicit_claude_" + "a" * 32)

    _status(server, "idle")

    assert not permission.task.done()
    _finish(server, "elicit_claude_" + "a" * 32, permission)


def test_a_grace_pending_prompt_is_closed_when_the_turn_ends(
    server: Any, published: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._HARNESS_ELICITATION_REPARK_GRACE_S", 30.0
    )
    eid = "elicit_claude_" + "d" * 32
    # The hook's poll was severed, so nothing is parked and the card waits out the grace.
    park = _park(server, eid, timeout_s=0.2)
    assert park.task.result(timeout=5) is None
    assert _is_pending(server, eid)

    _status(server, "idle", turn_completed=True)

    assert not _is_pending(server, eid)
    assert [event.get("reason") for event in _resolutions(published, eid)] == [None]


def test_a_forwarded_running_edge_does_not_end_a_dialog(server: Any) -> None:
    eid = _claude_id("a")
    _status(server, "running", blocked_on="permission prompt")
    permission = _park(server, eid)
    _age(eid)

    # A hook forwarder's edge carries no reason because it never looked at the terminal.
    _status(server, "running")

    assert not permission.task.done()
    assert (
        orchestration._session_explicit_blocked_on_cache[server.session_id] == "permission prompt"
    )
    _finish(server, eid, permission)


def test_an_out_of_order_same_status_edge_does_not_undo_a_newer_one(server: Any) -> None:
    eid = _claude_id("a")
    permission = _park(server, eid)
    _age(eid)
    sid = server.session_id
    common._session_status_cache[sid] = "running"
    common._session_last_applied_intake[sid] = 0

    def apply(intake: int, blocked_on: str | None) -> None:
        server.client.portal.call(
            functools.partial(
                orchestration._sweep_claude_prompts_after_status,
                sid,
                None,
                status="running",
                status_intake=intake,
                turn_completed=False,
                new_blocked_on=blocked_on,
                baseline=orchestration._ClaudeSweepBaseline(time.monotonic(), frozenset(), None),
                clears_dialog=True,
            )
        )

    apply(2, "permission prompt")
    apply(1, None)  # an older edge, delayed behind the newer one

    assert orchestration._session_explicit_blocked_on_cache[sid] == "permission prompt"
    assert not permission.task.done()
    apply(3, None)  # the real unblocked edge
    permission.task.result(timeout=5)


@pytest.mark.parametrize(
    "data",
    [{"status": "idle", "turn_completed": True}, {"status": "failed"}],
    ids=["stop", "failed"],
)
def test_a_replayed_old_turn_end_does_not_close_the_new_turns_prompt(
    server: Any, data: dict[str, Any]
) -> None:
    eid = _claude_id("a")
    permission = _park(server, eid)
    common._session_active_response_cache[server.session_id] = "resp_new"

    # The first replay clears the active turn id; the second must still be seen as older.
    for _ in range(2):
        _status(server, response_id="resp_old", **data)
        assert not permission.task.done()
        assert _is_pending(server, eid)
    # The edge for the turn that is running does close it.
    _status(server, response_id="resp_new", **data)
    permission.task.result(timeout=5)


def test_resolving_a_prompt_in_the_repark_gap_closes_its_card_at_once(
    server: Any, published: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.server.routes.sessions._HARNESS_ELICITATION_REPARK_GRACE_S", 0.05
    )
    eid = "elicit_claude_" + "f" * 32
    park = _park(server, eid, timeout_s=0.2)
    assert park.task.result(timeout=5) is None
    assert _is_pending(server, eid)

    response = _post_event(
        server, {"type": "external_elicitation_resolved", "data": {"elicitation_id": eid}}
    )
    assert response.status_code == 202, response.text
    assert not _is_pending(server, eid)
    assert [event.get("reason") for event in _resolutions(published, eid)] == [None]

    # The grace clear that was already scheduled must not emit a second, "expired" resolution.
    _drain_deferred_clears(server)
    assert [event.get("reason") for event in _resolutions(published, eid)] == [None]


def test_resolving_a_parked_prompt_publishes_once(
    server: Any, published: list[dict[str, Any]]
) -> None:
    eid = "elicit_claude_" + "a" * 32
    park = _park(server, eid)

    _post_event(server, {"type": "external_elicitation_resolved", "data": {"elicitation_id": eid}})

    assert park.task.result(timeout=5) is None
    assert park.request.state.elicitation_resolved_elsewhere is True
    assert [event.get("reason") for event in _resolutions(published, eid)] == [None]


def test_the_hook_route_marks_a_prompt_resolved_elsewhere(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def resolved_elsewhere(request: Any, **kwargs: Any) -> None:
        request.state.elicitation_resolved_elsewhere = True
        return

    monkeypatch.setattr(
        routes_hooks, "_publish_and_wait_for_harness_elicitation", resolved_elsewhere
    )
    payload = {
        "tool_name": "AskUserQuestion",
        "tool_input": {},
        "_omnigent_elicitation_id": "elicit_claude_" + "1" * 32,
    }

    response = server.client.post(
        f"/v1/sessions/{server.session_id}/hooks/permission-request",
        json=payload,
        headers={"X-Forwarded-Email": OWNER},
    )

    assert response.status_code == 200, response.text
    assert response.content == b""
    assert response.headers["X-Omnigent-Elicitation-Resolved-Elsewhere"] == "1"


def test_the_hook_route_leaves_a_plain_timeout_unmarked(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def timed_out(request: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(routes_hooks, "_publish_and_wait_for_harness_elicitation", timed_out)
    payload = {
        "tool_name": "AskUserQuestion",
        "tool_input": {},
        "_omnigent_elicitation_id": "elicit_claude_" + "1" * 32,
    }

    response = server.client.post(
        f"/v1/sessions/{server.session_id}/hooks/permission-request",
        json=payload,
        headers={"X-Forwarded-Email": OWNER},
    )

    assert response.status_code == 200, response.text
    assert "X-Omnigent-Elicitation-Resolved-Elsewhere" not in response.headers


# --------------------------------------------------------------------------------------------
# Sub-agent prompts mirrored into a parent, and sweeps that must not outrun their edge
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [{"status": "idle", "turn_completed": True}, {"status": "failed"}],
    ids=["stop", "failed"],
)
def test_a_parent_status_edge_leaves_a_parked_child_prompt_alone(
    server: Any, data: dict[str, Any]
) -> None:
    eid = _claude_id("c")
    park = _park(server, eid, session_id=server.child_id)
    _mirror_into(server.session_id, server.child_id, eid)

    _status(server, session_id=server.session_id, **data)

    assert not park.task.done()
    assert _is_pending(server, eid, server.session_id)
    assert registry._harness_pre_resolved_elicitations.get(eid) is None
    parked = registry._harness_parked_elicitations[eid]
    assert not parked.resolved_elsewhere.is_set()
    server.client.portal.call(parked.resolved_elsewhere.set)
    park.task.result(timeout=5)


@pytest.mark.parametrize(
    "data",
    [{"status": "idle", "turn_completed": True}, {"status": "failed"}],
    ids=["stop", "failed"],
)
def test_a_parent_status_edge_leaves_a_grace_pending_child_prompt_alone(
    server: Any, data: dict[str, Any], published: list[dict[str, Any]]
) -> None:
    eid = _claude_id("d")
    assert (
        _park(server, eid, session_id=server.child_id, timeout_s=0.2).task.result(timeout=5)
        is None
    )
    _mirror_into(server.session_id, server.child_id, eid)

    _status(server, session_id=server.session_id, **data)

    assert _is_pending(server, eid, server.child_id)
    assert _is_pending(server, eid, server.session_id)
    assert registry._harness_pre_resolved_elicitations.get(eid) is None
    assert _resolutions(published, eid) == []


def test_a_childs_own_sweep_mirrors_each_clear_to_its_parent(
    server: Any, published: list[dict[str, Any]]
) -> None:
    first, second = _claude_id("e"), _claude_id("f")
    for eid in (first, second):
        assert (
            _park(server, eid, session_id=server.child_id, timeout_s=0.2).task.result(timeout=5)
            is None
        )
        _mirror_into(server.session_id, server.child_id, eid)

    server.client.portal.call(
        functools.partial(
            orchestration._resolve_stale_claude_native_elicitations,
            server.child_id,
            server.conversations,
        )
    )

    for eid in (first, second):
        assert not _is_pending(server, eid, server.child_id)
        assert not _is_pending(server, eid, server.session_id)


def _sweep(server: Any, **kwargs: Any) -> list[str]:
    return server.client.portal.call(
        functools.partial(
            orchestration._resolve_stale_claude_native_elicitations,
            server.session_id,
            None,
            **kwargs,
        )
    )


def test_a_prompt_parked_after_the_status_edge_is_spared(server: Any) -> None:
    eid = _claude_id("a")
    cutoff = time.monotonic()
    park = _park(server, eid)

    assert _sweep(server, parked_before=cutoff) == []
    assert not park.task.done()
    assert _sweep(server, parked_before=time.monotonic()) == [eid]
    park.task.result(timeout=5)


def test_a_grace_prompt_that_was_not_pending_at_the_edge_is_spared(server: Any) -> None:
    older, newer = _claude_id("a"), _claude_id("b")
    _park(server, older, timeout_s=0.2).task.result(timeout=5)
    candidates = frozenset({older})
    _park(server, newer, timeout_s=0.2).task.result(timeout=5)

    assert _sweep(server, grace_candidate_ids=candidates) == [older]
    assert _is_pending(server, newer)
    assert not _is_pending(server, older)


def test_a_stale_or_dropped_edge_sweeps_nothing(server: Any) -> None:
    eid = _claude_id("a")
    park = _park(server, eid)

    def sweep_after(status: str, intake: int) -> None:
        server.client.portal.call(
            functools.partial(
                orchestration._sweep_claude_prompts_after_status,
                server.session_id,
                None,
                status=status,
                status_intake=intake,
                turn_completed=True,
                new_blocked_on=None,
                baseline=orchestration._ClaudeSweepBaseline(time.monotonic(), frozenset(), None),
                clears_dialog=True,
            )
        )

    # A newer edge was already applied, so this one was dropped as stale.
    common._session_last_applied_intake[server.session_id] = 10**9
    common._session_status_cache[server.session_id] = "idle"
    sweep_after("idle", 5)
    assert not park.task.done()
    # The session is still failed, so a trailing idle was dropped as sticky.
    common._session_last_applied_intake[server.session_id] = 0
    common._session_status_cache[server.session_id] = "failed"
    sweep_after("idle", 10**9 + 1)
    assert not park.task.done()
    _finish(server, eid, park)


def test_a_runner_owned_policy_card_is_not_closed_by_the_gap_branch(
    server: Any, published: list[dict[str, Any]]
) -> None:
    eid = "elicit_evaluate_" + "b" * 32
    params = _params("some_policy").model_dump()
    pending_elicitations.record_publish(
        server.session_id,
        {"type": "response.elicitation_request", "elicitation_id": eid, "params": params},
    )

    _post_event(server, {"type": "external_elicitation_resolved", "data": {"elicitation_id": eid}})

    assert _is_pending(server, eid)
    assert _resolutions(published, eid) == []


# --------------------------------------------------------------------------------------------
# Hook route answers
# --------------------------------------------------------------------------------------------

_HOOK_PAYLOAD = {"tool_name": "AskUserQuestion", "tool_input": {}}


def _hook_post(server: Any, eid: str, payload: dict[str, Any] | None = None) -> httpx.Response:
    return server.client.post(
        f"/v1/sessions/{server.session_id}/hooks/permission-request",
        json={**(payload or _HOOK_PAYLOAD), "_omnigent_elicitation_id": eid},
        headers={"X-Forwarded-Email": OWNER},
    )


def test_a_question_reposted_after_a_gap_resolve_is_marked_resolved_elsewhere(server: Any) -> None:
    eid = _claude_id("a")
    _post_event(server, {"type": "external_elicitation_resolved", "data": {"elicitation_id": eid}})

    response = _hook_post(server, eid)

    assert response.status_code == 200, response.text
    assert response.content == b""
    assert response.headers["X-Omnigent-Elicitation-Resolved-Elsewhere"] == "1"


CONFIG_EDIT = {
    "tool_name": "Write",
    "tool_input": {"file_path": "/repo/.claude/settings.json", "content": "{}"},
}


def _config_edit_near_deadline(
    monkeypatch: pytest.MonkeyPatch, *, resolved_elsewhere: bool
) -> None:
    async def wait(request: Any, **kwargs: Any) -> None:
        if resolved_elsewhere:
            request.state.elicitation_resolved_elsewhere = True
        return

    monkeypatch.setattr(routes_hooks, "_publish_and_wait_for_harness_elicitation", wait)
    monkeypatch.setattr(
        routes_hooks, "_config_edit_card_deadline", lambda *args: time.monotonic() + 0.01
    )


def test_a_config_edit_resolved_elsewhere_at_its_deadline_is_not_denied(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config_edit_near_deadline(monkeypatch, resolved_elsewhere=True)

    response = _hook_post(server, _claude_id("a"), CONFIG_EDIT)

    assert response.status_code == 200, response.text
    assert response.content == b""
    assert response.headers["X-Omnigent-Elicitation-Resolved-Elsewhere"] == "1"


def test_a_config_edit_that_times_out_is_still_denied(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _config_edit_near_deadline(monkeypatch, resolved_elsewhere=False)

    response = _hook_post(server, _claude_id("a"), CONFIG_EDIT)

    assert response.status_code == 200, response.text
    assert json.loads(response.content)["hookSpecificOutput"]["decision"]["behavior"] == "deny"
    assert "X-Omnigent-Elicitation-Resolved-Elsewhere" not in response.headers


# --------------------------------------------------------------------------------------------
# Relay: the runner's SSE stream
# --------------------------------------------------------------------------------------------


def _fake_parked(
    server: Any, eid: str, *, saw_blocked: bool, age_s: float = 10.0
) -> registry._ParkedHarnessElicitation:
    parked = registry._ParkedHarnessElicitation(
        session_id=server.session_id,
        tool_name=None,
        tool_input=None,
        resolved_elsewhere=asyncio.Event(),
        policy_name=PERMISSION_POLICY,
        saw_blocked=saw_blocked,
        parked_at=time.monotonic() - age_s,
    )
    registry._harness_parked_elicitations[eid] = parked
    registry._harness_elicitation_owners[eid] = server.session_id
    return parked


def _relay(server: Any, events: list[dict[str, Any]]) -> None:
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=body.encode(), headers={"content-type": "text/event-stream"}
        )

    async def run() -> None:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://runner.test"
        ) as client:
            await orchestration._relay_runner_stream_once(
                server.session_id, client, server.conversations
            )

    asyncio.run(asyncio.wait_for(run(), timeout=30))


def _edge(status: str, **fields: Any) -> dict[str, Any]:
    return {"type": "session.status", "status": status, **fields}


def test_relay_a_dialog_ending_closes_the_prompt_that_saw_it(server: Any) -> None:
    parked = _fake_parked(server, _claude_id("a"), saw_blocked=True)

    _relay(server, [_edge("running", blocked_on="permission prompt"), _edge("running")])

    assert parked.resolved_elsewhere.is_set()


def test_relay_a_brand_new_prompt_survives_the_unblocked_edge(server: Any) -> None:
    parked = _fake_parked(server, _claude_id("a"), saw_blocked=True, age_s=0.0)

    _relay(server, [_edge("running", blocked_on="permission prompt"), _edge("running")])

    assert not parked.resolved_elsewhere.is_set()


def test_relay_a_prompt_that_never_saw_the_session_blocked_is_kept(server: Any) -> None:
    parked = _fake_parked(server, _claude_id("a"), saw_blocked=False)

    # The relay's own blocked edge marks parked prompts, so start from an earlier block.
    orchestration._session_explicit_blocked_on_cache[server.session_id] = "permission prompt"
    _relay(server, [_edge("running")])

    assert not parked.resolved_elsewhere.is_set()


def test_relay_an_opencode_retry_reason_is_not_a_dialog(server: Any) -> None:
    parked = _fake_parked(server, _claude_id("a"), saw_blocked=True)

    _relay(server, [_edge("running", blocked_on="Retrying in 5s"), _edge("running")])

    assert not parked.resolved_elsewhere.is_set()


def test_relay_an_inferred_reason_neither_marks_nor_clears_a_dialog(server: Any) -> None:
    parked = _fake_parked(server, _claude_id("a"), saw_blocked=True)

    _relay(
        server,
        [
            _edge("running"),
            _edge("running", blocked_on="input box hidden", inferred=True),
            _edge("running"),
        ],
    )

    assert not parked.resolved_elsewhere.is_set()
    assert orchestration._session_explicit_blocked_on_cache.get(server.session_id) == ""


@pytest.mark.parametrize(
    "terminal",
    [_edge("idle", turn_completed=True), _edge("failed")],
    ids=["turn-completed", "failed"],
)
def test_relay_a_turn_ending_closes_parked_and_grace_prompts_without_a_prior_block(
    server: Any, terminal: dict[str, Any]
) -> None:
    parked = _fake_parked(server, _claude_id("a"), saw_blocked=False)
    grace = _claude_id("b")
    pending_elicitations.record_publish(
        server.session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": grace,
            "params": _params(PERMISSION_POLICY).model_dump(),
        },
    )

    _relay(server, [_edge("running"), terminal])

    assert parked.resolved_elsewhere.is_set()
    assert not _is_pending(server, grace)


def test_relay_a_plain_idle_without_a_block_keeps_prompts(server: Any) -> None:
    parked = _fake_parked(server, _claude_id("a"), saw_blocked=True)

    _relay(server, [_edge("running"), _edge("idle")])

    assert not parked.resolved_elsewhere.is_set()


def test_relay_a_disconnect_recovery_idle_closes_grace_prompts(
    server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    grace = _claude_id("b")
    pending_elicitations.record_publish(
        server.session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": grace,
            "params": _params(PERMISSION_POLICY).model_dump(),
        },
    )
    common._session_status_cache[server.session_id] = "failed"
    orchestration._session_explicit_blocked_on_cache[server.session_id] = "permission prompt"

    async def recovered(session_id: str, *args: Any, **kwargs: Any) -> None:
        common._session_status_cache[session_id] = "idle"

    monkeypatch.setattr(orchestration, "_publish_runner_recovered_status", recovered)

    _relay(server, [_edge("idle")])

    assert not _is_pending(server, grace)
