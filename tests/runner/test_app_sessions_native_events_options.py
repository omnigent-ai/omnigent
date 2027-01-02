"""Tests for native session model, effort, compact, and plan-mode events."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import (
    bridge_dir_for_bridge_id,
    bridge_dir_for_conversation_id,
)
from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.harnesses.cursor_native import bridge as cursor_native_bridge
from omnigent.harnesses.kiro_native import bridge as kiro_native_bridge
from omnigent.harnesses.qwen_native import bridge as qwen_native_bridge
from omnigent.runner import create_runner_app, native_controls
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals import TerminalRegistry
from tests.runner.conftest import (
    _build_app_for_spec,
    _drain_session_event_queue,
    _FakeProcessManager,
    _runner_client,
    _ScriptedHarnessClient,
    _sse,
)
from tests.runner.helpers import NullServerClient
from tests.runner.native_helpers import _harness_spec


@pytest.fixture(autouse=True)
def _isolate_claude_model_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep the developer's provider config and alias pins out of model-change tests.

    Claude-native resolution reads these from ``os.environ``, so a developer's
    pins or saved provider config would change the verdict.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    for var in (
        "ANTHROPIC_DEFAULT_FABLE_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "effort_value",
    # ``EFFORT_VALUES`` is a superset of ``CLAUDE_EFFORTS``: PATCH accepts the
    # full effort vocabulary, but Claude Code's ``/effort`` slash only accepts
    # low/medium/high/xhigh/max. ``none`` and ``minimal`` must skip injection
    # (typing ``/effort none`` would land as a TUI error). ``None`` (clear) must
    # skip too — Claude has no slash form for "use spawn default".
    ["none", "minimal", None],
)
async def test_events_effort_change_on_native_session_skips_inject_for_unsupported_level(
    monkeypatch: pytest.MonkeyPatch,
    effort_value: str | None,
) -> None:
    """
    Unsupported / null effort values 204 without typing into tmux.

    Omnigent server is harness-agnostic — it always forwards the new
    persisted effort to ``/events``. The runner's native handler
    owns the level-validation, skipping injection when the value
    isn't in Claude's accepted set. Persistence already happened on
    the Omnigent side; the next spawn picks up the value via ``--effort``.

    Pins that the validation lives in the runner (where the
    harness-specific knowledge belongs), not in the Omnigent server.
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
    ) -> None:
        """Fail the test if the runner reaches inject for an unsupported level."""
        del bridge_dir, command, timeout_s
        raise AssertionError(
            f"inject_slash_command must not be called for effort={effort_value!r}; "
            f"the native handler should skip unsupported / null levels."
        )

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "1c88519bd9daa4e9bc2df649fe4685fc",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/1c88519bd9daa4e9bc2df649fe4685fc/events",
            json={"type": "effort_change", "effort": effort_value},
        )

    # 204 = the handler ran and decided to skip. 502 would mean it
    # fell through to the harness-forward path. The fake inject above
    # asserts loudly if injection was attempted — silence here proves
    # the skip took effect.
    assert resp.status_code == 204, (
        f"Native effort_change with unsupported / null level must "
        f"return 204 (no-op); got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, OSError])
async def test_events_effort_change_on_native_session_returns_503_when_bridge_not_ready(
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[Exception],
) -> None:
    """
    A bridge-not-ready RuntimeError or a tmux OSError surfaces as 503 from /events.

    Sister to the happy-path test. Pins that the failure mode of the
    native effort dispatch (tmux pane gone / bridge dir not yet
    advertised) returns 503 with the same error code shape the
    legacy route returns. Omnigent server's PATCH swallows this 503 and
    still returns 200 with the persisted value — the next spawn
    will apply the new effort via ``--effort``.
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        ready_timeout_s: float | None = None,
    ) -> None:
        """Simulate the bridge-not-ready path."""
        del bridge_dir, command, timeout_s
        raise error_type("tmux target is not advertised")

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "876bea5691e426b42ecc3cc2c02cbf92",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/876bea5691e426b42ecc3cc2c02cbf92/events",
            json={"type": "effort_change", "effort": "high"},
        )

    assert resp.status_code == 503, (
        f"Native effort_change with inject failure must return 503; "
        f"got {resp.status_code}: {resp.text}"
    )
    body = resp.json()
    # ``claude_native_effort_failed`` is the same error code the
    # legacy route uses — keeps the failure shape stable for callers.
    assert body.get("error") == "claude_native_effort_failed", (
        f"503 body must carry the bridge-failure error code; got {body!r}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "guard_case",
    [
        "one-watch",
        "lock-timeout",
        "watch-retries-lock",
        "watch-retries-many-locks",
        "malformed",
        "submitted-cancel",
        "model-submitted-failure",
        "model-submitted-alias",
        "model-unpinned-alias",
        "cancel-before-inject",
        "model-cancel-before-inject",
        "cancel-preserves-earlier",
        "terminal-settings",
    ],
)
async def test_effort_switches_share_a_watch_and_skip_a_blocked_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    guard_case: str,
) -> None:
    from filelock import FileLock

    from omnigent.harnesses.claude_native import effort_default
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.runner.native.orchestration import (
        _claude_terminal_launch_cwd,
        _claude_terminal_launch_env,
    )
    from tests._helpers.polling import poll_until_async
    from tests.runner.helpers import make_test_terminal_instance

    held_lock = guard_case == "lock-timeout"
    contended_tick = guard_case in ("watch-retries-lock", "watch-retries-many-locks")
    submitted_failure = guard_case in (
        "submitted-cancel",
        "model-submitted-failure",
        "model-submitted-alias",
        "model-unpinned-alias",
    )
    model_switch = guard_case in (
        "malformed",
        "model-submitted-failure",
        "model-submitted-alias",
        "model-unpinned-alias",
        "model-cancel-before-inject",
    )
    cancelled_before_inject = guard_case in (
        "cancel-before-inject",
        "model-cancel-before-inject",
        "cancel-preserves-earlier",
    )
    preserve_earlier = guard_case == "cancel-preserves-earlier"
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(effort_default, "data_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(effort_default, "_LOCK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(effort_default, "_POLL_SECONDS", 0.01)
    monkeypatch.setattr(effort_default, "_QUIET_SECONDS", 0)
    settings_path = effort_default.claude_user_settings_path()
    settings_path.parent.mkdir()
    settings_path.write_text('{"effortLevel": "medium"}')
    runner_settings_path = settings_path
    runner_settings_before = settings_path.read_bytes()
    if guard_case == "terminal-settings":
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        launch_spec = TerminalEnvSpec(
            command="env",
            args=["-C", str(workspace), "CLAUDE_CONFIG_DIR=../terminal-config", "claude"],
            os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path)),
        )
        settings_path = effort_default.claude_user_settings_path(
            _claude_terminal_launch_cwd(launch_spec, None),
            _claude_terminal_launch_env(launch_spec),
        )
        assert settings_path.resolve() == tmp_path / "terminal-config" / "settings.json"
        settings_path.parent.mkdir()
        settings_path.write_text('{"effortLevel": "medium"}')
    record_path, lock_path = effort_default._record_paths(settings_path)
    submit_lock = FileLock(lock_path, thread_local=False)
    if guard_case == "malformed":
        effort_default._atomic_write_user_json(
            record_path,
            {
                "baseline": 42,
                "switches": {
                    "old": {"kind": "effort", "level": "high", "until": time.time() + 60}
                },
            },
        )
    if model_switch:
        monkeypatch.setattr(
            claude_native_bridge,
            "read_model_env",
            lambda _: {
                "ANTHROPIC_CUSTOM_MODEL_OPTION": "claude-opus-4-7",
                **(
                    {"ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-4-7"}
                    if guard_case == "model-submitted-alias"
                    else {}
                ),
            },
        )
    commands: list[str] = []

    def inject(_bridge_dir: Any, **kwargs: Any) -> None:
        commands.append(kwargs["command"])
        if preserve_earlier:
            marker = claude_native_bridge._INJECTION_SUBMIT_EVENT.get()
            assert marker is not None
            marker.set()
        if submitted_failure or guard_case == "terminal-settings":
            submit_lock.acquire(timeout=5)
            marker = claude_native_bridge._INJECTION_SUBMIT_EVENT.get()
            assert marker is not None
            marker.set()
            if guard_case == "terminal-settings":
                settings_path.write_text('{"effortLevel": "high"}')
                return
            if model_switch:
                settings_path.write_text(
                    json.dumps(
                        {
                            "effortLevel": "medium",
                            "model": "opus"
                            if guard_case in ("model-submitted-alias", "model-unpinned-alias")
                            else "claude-opus-4-7",
                        }
                    )
                )
                raise RuntimeError("model confirmation failed after submit")
            settings_path.write_text('{"effortLevel": "high"}')
            raise claude_native_bridge.ClaudeInjectionCancelled("cancelled after submit")

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", inject)
    begin_started, finish_begin = threading.Event(), threading.Event()
    if cancelled_before_inject:
        begin = effort_default.SavedDefaultGuard.begin

        def delayed_begin(guard: effort_default.SavedDefaultGuard) -> None:
            begin(guard)
            if not preserve_earlier or guard.value == "low":
                begin_started.set()
                assert finish_begin.wait(5)

        monkeypatch.setattr(effort_default.SavedDefaultGuard, "begin", delayed_begin)
    terminals = TerminalRegistry()
    session_ids = [f"guard-{index}" for index in range(2)]
    for session_id in session_ids:
        instance = make_test_terminal_instance("claude", "main", tmp_path)
        if guard_case == "terminal-settings":
            from omnigent.harnesses.claude_native.caller_settings import (
                capture_claude_user_settings_path,
            )

            instance.command, instance.args = launch_spec.command, list(launch_spec.args)
            instance.os_env = Mock(cwd=tmp_path)
            capture_claude_user_settings_path(instance)
            assert instance.claude_user_settings_path.resolve() == settings_path.resolve()
        else:
            instance.claude_user_settings_path = settings_path
        terminals._by_conversation[session_id] = {("claude", "main"): instance}
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"), terminal_registry=terminals)
    async with _runner_client(app) as client:
        for session_id in session_ids:
            response = await client.post(
                "/v1/sessions", json={"session_id": session_id, "agent_id": "agent"}
            )
            assert response.status_code == 201
        if cancelled_before_inject:
            if preserve_earlier:
                response = await client.post(
                    f"/v1/sessions/{session_ids[0]}/events",
                    json={"type": "effort_change", "effort": "high"},
                )
                assert response.status_code == 204
            cancelled_session = session_ids[1] if preserve_earlier else session_ids[0]
            request = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{cancelled_session}/events",
                    json=(
                        {"type": "model_change", "model": "claude-opus-4-7"}
                        if model_switch
                        else {
                            "type": "effort_change",
                            "effort": "low" if preserve_earlier else "high",
                        }
                    ),
                )
            )
            try:
                await poll_until_async(begin_started.is_set, timeout_s=5)
                request.cancel()
                finish_begin.set()
                with pytest.raises(asyncio.CancelledError):
                    await request
            finally:
                finish_begin.set()
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
            assert commands == (["/effort high"] if preserve_earlier else [])
            watches = [
                task
                for task in asyncio.all_tasks()
                if task.get_name().startswith(
                    ("keep-effort-default-guard-", "keep-model-default-guard-")
                )
            ]
            if preserve_earlier:
                assert len(watches) == 1
                settings_path.write_text('{"effortLevel": "high"}')
                await asyncio.wait_for(asyncio.shield(watches[0]), timeout=5)
                assert json.loads(settings_path.read_text()) == {"effortLevel": "medium"}
            assert not record_path.exists()
            assert not watches or all(task.done() for task in watches)
            return
        switches = (
            [(session_ids[0], "high")]
            if submitted_failure or guard_case == "terminal-settings"
            else list(zip(session_ids, ("high", "low"), strict=True))
        )
        with FileLock(lock_path) if held_lock else nullcontext():
            responses = await asyncio.gather(
                *(
                    client.post(
                        f"/v1/sessions/{session_id}/events",
                        json=(
                            {"type": "model_change", "model": "claude-opus-4-7"}
                            if model_switch
                            else {"type": "effort_change", "effort": effort}
                        ),
                    )
                    for session_id, effort in switches
                )
            )
        assert [response.status_code for response in responses] == (
            [503] if submitted_failure else [204] * len(switches)
        )
        assert sorted(commands) == (
            ["/model claude-opus-4-7"] * len(switches)
            if model_switch
            else [f"/effort {effort}" for _, effort in switches]
        )
        watches = [
            task
            for task in asyncio.all_tasks()
            if task.get_name().startswith(
                ("keep-effort-default-guard-", "keep-model-default-guard-")
            )
        ]
        try:
            assert len(watches) == (0 if held_lock else 1)
            if held_lock:
                assert "couldn't keep the saved default" in caplog.text
                assert not record_path.exists()
            if guard_case == "malformed":
                assert caplog.text.count("Ignoring malformed Claude default guard record") == 1
                assert settings_path.read_text() == '{"effortLevel": "medium"}'
            if contended_tick:
                timeout_count = 31 if guard_case == "watch-retries-many-locks" else 2
                with (
                    caplog.at_level(logging.DEBUG, logger=effort_default.__name__),
                    FileLock(lock_path),
                ):
                    settings_path.write_text('{"effortLevel": "high"}')
                    await poll_until_async(
                        lambda: caplog.text.count("retrying next tick") >= timeout_count,
                        timeout_s=5,
                    )
                    retries = [
                        record.levelno
                        for record in caplog.records
                        if "retrying next tick" in record.message
                    ]
                    assert retries == [logging.WARNING] + [logging.DEBUG] * (len(retries) - 1)
                    assert not watches[0].done()
            if submitted_failure or guard_case == "terminal-settings":
                submit_lock.release()
            if contended_tick:
                await poll_until_async(
                    lambda: json.loads(settings_path.read_text()) == {"effortLevel": "medium"}
                )
                settings_path.write_text('{"effortLevel": "low"}')
            if contended_tick or submitted_failure or guard_case == "terminal-settings":
                await asyncio.wait_for(asyncio.shield(watches[0]), timeout=5)
                assert json.loads(settings_path.read_text()) == {"effortLevel": "medium"}
                if guard_case == "terminal-settings":
                    assert runner_settings_path.read_bytes() == runner_settings_before
        finally:
            submit_lock.release()
            for task in watches:
                task.cancel()
            await asyncio.gather(*watches, return_exceptions=True)
        assert not record_path.exists()


@pytest.mark.asyncio
async def test_events_effort_change_on_non_native_session_is_204_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Non-native sessions accept effort_change and 204 without side effects.

    In-process harnesses (default / claude-sdk / openai-agents / codex / pi)
    get the new effort on their next turn, from the ``reasoning`` block the
    runner threads onto the forwarded body — so the event needs no injection
    and no immediate forward. The Omnigent server POSTs ``effort_change`` to
    ``/events`` for every PATCH (it's harness-agnostic), so the runner must
    accept the event and 204 — never reach the slash-command injector, never
    forward to the harness scaffold.
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
    ) -> None:
        """Fail the test if a non-native session reaches the injector."""
        del bridge_dir, command, timeout_s
        raise AssertionError(
            "inject_slash_command must never be called for non-native "
            "sessions — effort_change is a no-op for in-process harnesses."
        )

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    # Default harness (in-process LLM loop), NOT claude-native.
    default_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={}),
    )

    app, _ = await _build_app_for_spec(default_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "df1b63ea1861c5d7765dd4541f60d99a",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/df1b63ea1861c5d7765dd4541f60d99a/events",
            json={"type": "effort_change", "effort": "high"},
        )

    # 204 = the dispatch saw a non-native harness and returned the
    # no-op short-circuit before any forward / inject. Anything else
    # (200/202/4xx/5xx) would mean the event leaked into a code path
    # it shouldn't reach.
    assert resp.status_code == 204, (
        f"Non-native effort_change must return 204 no-op; got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_events_permission_mode_change_on_native_session_switches_and_echoes_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``permission_mode_change`` cycles the pane and returns the settled mode.

    Claude Code's ``--permission-mode`` is launch-only, so the runner drives
    the TUI's shift+tab cycle via the bridge. The 200 body echoes the mode the
    pane actually landed on — the Omnigent server persists that value, so a
    regression returning 204 (or dropping the body) would leave the web UI
    showing a mode the session isn't in.
    """

    calls: list[str] = []

    def _fake_set_mode(bridge_dir: Any, *, mode: str, timeout_s: float) -> str:
        """Record the requested mode; report it as reached."""
        del bridge_dir, timeout_s
        calls.append(mode)
        return mode

    monkeypatch.setattr(claude_native_bridge, "set_permission_mode", _fake_set_mode)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "2f77519bd9daa4e9bc2df649fe468500",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/2f77519bd9daa4e9bc2df649fe468500/events",
            json={"type": "permission_mode_change", "permission_mode": "auto"},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"permission_mode": "auto"}
    assert calls == ["auto"], f"Expected one switch to auto, got {calls!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extended_timeout", "hint_seconds", "initial_mode", "expected_status"),
    [
        (True, 8, "plan", 200),
        (True, 8, "auto", 200),
        (False, 8, "plan", 503),
        (True, 30, "plan", 503),
    ],
    ids=["hint-clears", "already-auto", "older-server", "stuck-hint"],
)
async def test_permission_mode_change_while_paste_hint_hides_footer(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    extended_timeout: bool,
    hint_seconds: int,
    initial_mode: str,
    expected_status: int,
) -> None:
    """Wait for the live mode before sending any key, within the server's request window."""
    clock = _VirtualClock()
    start = clock.now
    keys: list[str] = []

    def capture(_socket: str, _target: str) -> str:
        claude_native_bridge._check_injection_cancelled()
        if clock.now - start < hint_seconds:
            footer = "paste again to expand"
        else:
            footer = "⏵⏵ auto mode on" if keys or initial_mode == "auto" else "⏸ plan mode on"
        return _tui_composer("Press up to edit queued messages").replace("? for shortcuts", footer)

    def send(_socket: str, *args: str) -> None:
        assert clock.now - start >= hint_seconds
        keys.append(args[-1])

    # Supply the terminal captures directly so session creation needs no local CLI.
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path)
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": _BOOT_SESSION_ID, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert created.status_code == 201, created.text
        claude_native_bridge.write_tmux_target(
            bridge_dir_for_bridge_id(_BOOT_SESSION_ID),
            socket_path=tmp_path / "tmux.sock",
            tmux_target="main",
        )
        monkeypatch.setattr(claude_native_bridge, "time", clock)
        monkeypatch.setattr(native_controls, "time", clock)
        monkeypatch.setattr(claude_native_bridge, "_capture_pane", capture)
        monkeypatch.setattr(claude_native_bridge, "_run_tmux", send)
        event: dict[str, Any] = {"type": "permission_mode_change", "permission_mode": "auto"}
        if extended_timeout:
            event["extended_tui_timeout"] = True
        resp = await client.post(f"/v1/sessions/{_BOOT_SESSION_ID}/events", json=event)

    assert resp.status_code == expected_status, resp.text
    assert clock.now - start < (20 if extended_timeout else 5)
    if expected_status == 200:
        assert resp.json() == {"permission_mode": "auto"}
        assert keys == ([] if initial_mode == "auto" else ["BTab"])
    else:
        assert keys == []


@pytest.mark.asyncio
async def test_events_permission_mode_change_returns_503_when_mode_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A failed switch surfaces 503 so the label is never persisted.

    ``auto`` is only in the shift+tab cycle for accounts that have the mode.
    The Omnigent server treats a non-2xx as "the pane did not move" and skips
    persisting the label, so this must not report success.
    """

    def _fake_set_mode(bridge_dir: Any, *, mode: str, timeout_s: float) -> str:
        """Fail the way an unreachable mode does."""
        del bridge_dir, mode, timeout_s
        raise RuntimeError("The mode is not available in this session's cycle.")

    monkeypatch.setattr(claude_native_bridge, "set_permission_mode", _fake_set_mode)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "3f88519bd9daa4e9bc2df649fe468511",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/3f88519bd9daa4e9bc2df649fe468511/events",
            json={"type": "permission_mode_change", "permission_mode": "auto"},
        )

    assert resp.status_code == 503, resp.text
    body = resp.json()
    # The error CODE names the failure category; the runner deliberately
    # redacts exception text from client-facing details (the cause is logged
    # server-side instead), so the detail is the fixed safe string.
    assert body.get("error") == "claude_native_permission_mode_failed", body


@pytest.mark.asyncio
async def test_events_permission_mode_change_on_non_native_session_is_204_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Only claude-native sessions act on ``permission_mode_change``.

    No other harness has Claude's shift+tab cycle, so the dispatch must
    short-circuit before reaching the bridge.
    """

    def _fake_set_mode(bridge_dir: Any, *, mode: str, timeout_s: float) -> str:
        """Fail the test if a non-native session reaches the bridge."""
        del bridge_dir, mode, timeout_s
        raise AssertionError(
            "set_permission_mode must never be called for non-claude-native sessions."
        )

    monkeypatch.setattr(claude_native_bridge, "set_permission_mode", _fake_set_mode)

    default_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={}),
    )

    app, _ = await _build_app_for_spec(default_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "4f99519bd9daa4e9bc2df649fe468522",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/4f99519bd9daa4e9bc2df649fe468522/events",
            json={"type": "permission_mode_change", "permission_mode": "auto"},
        )

    assert resp.status_code == 204, (
        f"Non-native permission_mode_change must 204 no-op; got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_events_compact_on_native_session_types_slash_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` with ``{"type":"compact"}`` on a claude-native
    session injects ``/compact`` into tmux and returns 200.

    Explicit compaction on a claude-native session must run inside
    Claude Code (it owns its own context window in the terminal); the
    Omnigent server's own compaction would only summarise the transcript
    mirror. The runner's ``/events`` dispatch recognises the native
    harness and routes to ``_handle_claude_native_compact``, which
    types the slash command into the pane.

    The 200 (not 204) is load-bearing: the Omnigent server reads it to know
    the control was handled in the terminal. A regression returning 204 here
    would make the server return a 400 "not available for this session type"
    error instead of the native compact succeeding.
    """
    from omnigent.runner.app import _session_event_queues_ref

    captured: list[Any] = []

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        ready_timeout_s: float | None = None,
    ) -> None:
        """Record the call (including auto_confirm) without touching tmux."""
        captured.append((bridge_dir, command, timeout_s, auto_confirm))

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "f70a14aaa23f51a5c4d915b9a29b0cd3",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        # Drain creation-time events (claude-native auto-create enqueues
        # session.terminal_pending) so the drain below isolates only
        # what /compact emits.
        _drain_session_event_queue(
            _session_event_queues_ref.get("f70a14aaa23f51a5c4d915b9a29b0cd3")
        )

        resp = await client.post(
            "/v1/sessions/f70a14aaa23f51a5c4d915b9a29b0cd3/events",
            json={"type": "compact"},
        )

        # Drain the event queue: /compact is a control signal and must
        # not enqueue session.status events.
        queue = _session_event_queues_ref.get("f70a14aaa23f51a5c4d915b9a29b0cd3")
        queued_events: list[dict[str, Any]] = []
        if queue is not None:
            while not queue.empty():
                item = queue.get_nowait()
                if isinstance(item, dict):
                    queued_events.append(item)

    # 200 = native dispatch routed to the compact handler and injected
    # successfully. 204 would mean the wrong harness branch fired (→ server
    # returns 400). 404 = dispatch fell through to the generic forward.
    assert resp.status_code == 200, (
        f"Native compact must return 200 from /events; got {resp.status_code}: {resp.text}"
    )
    # Exactly one inject call. 0 = native dispatch missed; 2+ = handler ran twice.
    assert len(captured) == 1, (
        f"Expected one inject_slash_command call from native compact, got {len(captured)}."
    )
    bridge_dir, command, timeout_s, auto_confirm = captured[0]
    assert bridge_dir == bridge_dir_for_conversation_id("f70a14aaa23f51a5c4d915b9a29b0cd3")
    # Body contract: the literal ``/compact`` is what Claude Code's TUI
    # accepts. A shape regression (``compact``, missing slash) would
    # land as plain prompt text instead of running compaction.
    assert command == "/compact", f"Expected '/compact' literal, got {command!r}."
    # 1.0s short timeout: missing tmux.json means the pane isn't
    # attached, so there's no live Claude to compact.
    assert timeout_s == 1.0
    # auto_confirm must be False — unlike /effort and /model, /compact
    # does not pop a confirmation dialog, so an extra Enter would land
    # on the prompt and submit a stray empty turn.
    assert auto_confirm is False, (
        f"compact must not auto-confirm; got auto_confirm={auto_confirm!r}."
    )
    # /compact is a control signal, not a state change.
    assert queued_events == [], f"compact must not publish session events; got {queued_events!r}."


@pytest.mark.asyncio
async def test_events_clear_on_claude_native_types_clear_into_the_tui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` with ``{"type":"clear"}`` on a claude-native session types
    Claude Code's own ``/clear`` into the pane and returns 200.

    Claude Code's /clear hook rotates the terminal onto a fresh Omnigent
    session, so the web /clear must run inside Claude Code.
    """
    captured: list[str] = []

    def _fake_inject(bridge_dir: Any, *, command: str, **_kwargs: Any) -> None:
        """Record the typed command without touching tmux."""
        captured.append(command)

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "0d1c2b3a4f5e6d7c8b9a0f1e2d3c4b5a",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            "/v1/sessions/0d1c2b3a4f5e6d7c8b9a0f1e2d3c4b5a/events",
            json={"type": "clear"},
        )

    assert resp.status_code == 200, resp.text
    assert captured == ["/clear"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [(None, 200), (RuntimeError("tmux target is not advertised"), 503), (OSError("gone"), 503)],
)
async def test_events_run_in_background_on_claude_native_presses_ctrl_b(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception | None,
    expected_status: int,
) -> None:
    """
    ``run_in_background`` sends Ctrl+B to the session's own pane and reports the outcome.

    200 tells the server the key reached Claude Code; a pane that isn't attached
    returns 503 with a stable code so the web shows an error instead of a silent no-op.
    """
    session_id = "6b0f2e9d8c7a41b3a5d4e3f2c1b0a9f8"
    captured: list[tuple[Path, float]] = []

    def _fake_inject(bridge_dir: Path, *, timeout_s: float) -> None:
        """Record the target pane, or fail as the bridge would."""
        captured.append((bridge_dir, timeout_s))
        if failure is not None:
            raise failure

    monkeypatch.setattr(claude_native_bridge, "inject_run_in_background", _fake_inject)
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": session_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            f"/v1/sessions/{session_id}/events", json={"type": "run_in_background"}
        )

    assert resp.status_code == expected_status, resp.text
    assert captured == [(bridge_dir_for_conversation_id(session_id), 1.0)]
    if failure is not None:
        assert resp.json()["error"] == "claude_native_run_in_background_failed"


async def test_events_run_in_background_on_non_native_session_is_204_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Other harnesses have no Ctrl+B to send, so the runner answers 204 untouched."""

    def _fail_inject(bridge_dir: Path, *, timeout_s: float) -> None:
        """Fail the test if a non-native session reaches the pane."""
        raise AssertionError("run_in_background must not touch tmux for this harness")

    monkeypatch.setattr(claude_native_bridge, "inject_run_in_background", _fail_inject)
    app, _ = await _build_app_for_spec(
        AgentSpec(spec_version=1, name="t", executor=ExecutorSpec(type="omnigent", config={}))
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "7c1a3f0e9d8b42c4b6e5f4a3d2c1b0e9",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            "/v1/sessions/7c1a3f0e9d8b42c4b6e5f4a3d2c1b0e9/events",
            json={"type": "run_in_background"},
        )

    assert resp.status_code == 204, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [RuntimeError, OSError])
async def test_events_compact_on_native_session_returns_503_when_bridge_not_ready(
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[Exception],
) -> None:
    """
    A bridge-not-ready RuntimeError or a tmux OSError surfaces as 503 from /events.

    Sister to the happy-path test. When the tmux pane isn't attached
    there is no live Claude to compact, so the native compact handler
    returns 503 with the ``claude_native_compact_failed`` code. The AP
    server treats a non-200/204 runner response as an error rather
    than silently running its own (wrong) compaction.
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        ready_timeout_s: float | None = None,
    ) -> None:
        """Simulate the bridge-not-ready path."""
        del bridge_dir, command, timeout_s, auto_confirm
        raise error_type("tmux target is not advertised")

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "22126529b89836ff13480ca578a6dcf5",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/22126529b89836ff13480ca578a6dcf5/events",
            json={"type": "compact"},
        )

    assert resp.status_code == 503, (
        f"Native compact with inject failure must return 503; got {resp.status_code}: {resp.text}"
    )
    body = resp.json()
    assert body.get("error") == "claude_native_compact_failed", (
        f"503 body must carry the bridge-failure error code; got {body!r}"
    )


@pytest.mark.asyncio
async def test_events_compact_on_codex_native_types_settles_then_submits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    POST ``/events`` with ``{"type":"compact"}`` on a codex-native
    session injects ``/compact`` into the codex tmux pane and returns 200.

    Codex owns its own context window in the terminal, so explicit
    compaction must run inside Codex — the same rationale as the
    claude-native path.  The pane coordinates come from the resource
    registry (not a ``tmux.json`` sidecar).  The 200 return is
    load-bearing: the Omnigent server reads it to skip its own
    AP-side compaction.

    The settle between typing and Enter is load-bearing too: typing
    ``/compact`` opens Codex's slash-command popup, which draws
    asynchronously, and an Enter sent back-to-back is swallowed by the
    still-opening popup — the command is left un-submitted in the TUI
    composer and the user sees no compaction feedback at all.
    """
    import time as real_time
    from typing import Any as _Any

    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.helpers import make_test_terminal_instance

    events: list[tuple[str, object]] = []

    def _fake_run_tmux(socket_path: str, *args: str) -> None:
        """Record tmux send-keys calls without touching tmux."""
        events.append(("tmux", (socket_path, list(args))))

    class _RecordingTime:
        """Delegate to the real ``time`` module but record ``sleep`` calls."""

        def __getattr__(self, name: str) -> _Any:
            return getattr(real_time, name)

        @staticmethod
        def sleep(seconds: float) -> None:
            events.append(("sleep", seconds))

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", _fake_run_tmux)
    monkeypatch.setattr(native_controls, "time", _RecordingTime())

    codex_native_spec = _harness_spec("codex-native")

    conv_id = "9864122f95f2f013c9599f4014725784"
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("codex", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("codex", "main")] = instance

    app, _ = await _build_app_for_spec(codex_native_spec, terminal_registry=terminal_registry)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "compact"},
        )

        # Drain the event queue: /compact is a control signal and must
        # not enqueue session.status events.
        queue = _session_event_queues_ref.get(conv_id)
        queued_events: list[dict[str, Any]] = []
        if queue is not None:
            while not queue.empty():
                item = queue.get_nowait()
                if isinstance(item, dict):
                    queued_events.append(item)

    # 200 = codex-native dispatch routed to the compact handler and it
    # injected successfully.
    assert resp.status_code == 200, (
        f"Codex-native compact must return 200 from /events; got {resp.status_code}: {resp.text}"
    )

    # Exactly 3 tmux send-keys calls: C-u, -l /compact, Enter.
    socket = str(instance.socket_path)
    tmux_calls = [payload for kind, payload in events if kind == "tmux"]
    assert tmux_calls == [
        (socket, ["send-keys", "-t", "main", "C-u"]),
        (socket, ["send-keys", "-l", "-t", "main", "/compact"]),
        (socket, ["send-keys", "-t", "main", "Enter"]),
    ], f"Expected C-u, literal /compact, Enter; got {tmux_calls!r}."

    # A settle pause must separate typing the command from the submit Enter,
    # or the asynchronously-rendered slash-command popup swallows the Enter
    # and the command never submits.
    typed = ("tmux", (socket, ["send-keys", "-l", "-t", "main", "/compact"]))
    entered = ("tmux", (socket, ["send-keys", "-t", "main", "Enter"]))
    settles = [
        payload
        for kind, payload in events[events.index(typed) + 1 : events.index(entered)]
        if kind == "sleep"
    ]
    assert settles and all(isinstance(s, float | int) and s > 0 for s in settles), (
        "Typing /compact and pressing Enter must be separated by a settle "
        f"pause for the slash-command popup to render; got events={events!r}."
    )
    # /compact is a control signal, not a state change.
    assert queued_events == [], f"compact must not publish session events; got {queued_events!r}."


@pytest.mark.asyncio
async def test_events_clear_on_codex_native_types_clear_into_the_tui(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    POST ``/events`` with ``{"type":"clear"}`` on a codex-native session types
    Codex's own ``/clear`` into its tmux pane and returns 200.

    Codex's /clear starts a fresh thread in the same terminal; the forwarder
    then rotates the Omnigent session, so the web /clear must run inside Codex.
    """
    from tests.runner.helpers import make_test_terminal_instance

    tmux_calls: list[tuple[str, list[str]]] = []

    def _fake_run_tmux(socket_path: str, *args: str) -> None:
        """Record tmux send-keys calls without touching tmux."""
        tmux_calls.append((socket_path, list(args)))

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", _fake_run_tmux)
    monkeypatch.setattr(native_controls, "_CODEX_POPUP_RENDER_S", 0)

    conv_id = "5b6a0c3d0f1e4a7b8c9d0e1f2a3b4c5d"
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("codex", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("codex", "main")] = instance
    app, _ = await _build_app_for_spec(
        _harness_spec("codex-native"), terminal_registry=terminal_registry
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(f"/v1/sessions/{conv_id}/events", json={"type": "clear"})

    assert resp.status_code == 200, resp.text
    socket = str(instance.socket_path)
    assert tmux_calls == [
        (socket, ["send-keys", "-t", "main", "C-u"]),
        (socket, ["send-keys", "-l", "-t", "main", "/clear"]),
        (socket, ["send-keys", "-t", "main", "Enter"]),
    ]


@pytest.mark.asyncio
async def test_events_compact_on_codex_native_returns_503_when_no_terminal() -> None:
    """
    Codex-native compact returns 503 when no live terminal is registered.

    Without a running codex terminal the ``/compact`` slash command has
    nowhere to go. 503 tells the caller to reconnect first.
    """
    codex_native_spec = _harness_spec("codex-native")

    conv_id = "4be2f8fe2204fade6a89dafade0a0fd2"
    # Empty registry — no codex terminal registered.
    terminal_registry = TerminalRegistry()

    app, _ = await _build_app_for_spec(codex_native_spec, terminal_registry=terminal_registry)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "compact"},
        )

    assert resp.status_code == 503, (
        f"Codex-native compact with no terminal must return 503; "
        f"got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_events_compact_on_codex_native_returns_503_on_tmux_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Codex-native compact returns 503 when the tmux send-keys call fails.

    The 503 tells the Omnigent server the control was NOT handled, so it
    can surface an error rather than silently running its own (wrong)
    compaction.
    """
    from tests.runner.helpers import make_test_terminal_instance

    def _failing_run_tmux(socket_path: str, *args: str) -> None:
        """Simulate a tmux pane that is no longer alive."""
        del socket_path, args
        raise RuntimeError("no server running on /tmp/dead.sock")

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", _failing_run_tmux)

    codex_native_spec = _harness_spec("codex-native")

    conv_id = "e5d09a0ff8458b2d6abb7f0c7deda0d3"
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("codex", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("codex", "main")] = instance

    app, _ = await _build_app_for_spec(codex_native_spec, terminal_registry=terminal_registry)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "compact"},
        )

    assert resp.status_code == 503, (
        f"Codex-native compact with tmux failure must return 503; "
        f"got {resp.status_code}: {resp.text}"
    )
    body = resp.json()
    assert body.get("error") == "codex_native_compact_failed", (
        f"503 body must carry the codex bridge-failure error code; got {body!r}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("active_turn_id", ["turn_running", None], ids=["busy", "idle"])
async def test_events_codex_native_approval_mode_change_types_only_when_idle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    active_turn_id: str | None,
) -> None:
    """
    An approval-mode switch while Codex runs a turn is refused, not keyed in.

    Codex disables /permissions during a turn, and the Escape that opens it
    interrupts the turn and drops the message it carries. The 409 detail tells
    the person why the mode did not change. Once the session is idle the same
    request drives the /permissions popup and reports the confirmed mode.
    """
    from tests.runner.helpers import make_test_terminal_instance

    popup = (
        "  Update Model Permissions\n\n"
        "› 1. Ask for approval  Read and edit workspace files and run commands\n"
        "  2. Full Access       Use with caution: Codex can edit files outside\n\n"
        "  enter select · esc back\n"
    )
    tmux_calls: list[tuple[str, ...]] = []

    def _recording_run_tmux(socket_path: str, *args: str) -> None:
        del socket_path
        tmux_calls.append(args)

    def _fake_capture_pane(socket_path: str, target: str, **kwargs: Any) -> str:
        del socket_path, target, kwargs
        # The popup stays up until its Full Access row is picked; Codex then
        # prints the confirmation line.
        if any(call[-1] == "2" for call in tmux_calls):
            return "• Permissions updated to Full Access\n"
        return popup

    async def _no_op_auto_create(*args: Any, **kwargs: Any) -> None:
        # Session creation would otherwise rewrite the bridge state below.
        del args, kwargs

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", _recording_run_tmux)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", _fake_capture_pane)
    monkeypatch.setattr(native_controls, "_CODEX_POPUP_RENDER_S", 0)
    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_codex_terminal", _no_op_auto_create
    )
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    conv_id = "3c1f6be0b1f04e45a8d9e2f7c6b5a4d3"
    codex_native_bridge.write_bridge_state(
        codex_native_bridge.bridge_dir_for_bridge_id(conv_id),
        codex_native_bridge.CodexNativeBridgeState(
            session_id=conv_id,
            socket_path="ws://127.0.0.1:43210",
            thread_id="thread_codex",
            codex_home=str(tmp_path / "codex-home"),
            active_turn_id=active_turn_id,
        ),
    )
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("codex", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("codex", "main")] = instance

    app, _ = await _build_app_for_spec(
        _harness_spec("codex-native"), terminal_registry=terminal_registry
    )

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "codex_approval_mode_change", "approval_mode": "full-access"},
        )

    if active_turn_id is None:
        assert resp.status_code == 200, resp.text
        assert resp.json() == {"approval_mode": "full-access"}
        target = instance.tmux_target
        assert tmux_calls == [
            ("send-keys", "-t", target, "Escape"),
            ("send-keys", "-t", target, "C-u"),
            ("send-keys", "-l", "-t", target, "/permissions"),
            ("send-keys", "-t", target, "Enter"),
            ("send-keys", "-l", "-t", target, "2"),
            ("send-keys", "-l", "-t", target, "1"),
        ]
        return
    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["error"] == "codex_native_approval_mode_busy"
    assert body["detail"] == (
        "Codex is working on a turn. Change the approval mode after it finishes, "
        "or stop the turn first."
    )
    assert tmux_calls == []


@pytest.mark.asyncio
async def test_events_compact_on_cursor_native_pastes_summarize_and_raises_spinner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    POST ``/events`` with ``{"type":"compact"}`` on a cursor-native
    session submits ``/summarize`` via bracketed paste, returns 200, and
    raises the "Compacting…" spinner — but does NOT complete it.

    cursor-agent manages its own context window in the TUI, so explicit
    compaction must run there (its built-in ``/summarize`` command) rather
    than as AP-side compaction — the same rationale as the claude-native
    path. The 200 (not 204) is load-bearing: the Omnigent server reads it to
    know the control was handled in the terminal.

    Two properties are pinned here:

    1. **The command must go through the bracketed-paste path**
       (``inject_user_message``), NOT a ``send-keys``-typed slash command.
       Typing the literal ``/summarize`` opens cursor-agent's slash-command
       autocomplete dropdown, and the single submit Enter then confirms the
       highlighted completion instead of submitting the command — so the
       command was never sent (the original bug, seen as ``/summarize`` left
       sitting in the input box).
    2. **The handler raises the spinner but must NOT complete it.** It publishes
       ``response.compaction.in_progress`` (→ "Compacting conversation…") only.
       cursor-agent runs the summarization asynchronously in the pane after the
       submit, so completing here would flash "Conversation compacted" while
       the TUI is still summarizing.  The ``completed`` edge is emitted later by
       the cursor forwarder when it observes the summary blob (covered by
       ``tests/test_cursor_native_forwarder.py``).
    """
    from omnigent.runner.app import _session_event_queues_ref

    monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", tmp_path / "cursor-bridge")

    captured: list[tuple[Any, str, float]] = []

    def _fake_inject(bridge_dir: Any, *, content: str, timeout_s: float) -> None:
        """Record the bracketed-paste call without touching tmux."""
        captured.append((bridge_dir, content, timeout_s))

    monkeypatch.setattr(cursor_native_bridge, "inject_user_message", _fake_inject)

    cursor_native_spec = _harness_spec("cursor-native")

    conv_id = "764ebbade28dd774a5d673378c034933"
    app, _ = await _build_app_for_spec(cursor_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        # Drain creation-time events so the drain below isolates only what
        # /compact emits.
        _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "compact"},
        )

        queued_events = _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

    # 200 = cursor-native dispatch routed to the compact handler and the paste
    # succeeded. 204 would mean the dispatch fell through to the in-process
    # no-op branch (the original gap) → Omnigent runs its own compaction and 400s.
    assert resp.status_code == 200, (
        f"Cursor-native compact must return 200 from /events; got {resp.status_code}: {resp.text}"
    )
    # Exactly one paste call. 0 = dispatch missed the cursor branch.
    assert len(captured) == 1, (
        f"Expected one inject_user_message call from cursor compact, got {len(captured)}."
    )
    bridge_dir, content, timeout_s = captured[0]
    assert bridge_dir == cursor_native_bridge.bridge_dir_for_session_id(conv_id)
    # The literal ``/summarize`` is cursor-agent's compaction command. It is
    # delivered as *paste content*, not a typed slash command, so the
    # autocomplete dropdown never opens and the submit Enter sends the command.
    assert content == "/summarize", f"Expected '/summarize' paste content, got {content!r}."
    # 1.0s short timeout: a missing tmux target means the pane isn't attached,
    # so there is no live cursor TUI to compact.
    assert timeout_s == 1.0

    # The handler raises the spinner (in_progress) but must NOT complete it —
    # completion is the forwarder's job once the summary blob actually lands.
    # A regression re-adding ``completed`` here would flash the permanent
    # "Conversation compacted" marker while the TUI is still summarizing.
    compaction_types = [
        e.get("type")
        for e in queued_events
        if str(e.get("type", "")).startswith("response.compaction")
    ]
    assert compaction_types == ["response.compaction.in_progress"], (
        f"Handler must publish only in_progress (forwarder completes it); "
        f"got {compaction_types!r}."
    )
    in_progress = next(
        e for e in queued_events if e.get("type") == "response.compaction.in_progress"
    )
    assert in_progress.get("task_id") == conv_id, (
        f"in_progress must carry the session id as task_id; got {in_progress!r}."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize(
    ("inject_exc", "label"),
    [
        # Pane not attached: _wait_for_tmux_info / _run_tmux raise RuntimeError.
        (RuntimeError("tmux target is not advertised"), "runtime"),
        # Filesystem fault writing the paste tempfile into bridge_dir (disk
        # full, perms, dir removed). cursor's inject_user_message has this
        # surface; the claude-native analog does not. A narrow
        # ``except (RuntimeError, ValueError)`` would let this escape AFTER
        # in_progress fired, stranding the spinner with no failed edge.
        (OSError("No space left on device"), "oserror"),
    ],
)
async def test_events_compact_on_cursor_native_503_dismisses_spinner_on_inject_failure(
    inject_exc: Exception,
    label: str,
    deferred: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    An injection failure surfaces as 503 AND dismisses the spinner.

    The handler publishes ``response.compaction.in_progress`` before injecting,
    so every failure path must publish ``response.compaction.failed`` to
    dismiss the "Compacting…" spinner — otherwise it is stranded forever — and
    must NOT publish ``completed`` (the history was never compacted). Covers
    both the tmux ``RuntimeError`` and the tempfile ``OSError`` surfaces; the
    latter is unique to cursor's bracketed-paste path.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests._helpers.polling import poll_until_async

    monkeypatch.setattr(cursor_native_bridge, "_BRIDGE_ROOT", tmp_path / "cursor-bridge")

    def _fake_inject(bridge_dir: Any, *, content: str, timeout_s: float) -> None:
        """Simulate an injection failure (tmux down, or tempfile write fault)."""
        del bridge_dir, content, timeout_s
        raise inject_exc

    monkeypatch.setattr(cursor_native_bridge, "inject_user_message", _fake_inject)

    cursor_native_spec = _harness_spec("cursor-native")

    conv_id = uuid.uuid4().hex
    app, _ = await _build_app_for_spec(cursor_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

        resp = await client.post(
            f"/v1/sessions/{conv_id}/mcp/execute"
            if deferred
            else f"/v1/sessions/{conv_id}/events",
            json={
                **_SELF_COMPACT_TOOL_CALL,
            }
            if deferred
            else {"type": "compact"},
        )

        if deferred:
            assert resp.status_code == 200, resp.text
            assert json.loads(resp.json()["result"]["output"])["status"] == "queued"
            await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
            await poll_until_async(
                lambda: (
                    conv_id not in app.state.session_compact_pending
                    and conv_id not in app.state.session_compact_dispatching
                )
            )

        queued_events = _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

    if not deferred:
        assert resp.status_code == 503, (
            f"Cursor-native compact with no live pane must return 503; "
            f"got {resp.status_code}: {resp.text}"
        )
        body = resp.json()
        assert body.get("error") == "cursor_native_compact_failed", (
            f"503 body must carry the cursor bridge-failure error code; got {body!r}"
        )

    compaction_types = [
        e.get("type")
        for e in queued_events
        if str(e.get("type", "")).startswith("response.compaction")
    ]
    # in_progress raised the spinner; failed must dismiss it. completed must
    # never fire — the history was not compacted.
    assert compaction_types == [
        "response.compaction.in_progress",
        "response.compaction.failed",
    ], f"Expected in_progress then failed (no completed); got {compaction_types!r}."


@pytest.mark.asyncio
async def test_events_compact_on_pi_native_enqueues_compact_payload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    POST ``/events`` with ``{"type":"compact"}`` on a pi-native session
    queues a ``compact`` payload to the Pi extension inbox and returns 200.

    Pi owns its context window inside the resident Pi TUI process, so explicit
    compaction must run there (the Omnigent server's AP-side compaction would
    only summarise the transcript mirror and desync the two, and 400s on the
    LLM-less pi-native pseudo-agent). The runner's ``compact`` dispatch routes
    to ``_handle_pi_native_compact``, which drops a ``compact`` payload into the
    bridge inbox; the resident extension consumes it and calls Pi's
    ``ExtensionContext.compact()``.

    Regression guard: the dispatch originally enumerated only claude/codex/
    cursor-native, so pi-native fell through to the 204 no-op.

    Pins:
    1. 200 returned (not 204) so the Omnigent server skips its own AP-side
       compaction.
    2. A ``compact_*`` payload is written to the session's bridge inbox.
    3. /compact is a control signal and publishes no ``session.status`` events.
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge
    from omnigent.runner.app import _session_event_queues_ref

    conv_id = "03f435963d78fe4ea313325f729eefc5"
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")

    pi_native_spec = _harness_spec("pi-native")

    app, _ = await _build_app_for_spec(pi_native_spec)

    async with _runner_client(app) as client:
        # Seeds _session_spec_cache so the dispatch detects "pi-native".
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        # Drain creation-time events (pi-native auto-create enqueues
        # session.terminal_pending and, with no real Pi terminal in the test,
        # a session.status failure) so the drain below isolates only what
        # /compact emits.
        _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "compact"},
        )

        # /compact is a control signal; it must not enqueue session.status events.
        queue = _session_event_queues_ref.get(conv_id)
        queued_events: list[dict[str, Any]] = []
        if queue is not None:
            while not queue.empty():
                item = queue.get_nowait()
                if isinstance(item, dict):
                    queued_events.append(item)

    # 1) 200 means pi-native owns its context, so the control was handled in the
    # terminal and the server must skip its own compaction. 204 would mean the
    # dispatch fell through to the no-op (the original bug).
    assert resp.status_code == 200, (
        f"pi-native compact must return 200; got {resp.status_code}: {resp.text}"
    )

    # 2) The compact request reached the bridge inbox (the extension's
    # compaction channel). If empty, the dispatch fell through to the no-op.
    inbox = pi_native_bridge.bridge_dir_for_session_id(conv_id) / "inbox"
    queued = sorted(p.name for p in inbox.glob("*.json")) if inbox.exists() else []
    assert any("compact_" in name for name in queued), (
        f"pi-native compact must enqueue a compact payload to the bridge inbox; "
        f"inbox contained {queued!r}."
    )

    # 3) No session.status events; /compact is a control signal, not a state change.
    assert queued_events == [], (
        f"pi-native compact must not publish session events; got {queued_events!r}."
    )


@pytest.mark.asyncio
async def test_events_compact_on_pi_native_returns_503_when_inbox_unwritable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    Pi-native compact returns 503 when the bridge inbox cannot be written.

    Sister to the happy-path test. If the inbox enqueue raises OSError (e.g. a
    filesystem fault), the handler surfaces 503 with the
    ``pi_native_compact_failed`` code rather than silently swallowing the
    request; the Omnigent server then treats it as not-handled.
    """
    import omnigent.harnesses.pi_native.bridge as pi_native_bridge

    conv_id = "9c52b3dbe1d543718c1678a256017326"
    monkeypatch.setattr(pi_native_bridge, "_BRIDGE_ROOT", tmp_path / "pi-bridge")

    def _boom(*_args: Any, **_kwargs: Any) -> str:
        """Simulate an unwritable inbox."""
        raise OSError("inbox is read-only")

    monkeypatch.setattr(pi_native_bridge, "enqueue_compact", _boom)

    pi_native_spec = _harness_spec("pi-native")

    app, _ = await _build_app_for_spec(pi_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "compact"},
        )

    assert resp.status_code == 503, (
        f"pi-native compact with unwritable inbox must return 503; "
        f"got {resp.status_code}: {resp.text}"
    )
    body = resp.json()
    assert body.get("error") == "pi_native_compact_failed", (
        f"503 body must carry the pi bridge-failure error code; got {body!r}"
    )


@pytest.mark.asyncio
async def test_events_compact_on_qwen_native_submits_compress_and_raises_spinner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` ``{"type":"compact"}`` on a qwen-native session submits
    ``/compress`` via the input file, returns 200, and raises the spinner only.

    qwen owns its context window inside the TUI, so compaction runs there
    (``/compress``), not as AP-side compaction; same rationale as cursor-native.
    Unlike cursor, injection is file-based: a ``submit`` line routes through
    qwen's ``RemoteInputWatcher`` then ``submitQuery``, which processes the slash
    command (no autocomplete-dropdown trap). The 200 is load-bearing (server
    reads it to know the control was handled). The handler publishes only
    ``in_progress``; the ``completed`` edge is the compaction mirror's job once
    the ``chat_compression`` record lands (covered in test_qwen_native_forwarder).
    """
    from omnigent.runner.app import _session_event_queues_ref

    captured: list[tuple[Any, str]] = []

    def _fake_submit(bridge_dir: Any, *, content: str) -> None:
        """Record the input-file submit without touching disk."""
        captured.append((bridge_dir, content))

    monkeypatch.setattr(qwen_native_bridge, "submit_user_message", _fake_submit)

    qwen_native_spec = _harness_spec("qwen-native")

    conv_id = "233c1fedaaeb18c91267904e79b7d10c"
    app, _ = await _build_app_for_spec(qwen_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "compact"},
        )

        queued_events = _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

    assert resp.status_code == 200, (
        f"qwen-native compact must return 200 from /events; got {resp.status_code}: {resp.text}"
    )
    assert len(captured) == 1, (
        f"Expected one submit_user_message call from qwen compact, got {len(captured)}."
    )
    bridge_dir, content = captured[0]
    assert bridge_dir == qwen_native_bridge.bridge_dir_for_session_id(conv_id)
    assert content == "/compress", f"Expected '/compress' submit content, got {content!r}."

    compaction_types = [
        e.get("type")
        for e in queued_events
        if str(e.get("type", "")).startswith("response.compaction")
    ]
    assert compaction_types == ["response.compaction.in_progress"], (
        f"Handler must publish only in_progress (mirror completes it); got {compaction_types!r}."
    )
    in_progress = next(
        e for e in queued_events if e.get("type") == "response.compaction.in_progress"
    )
    assert in_progress.get("task_id") == conv_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deferred", "exc"), [(False, RuntimeError), (True, RuntimeError), (True, ValueError)]
)
async def test_events_compact_on_qwen_native_503_dismisses_spinner_on_submit_failure(
    monkeypatch: pytest.MonkeyPatch,
    deferred: bool,
    exc: type[Exception],
) -> None:
    """A submit failure surfaces as 503 AND dismisses the spinner (in_progress->failed).

    Deferred requests raise the same control the manual path uses, so even an
    exception the control does not publish itself (ValueError) yields exactly
    one failure event.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests._helpers.polling import poll_until_async

    def _fake_submit(bridge_dir: Any, *, content: str) -> None:
        del bridge_dir, content
        raise exc("input file unwritable")

    monkeypatch.setattr(qwen_native_bridge, "submit_user_message", _fake_submit)

    qwen_native_spec = _harness_spec("qwen-native")

    conv_id = "7c94e9a0306b300d81233cccef543a84"
    app, _ = await _build_app_for_spec(qwen_native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

        resp = await client.post(
            f"/v1/sessions/{conv_id}/mcp/execute"
            if deferred
            else f"/v1/sessions/{conv_id}/events",
            json={
                **_SELF_COMPACT_TOOL_CALL,
            }
            if deferred
            else {"type": "compact"},
        )

        if deferred:
            assert resp.status_code == 200, resp.text
            assert json.loads(resp.json()["result"]["output"])["status"] == "queued"
            await client.post(
                f"/v1/sessions/{conv_id}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
            await poll_until_async(
                lambda: (
                    conv_id not in app.state.session_compact_pending
                    and conv_id not in app.state.session_compact_dispatching
                )
            )

        queued_events = _drain_session_event_queue(_session_event_queues_ref.get(conv_id))

    if not deferred:
        assert resp.status_code == 503, f"got {resp.status_code}: {resp.text}"
        assert resp.json().get("error") == "qwen_native_compact_failed"
    compaction_types = [
        e.get("type")
        for e in queued_events
        if str(e.get("type", "")).startswith("response.compaction")
    ]
    assert compaction_types == [
        "response.compaction.in_progress",
        "response.compaction.failed",
    ], f"Expected in_progress then failed (no completed); got {compaction_types!r}."


class _FakeOpenCodeCompactClient:
    """OpenCode client stub recording ``compact`` calls."""

    def __init__(self, *, compact_error: BaseException | None = None) -> None:
        self._compact_error = compact_error
        self.compact_calls: list[str] = []
        self.closed = False

    async def compact(self, session_id: str) -> dict[str, Any]:
        if self._compact_error is not None:
            raise self._compact_error
        self.compact_calls.append(session_id)
        return {"id": "msg_compaction", "type": "compaction"}

    async def aclose(self) -> None:
        self.closed = True


class _FakeOpenCodeCompactServer:
    """``OpenCodeNativeServer`` stub whose ``client()`` returns a fixed stub."""

    def __init__(self, client: _FakeOpenCodeCompactClient) -> None:
        self._client = client

    def client(self, *, directory: str | None = None) -> _FakeOpenCodeCompactClient:
        del directory
        return self._client


async def _drive_opencode_native_compact(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    conv_id: str,
    compact_error: BaseException | None = None,
    with_server: bool = True,
) -> tuple[httpx.Response, _FakeOpenCodeCompactClient]:
    """Create an opencode-native session and POST a ``compact`` control event."""
    from omnigent.harnesses.opencode_native import bridge as opencode_native_bridge
    from omnigent.harnesses.opencode_native.bridge import OpenCodeNativeBridgeState
    from omnigent.runner.app import _AUTO_OPENCODE_SERVERS, _session_event_queues_ref
    from tests.runner.helpers import make_test_terminal_instance

    spec = _harness_spec("opencode-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("opencode", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("opencode", "main")] = instance
    client = _FakeOpenCodeCompactClient(compact_error=compact_error)
    state = OpenCodeNativeBridgeState(
        session_id=conv_id,
        server_base_url="http://127.0.0.1:1",
        opencode_session_id="ses_x",
    )
    monkeypatch.setattr(opencode_native_bridge, "read_bridge_state", lambda _dir: state)
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminal_registry,
    )
    try:
        async with _runner_client(app) as http_client:
            create_resp = await http_client.post(
                "/v1/sessions",
                json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
            )
            assert create_resp.status_code == 201, create_resp.text
            _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
            if with_server:
                _AUTO_OPENCODE_SERVERS[conv_id] = _FakeOpenCodeCompactServer(client)
            resp = await http_client.post(
                f"/v1/sessions/{conv_id}/events", json={"type": "compact"}
            )
        return resp, client
    finally:
        _AUTO_OPENCODE_SERVERS.pop(conv_id, None)
        _session_event_queues_ref.pop(conv_id, None)


@pytest.mark.asyncio
async def test_events_compact_on_opencode_native_calls_compact(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """opencode-native compact calls ``POST /compact`` with no model and returns 200.

    The 200 is load-bearing: the Omnigent server reads it to skip its own
    compaction for this session.
    """
    resp, client = await _drive_opencode_native_compact(
        monkeypatch, tmp_path, conv_id="f67241520c2101c4de5f81b976467bad"
    )
    assert resp.status_code == 200, resp.text
    assert client.compact_calls == ["ses_x"]
    assert client.closed


@pytest.mark.asyncio
async def test_events_compact_on_opencode_native_503_when_compact_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failing ``/compact`` surfaces 503 so the server does not double-compact."""
    from omnigent.harnesses.opencode_native.client import OpenCodeClientError

    resp, client = await _drive_opencode_native_compact(
        monkeypatch,
        tmp_path,
        conv_id="309c268a432cb4dbda4e8c15585578ee",
        compact_error=OpenCodeClientError("compact failed: 409"),
    )
    assert resp.status_code == 503, resp.text
    assert resp.json().get("error") == "opencode_native_compact_failed"
    assert client.closed


@pytest.mark.asyncio
async def test_events_compact_on_opencode_native_503_when_not_active(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """With no live server the compact reports 503 and never calls OpenCode."""
    resp, client = await _drive_opencode_native_compact(
        monkeypatch,
        tmp_path,
        conv_id="90c89e7e5e9131aa4bb062fd427927ae",
        with_server=False,
    )
    assert resp.status_code == 503, resp.text
    assert client.compact_calls == []


@pytest.mark.asyncio
async def test_events_clear_on_opencode_native_relaunches_fresh(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``/clear`` relaunches OpenCode without resuming, forking, or seeding."""
    from omnigent.runner import native_controls
    from tests.runner.helpers import make_test_terminal_instance

    conv_id = "4f1c2b7e9d0a4c55b1e7a3c9d2f60a18"
    spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={"harness": "opencode-native"}),
    )

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    calls: list[dict[str, Any]] = []

    async def _fake_auto_create(*args: Any, **kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(native_controls, "_auto_create_opencode_terminal", _fake_auto_create)
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("opencode", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(conv_id, {})[("opencode", "main")] = instance
    app = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=terminal_registry,
    )
    async with _runner_client(app) as http_client:
        create_resp = await http_client.post(
            "/v1/sessions", json={"session_id": conv_id, "agent_id": "ag_1"}
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await http_client.post(f"/v1/sessions/{conv_id}/events", json={"type": "clear"})

    assert resp.status_code == 200, resp.text
    assert len(calls) == 1
    assert calls[0]["fresh"] is True


@pytest.mark.asyncio
async def test_events_clear_on_opencode_native_waits_for_an_idle_reap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``/clear`` relaunches OpenCode only after a reap holding the terminal lock finishes.

    The relaunch reuses the session's tool relay before it registers the new pane;
    interleaved with a reap, the reap would close the relay the new pane uses.
    """
    from omnigent.runner.app import _session_event_queues_ref
    from tests.runner.helpers import make_test_terminal_instance

    conv_id = f"conv_{uuid.uuid4().hex[:12]}"
    terminal_registry = TerminalRegistry()
    instance = make_test_terminal_instance("opencode", "main", tmp_path)
    terminal_registry._by_conversation[conv_id] = {("opencode", "main"): instance}
    relaunches: list[str] = []

    async def _record_relaunch(session_id: str, *args: object, **kwargs: object) -> None:
        del args, kwargs
        relaunches.append(session_id)

    monkeypatch.setattr(native_controls, "_auto_create_opencode_terminal", _record_relaunch)
    app, _pm = await _build_app_for_spec(
        _harness_spec("opencode-native"), terminal_registry=terminal_registry
    )
    async with _runner_client(app) as http_client:
        create_resp = await http_client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        _drain_session_event_queue(_session_event_queues_ref.get(conv_id))
        lock = app.state.native_terminal_ensure_locks["opencode"].setdefault(
            conv_id, asyncio.Lock()
        )
        async with lock:
            clear = asyncio.create_task(
                http_client.post(f"/v1/sessions/{conv_id}/events", json={"type": "clear"})
            )
            await asyncio.sleep(0.2)
            assert not relaunches, "/clear relaunched OpenCode while the lock was held"
        resp = await clear
        assert resp.status_code == 200, resp.text
        assert relaunches == [conv_id]


@pytest.mark.asyncio
async def test_events_compact_on_non_native_session_is_204_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Non-native sessions accept compact and 204 without side effects.

    The Omnigent server forwards ``compact`` to ``/events`` for every harness,
    so the runner must accept the event and 204 — never reach the
    slash-command injector. The server then returns a 400 to the client
    (SDK harnesses control their own context; AP-side compaction is not available).
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
    ) -> None:
        """Fail the test if a non-native session reaches the injector."""
        del bridge_dir, command, timeout_s, auto_confirm
        raise AssertionError(
            "inject_slash_command must never be called for non-native "
            "sessions — compact is an AP-side operation for in-process harnesses."
        )

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    # Default harness (in-process LLM loop), NOT claude-native.
    default_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={}),
    )

    app, _ = await _build_app_for_spec(default_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "49f1d65e8b591ac277b7fca4e50f228c",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/49f1d65e8b591ac277b7fca4e50f228c/events",
            json={"type": "compact"},
        )

    # 204 = the dispatch saw a non-native harness and returned the
    # no-op short-circuit before any inject. The fake injector above
    # asserts loudly if reached, so silence here proves the no-op.
    assert resp.status_code == 204, (
        f"Non-native compact must return 204 no-op; got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_payload,inject_attr",
    # ``/fork`` creates a new conversation that reuses the
    # same Claude process (same bridge_dir), so the new session has
    # bridge_id != conv_id, stored on the ``omnigent.harnesses.claude_native.main
    # .bridge_id`` label. The runner-side native dispatch MUST
    # resolve bridge_id via ``_claude_native_bridge_id_for_session``
    # so the slash command lands in the right pane. Using
    # ``bridge_dir_for_conversation_id(conv_id)`` would target a
    # stale / non-existent dir and silently 503.
    #
    # This is the bug that forced a revert. Pinned
    # here for both effort_change and model_change.
    [
        ({"type": "effort_change", "effort": "high"}, "inject_slash_command"),
        ({"type": "model_change", "model": "claude-opus-4-7"}, "inject_slash_command"),
    ],
    ids=["effort_change", "model_change"],
)
async def test_events_native_dispatch_resolves_bridge_id_via_label_lookup(
    monkeypatch: pytest.MonkeyPatch,
    event_payload: dict[str, Any],
    inject_attr: str,
) -> None:
    """
    Native effort / model dispatch must call
    ``_claude_native_bridge_id_for_session`` to resolve the
    bridge_id, not pass conv_id straight to
    ``bridge_dir_for_conversation_id``.

    Regression test for the bug that forced a revert. The
    handlers used ``bridge_dir_for_conversation_id(conv_id)``
    directly, which is broken for ``/fork`` sessions (bridge_id !=
    conv_id, stored on label
    ``omnigent.claude_native.bridge_id``).

    Strategy: monkeypatch ``_claude_native_bridge_id_for_session``
    to return a sentinel bridge_id distinct from conv_id. Then
    assert that the dispatch resolves the bridge_dir from the
    sentinel — proving the handler went through the label-lookup
    path rather than calling ``bridge_dir_for_conversation_id``
    directly. If the handler regresses to the conv_id-only path,
    the assertion fails.
    """

    captured_bridge_dir: list[Any] = []

    def _fake_inject(bridge_dir: Any, **kwargs: Any) -> None:
        """Record the bridge_dir the dispatch resolved."""
        del kwargs
        captured_bridge_dir.append(bridge_dir)

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    sentinel_bridge_id = "bridge_from_fork_label_xyz"

    async def _fake_bridge_id_lookup(*, server_client: Any, session_id: str) -> str:
        """Pretend the session's bridge_id label is the sentinel."""
        del server_client, session_id
        return sentinel_bridge_id

    monkeypatch.setattr(
        native_controls,
        "_claude_native_bridge_id_for_session",
        _fake_bridge_id_lookup,
    )

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    conv_id = "94e59ac02c7c81b1f65ba05e6481d759"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json=event_payload,
        )

    # The dispatch ran the native handler (inject was called via the
    # fake, which doesn't raise) and returned 204.
    assert resp.status_code == 204, (
        f"Native dispatch for {event_payload['type']!r} must return "
        f"204; got {resp.status_code}: {resp.text}"
    )
    # Exactly one inject call, with the bridge_dir derived from the
    # sentinel bridge_id — NOT from the conv_id.
    assert len(captured_bridge_dir) == 1, (
        f"Expected one inject call, got {len(captured_bridge_dir)}"
    )
    expected = bridge_dir_for_bridge_id(sentinel_bridge_id)
    assert captured_bridge_dir[0] == expected, (
        f"Native dispatch used the wrong bridge_dir. Expected the "
        f"bridge_id-label path ({expected!r}); got "
        f"{captured_bridge_dir[0]!r}. If this matches the conv_id-"
        f"hashed path, the handler regressed to ``bridge_dir_for_"
        f"conversation_id(conv_id)`` and would silently 503 against "
        f"the stale dir on real /fork sessions — the same bug that "
        f"previously forced a revert."
    )


@pytest.mark.asyncio
async def test_events_model_change_on_native_session_types_slash_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` with ``{"type":"model_change","model":"claude-opus-4-7"}``
    on a claude-native session injects ``/model claude-opus-4-7`` into tmux.

    Mirrors the effort_change happy-path test. Pins that the new
    runner dispatch routes model_change to the native handler and
    assembles the right slash command.
    """
    from omnigent.runner.app import _session_event_queues_ref

    captured: list[Any] = []

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        ready_timeout_s: float | None = None,
    ) -> None:
        """Record the call and return without touching tmux."""
        captured.append((bridge_dir, command, timeout_s, confirm_hint))

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)
    # The pane's own picker vocabulary: this id occupies the custom slot, so
    # ``/model`` takes it exactly rather than stepping down to ``opus``.
    monkeypatch.setattr(
        claude_native_bridge,
        "read_model_env",
        lambda _bridge_dir: {"ANTHROPIC_CUSTOM_MODEL_OPTION": "claude-opus-4-7"},
    )

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "57c7c1acc5eeec3978c5e62043da51a4",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        # Drain creation-time events (claude-native auto-create enqueues
        # session.terminal_pending) so the drain below isolates only
        # what model_change emits.
        _drain_session_event_queue(
            _session_event_queues_ref.get("57c7c1acc5eeec3978c5e62043da51a4")
        )

        resp = await client.post(
            "/v1/sessions/57c7c1acc5eeec3978c5e62043da51a4/events",
            json={"type": "model_change", "model": "claude-opus-4-7"},
        )

        # Drain the event queue before delete clears it. model_change
        # is a control signal, not a state change — no events should
        # land on the SSE queue.
        queue = _session_event_queues_ref.get("57c7c1acc5eeec3978c5e62043da51a4")
        queued_events: list[dict[str, Any]] = []
        if queue is not None:
            while not queue.empty():
                item = queue.get_nowait()
                if isinstance(item, dict):
                    queued_events.append(item)

    assert resp.status_code == 204, (
        f"Native model_change must return 204 from /events; got {resp.status_code}: {resp.text}"
    )
    assert len(captured) == 1, (
        f"Expected one inject_slash_command call from native model_change, got {len(captured)}."
    )
    _bridge_dir, command, timeout_s, confirm_hint = captured[0]
    assert command == "/model claude-opus-4-7", (
        f"Expected '/model claude-opus-4-7' literal, got {command!r}."
    )
    assert timeout_s == 1.0
    # The model dialog's title is known, so it is polled for rather than
    # confirmed blind after a fixed settle.
    assert confirm_hint == claude_native_bridge.SWITCH_MODEL_DIALOG_HINT
    assert queued_events == [], (
        f"model_change must not publish session events; got {queued_events!r}."
    )


async def _post_model_change_with_status_sequence(
    monkeypatch: pytest.MonkeyPatch,
    status_values: list[str | None],
    pane_status: str | None = None,
    *,
    model: str = "claude-opus-4-7",
    picker_values: tuple[str, ...] = (),
    picker_source: str = "bridge",
    empty_session_catalog: bool = False,
    stored_catalog_rows: list[dict[str, object]] | None = None,
    pane_idle_after_polls: int | None = None,
    model_env: dict[str, str] | None = None,
    expected_command: str | None = None,
    acknowledged_after_polls: int | None = None,
) -> Any:
    """Run one claude-native ``model_change`` with a scripted status file.

    ``status_values`` are successive ``read_claude_status_model`` answers
    (the first is the pre-injection baseline); the last value repeats once
    the script is exhausted. Injection is stubbed; the confirm pacing is
    tightened so the unconfirmed path stays fast.

    :returns: The ``/events`` HTTP response.
    """

    commands: list[str] = []

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        ready_timeout_s: float | None = None,
    ) -> None:
        del bridge_dir, timeout_s, auto_confirm, confirm_hint, ready_timeout_s
        commands.append(command)

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)
    monkeypatch.setattr(
        claude_native_bridge,
        "read_model_env",
        lambda _bridge_dir: (
            {"ANTHROPIC_CUSTOM_MODEL_OPTION": "claude-opus-4-7"}
            if model_env is None
            else model_env
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config",
        lambda *, spec: None,
    )
    monkeypatch.setattr(
        claude_native_bridge,
        "read_model_picker_values",
        lambda _: list(picker_values) if picker_source == "bridge" else [],
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.stored_claude_picker_values",
        lambda _config, _rows=None: list(picker_values) if picker_source == "catalog" else [],
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.stored_claude_catalog_rows",
        lambda _config: stored_catalog_rows,
    )

    async def _catalog(_config: object) -> list[dict[str, object]]:
        if empty_session_catalog:
            return []
        return [{"id": value, "model": value} for value in picker_values]

    monkeypatch.setattr("omnigent.harnesses.claude_native.main.claude_launch_catalog", _catalog)
    script = list(status_values)

    def _scripted_status(_bridge_dir: Any) -> str | None:
        return script.pop(0) if len(script) > 1 else script[0]

    monkeypatch.setattr(claude_native_bridge, "read_claude_status_model", _scripted_status)
    acknowledgement_polls = 0

    def _acknowledged(_bridge_dir: Any, *, command: str) -> bool:
        nonlocal acknowledgement_polls
        del command
        acknowledgement_polls += 1
        return (
            acknowledged_after_polls is not None
            and acknowledgement_polls >= acknowledged_after_polls
        )

    monkeypatch.setattr(
        claude_native_bridge, "model_switch_acknowledged", _acknowledged, raising=False
    )
    # No tmux behind these tests: the in-loop dialog check must not spend a
    # real 1 s tmux-info wait per poll.
    monkeypatch.setattr(
        claude_native_bridge,
        "confirm_dialog_if_open",
        lambda _b, *, hint: False,
    )
    monkeypatch.setattr(native_controls, "_CLAUDE_MODEL_CONFIRM_TIMEOUT_S", 0.3)
    monkeypatch.setattr(native_controls, "_CLAUDE_MODEL_CONFIRM_POLL_S", 0.01)

    native_spec = _harness_spec("claude-native")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return native_spec

    pm = _FakeProcessManager(_ScriptedHarnessClient([]))
    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    if pane_idle_after_polls is not None:
        polls = 0

        def _turn_settles(_bridge_dir: Any, *, hint: str) -> bool:
            nonlocal polls
            polls += 1
            if polls >= pane_idle_after_polls:
                app.state.native_pane_status["68c7c1acc5eeec3978c5e62043da51a5"] = "idle"
            return False

        monkeypatch.setattr(claude_native_bridge, "confirm_dialog_if_open", _turn_settles)
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "68c7c1acc5eeec3978c5e62043da51a5",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        if pane_status is not None:
            app.state.native_pane_status["68c7c1acc5eeec3978c5e62043da51a5"] = pane_status
        if picker_source == "session" or empty_session_catalog:
            catalog = await client.get(
                "/v1/sessions/68c7c1acc5eeec3978c5e62043da51a5/claude-model-options"
            )
            assert catalog.status_code == 200, catalog.text
        response = await client.post(
            "/v1/sessions/68c7c1acc5eeec3978c5e62043da51a5/events",
            json={"type": "model_change", "model": model},
        )
    switch_rejected = empty_session_catalog or stored_catalog_rows == []
    assert commands == ([] if switch_rejected else [expected_command or f"/model {model}"])
    return response


@pytest.mark.asyncio
async def test_events_model_change_confirms_against_the_status_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The switch replies success only after the pane's status shows it.

    The statusLine snapshot starts on the old model and flips to the picked
    one after the injection — the design's confirmed-switch contract: the
    reply follows the pane, not the keystroke.
    """
    resp = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-6", "claude-opus-4-6", "claude-opus-4-7"],
    )
    assert resp.status_code == 204, resp.text


@pytest.mark.parametrize(
    ("selected_model", "pin_model", "status_model", "status_code"),
    [
        ("opus", "system.ai.claude-opus-4-7[1m]", "system.ai.claude-opus-4-7[1m]", 204),
        (
            "system.ai.claude-opus-4-7[1m]",
            "system.ai.claude-opus-4-7[1m]",
            "claude-opus-4-7[1m]",
            204,
        ),
        ("opus[1m]", "system.ai.claude-opus-4-7", "claude-opus-4-7[1m]", 204),
        ("OPUS[1M]", "system.ai.claude-opus-4-7", "claude-opus-4-7[1m]", 204),
        ("opus[1m]", "system.ai.claude-opus-4-7[1M]", "claude-opus-4-7[1m]", 204),
        ("opus", "system.ai.claude-opus-4-7[1m]", "system.ai.claude-opus-4-6[1m]", 503),
        ("opus", "system.ai.claude-opus-4-7[1m]", "system.ai.claude-opus-4-6", 503),
        ("opus", "system.ai.claude-opus-4-7[1m]", "system.ai.claude-opus-4-7", 204),
        ("opus[1m]", "system.ai.claude-opus-4-7", "claude-opus-4-7", 204),
        ("OPUS[1M]", "system.ai.claude-opus-4-7", "claude-opus-4-7", 204),
        ("opus", "system.ai.claude-opus-4-7", "system.ai.claude-opus-4-7[1m]", 503),
        ("opus", None, "claude-opus-4-7", 503),
    ],
    ids=[
        "gateway-pin",
        "canonical-spelling",
        "bracket-alias",
        "uppercase-bracket-alias",
        "uppercase-pin-marker",
        "different-generation",
        "unmarked-different-generation",
        "unmarked-status-for-1m-pin",
        "unmarked-status-for-bracket-alias",
        "unmarked-status-for-uppercase-bracket-alias",
        "marked-status-for-plain-pin",
        "unpinned-alias",
    ],
)
async def test_events_model_change_confirms_unchanged_model_against_launch_pin(
    monkeypatch: pytest.MonkeyPatch,
    selected_model: str,
    pin_model: str | None,
    status_model: str,
    status_code: int,
) -> None:
    """An unchanged model confirms only the pin's exact generation and context.

    Claude Code's statusLine names a 1M model without its ``[1m]`` marker, so
    an unmarked status confirms a pick whose marker reached the pane; a marked
    status still has to match the pick's context.
    """

    async def _skip_terminal_creation(**_kwargs: Any) -> None:
        pass

    monkeypatch.setattr(
        "omnigent.runner.native.orchestration._auto_create_claude_terminal",
        _skip_terminal_creation,
    )
    resp = await _post_model_change_with_status_sequence(
        monkeypatch,
        [status_model],
        model=selected_model,
        picker_values=(selected_model,),
        model_env={"ANTHROPIC_DEFAULT_OPUS_MODEL": pin_model} if pin_model else {},
    )
    assert resp.status_code == status_code, resp.text


@pytest.mark.parametrize(
    "status_values",
    [
        ["system.ai.claude-sonnet-5-5"],
        [None, "system.ai.claude-sonnet-5-5"],
        ["system.ai.claude-haiku-5-5", "system.ai.claude-sonnet-5-5"],
    ],
    ids=["already-on-the-model", "status-not-written-yet", "switched-from-another-model"],
)
async def test_events_model_change_confirms_a_typed_1m_pick_by_its_unmarked_name(
    monkeypatch: pytest.MonkeyPatch,
    status_values: list[str | None],
) -> None:
    """A typed 1M pick confirms once the status names its model without the marker.

    After ``/model system.ai.claude-sonnet-5-5[1m]`` Claude Code's statusLine
    reads ``system.ai.claude-sonnet-5-5``, so a pane already on that model, or
    one whose status was not written before the switch, still confirms it.
    """
    resp = await _post_model_change_with_status_sequence(
        monkeypatch,
        status_values,
        model="system.ai.claude-sonnet-5-5[1m]",
        picker_values=("system.ai.claude-sonnet-5-5[1m]",),
        model_env={},
    )
    assert resp.status_code == 204, resp.text


@pytest.mark.parametrize("translation", ["alias", "custom-slot", "picker"])
@pytest.mark.parametrize("marker", ["[1m]", "[1M]"])
async def test_events_model_change_does_not_confirm_plain_pin_for_marked_selection(
    monkeypatch: pytest.MonkeyPatch,
    translation: str,
    marker: str,
) -> None:
    """A translation must not confirm the plain sibling of a 1M pick."""
    plain = "system.ai.claude-opus-4-7"
    model_env = {
        "alias": {"ANTHROPIC_DEFAULT_OPUS_MODEL": plain},
        "custom-slot": {"ANTHROPIC_CUSTOM_MODEL_OPTION": plain},
        "picker": {},
    }[translation]
    resp = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-7"],
        model=plain + marker,
        model_env=model_env,
        picker_values=(plain,) if translation == "picker" else (),
        expected_command="/model opus" if translation == "alias" else f"/model {plain}",
    )
    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "claude_native_model_unconfirmed"


@pytest.mark.parametrize("picker_source", ["bridge", "catalog", "session"])
async def test_events_managed_glm_switch_confirms_the_terminal_model(
    monkeypatch: pytest.MonkeyPatch, picker_source: str
) -> None:
    response = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-7", "claude-opus-4-7", "system.ai.glm-5-3"],
        model="system.ai.glm-5-3",
        picker_values=("system.ai.glm-5-3",),
        picker_source=picker_source,
    )
    assert response.status_code == 204, response.text


async def test_bound_claude_switch_preserves_private_model_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inference_config import inference_config_scope

    selected = "private/model-b[large]"
    config = {
        "providers": {"gateway": {"kind": "gateway"}},
        "inference": {
            "harnesses": {
                "claude-native": {
                    "provider": "gateway",
                    "default_model": selected,
                    "model_allowlist": [selected],
                }
            }
        },
    }
    with inference_config_scope(config):
        response = await _post_model_change_with_status_sequence(
            monkeypatch,
            ["private/model-a", selected],
            model=selected,
        )
    assert response.status_code == 204, response.text


async def test_bound_claude_1m_pick_is_confirmed_by_the_unmarked_status_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bound 1M pick is confirmed by the statusLine's unmarked model name.

    Claude Code's statusLine never carries ``[1m]``, so a bound session that
    already runs the model and picks its 1M variant reads the same name before
    and after. The unmarked name confirms the pick, as it does for a session
    whose model is not bound.
    """
    from omnigent.inference_config import inference_config_scope

    plain = "system.ai.claude-fable-5-1"
    selected = f"{plain}[1m]"
    config = {
        "providers": {"gateway": {"kind": "gateway"}},
        "inference": {
            "harnesses": {
                "claude-native": {
                    "provider": "gateway",
                    "default_model": plain,
                    "model_allowlist": [plain, selected],
                }
            }
        },
    }
    with inference_config_scope(config):
        response = await _post_model_change_with_status_sequence(
            monkeypatch,
            [plain],
            model=selected,
            expected_command=f"/model {selected}",
        )
    assert response.status_code == 204, response.text


async def test_bound_claude_switch_does_not_fold_private_model_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inference_config import inference_config_scope

    selected = "private/claude-opus-4-7"
    config = {
        "providers": {"gateway": {"kind": "gateway"}},
        "inference": {
            "harnesses": {
                "claude-native": {
                    "provider": "gateway",
                    "default_model": selected,
                    "model_allowlist": [selected],
                }
            }
        },
    }
    with inference_config_scope(config):
        response = await _post_model_change_with_status_sequence(
            monkeypatch,
            ["claude-opus-4-7"],
            model=selected,
        )
    assert response.status_code == 503, response.text
    assert response.json()["error"] == "claude_native_model_unconfirmed"


async def test_events_managed_glm_switch_rejects_an_unchanged_terminal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    response = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-7"],
        model="system.ai.glm-5-3",
        picker_values=("system.ai.glm-5-3",),
    )
    assert response.status_code == 503, response.text
    assert response.json()["error"] == "claude_native_model_unconfirmed"


@pytest.mark.parametrize("picker_source", ["bridge", "catalog"])
async def test_events_empty_catalog_does_not_restore_stale_picker_values(
    monkeypatch: pytest.MonkeyPatch, picker_source: str
) -> None:
    response = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-7"],
        model="system.ai.glm-5-3",
        picker_values=("system.ai.glm-5-3",),
        picker_source=picker_source,
        empty_session_catalog=True,
    )
    assert response.status_code == 503, response.text
    assert response.json()["error"] == "claude_native_model_unsupported"


async def test_events_empty_stored_catalog_overrides_stale_bridge_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An authoritative empty stored catalog beats launch-recorded vocabulary.

    With a cold session-options cache, nonempty bridge picker values from
    launch time must not spell a switch once background discovery has stored
    an explicitly empty catalog (every picker entry disabled): the request is
    rejected without injecting a command.
    """
    response = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-7"],
        model="system.ai.glm-5-3",
        picker_values=("system.ai.glm-5-3",),
        picker_source="bridge",
        stored_catalog_rows=[],
    )
    assert response.status_code == 503, response.text
    assert response.json()["error"] == "claude_native_model_unsupported"


@pytest.mark.asyncio
async def test_events_model_change_without_status_omits_bridge_path_from_log(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unverifiable model switch logs session context without the bridge path."""
    with caplog.at_level(logging.WARNING, logger="omnigent.runner.app"):
        resp = await _post_model_change_with_status_sequence(monkeypatch, [None])

    assert resp.status_code == 204, resp.text
    messages = [
        record.getMessage()
        for record in caplog.records
        if "model change" in record.getMessage() and "could not be verified" in record.getMessage()
    ]
    assert messages == [
        "claude-native model change for session=68c7c1acc5eeec3978c5e62043da51a5 "
        "could not be verified: no statusLine snapshot"
    ]
    bridge_dir = bridge_dir_for_bridge_id("68c7c1acc5eeec3978c5e62043da51a5")
    assert str(bridge_dir) not in messages[0]


@pytest.mark.asyncio
async def test_events_model_change_unconfirmed_switch_answers_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pane that never switches makes the ask fail loud, not pass silent.

    The statusLine snapshot keeps reporting the old model for the whole
    confirmation budget on an IDLE pane (the swallowed-dialog case): the
    runner must answer non-2xx so the server surfaces the divergence
    instead of the row claiming the pick.
    """
    resp = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-6"],
    )
    assert resp.status_code == 503, resp.text
    body = resp.json()
    assert body["error"] == "claude_native_model_unconfirmed"
    assert "did not confirm" in body["detail"]


@pytest.mark.asyncio
async def test_events_model_change_confirmed_by_claudes_acknowledgement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude Code's own "Set model to" line confirms a switch the statusLine never does.

    In production the statusLine snapshot kept its old reading for the whole
    budget on an idle pane while the pane itself showed the acknowledgement, so
    an applied switch was reported as "did not confirm the switch".
    """
    resp = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-6"],
        acknowledged_after_polls=2,
    )
    assert resp.status_code == 204, resp.text


@pytest.mark.asyncio
async def test_events_model_change_mid_turn_defers_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A switch during an active turn is deferred, never a visible failure.

    Claude queues a mid-turn ``/model`` and applies it when the turn
    settles — possibly well past the confirmation budget. With the pane
    reporting ``running``, the timeout answers success (a detached watcher
    keeps answering the late confirm dialog) so the user does not get a
    "was not switched" error for a switch that is still on its way; the
    harness's report settles the picker when it lands.
    """
    resp = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-6"],
        pane_status="running",
    )
    assert resp.status_code == 204, resp.text


_BOOT_SESSION_ID = "68c7c1acc5eeec3978c5e62043da51a6"

# Virtual seconds one confirm poll costs when the request runs on a `_VirtualClock`.
_VIRTUAL_CONFIRM_POLL_S = 0.25


class _VirtualClock:
    """A ``time`` stand-in whose ``sleep`` advances ``monotonic`` instead of blocking."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


async def _post_model_change_through_a_boot(
    monkeypatch: pytest.MonkeyPatch,
    *,
    wait: Callable[..., None],
    inject: Callable[..., None],
    status: Callable[[Any], str | None],
    clock: _VirtualClock | None = None,
    dialog_deadlines: list[float | None] | None = None,
    dialog: Callable[..., bool] | None = None,
) -> httpx.Response:
    """Run one claude-native ``model_change`` against a scripted terminal boot.

    ``wait``, ``inject`` and ``status`` stand in for the bridge's prompt wait,
    slash-command injection and statusLine read. The confirm poll is tightened
    so the unconfirmed path stays fast; its window is left to the handler.

    With a ``clock`` the handler reads it instead of the wall clock and each
    confirm poll costs it ``_VIRTUAL_CONFIRM_POLL_S``, so the budget arithmetic
    holds exactly on a loaded machine. The stand-ins advance it for the time
    they would take. ``dialog_deadlines`` collects the instant each in-request
    dialog check stops sending keys at (``None`` when it runs unbounded).
    ``dialog`` replaces the stand-in for ``confirm_dialog_if_open``.

    :returns: The ``/events`` response.
    """
    monkeypatch.setattr(claude_native_bridge, "wait_for_input_ready", wait)
    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", inject)
    monkeypatch.setattr(claude_native_bridge, "read_claude_status_model", status)
    monkeypatch.setattr(
        claude_native_bridge,
        "read_model_env",
        lambda _bridge_dir: {"ANTHROPIC_CUSTOM_MODEL_OPTION": "claude-opus-4-7"},
    )

    def _no_dialog(_bridge_dir: Any, *, hint: str) -> bool:
        del hint
        if dialog_deadlines is not None:
            dialog_deadlines.append(_injection_deadline())
        if clock is not None:
            clock.sleep(_VIRTUAL_CONFIRM_POLL_S)
        return False

    monkeypatch.setattr(claude_native_bridge, "confirm_dialog_if_open", dialog or _no_dialog)
    monkeypatch.setattr(native_controls, "_CLAUDE_MODEL_CONFIRM_POLL_S", 0.01)
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": _BOOT_SESSION_ID, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        if clock is not None:
            monkeypatch.setattr(native_controls, "time", clock)
        return await client.post(
            f"/v1/sessions/{_BOOT_SESSION_ID}/events",
            json={"type": "model_change", "model": "claude-opus-4-7"},
        )


def _injection_deadline() -> float | None:
    """The instant the bridge call running now stops sending keys at, if bound."""
    flag = claude_native_bridge._INJECTION_CANCEL_EVENT.get()
    return flag.at if isinstance(flag, native_controls._ClaudeControlDeadline) else None


def _prompt_wait_events(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The structured prompt-wait records the model-change handler logged."""
    return [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "claude_native_model_change_prompt_wait"
    ]


@pytest.mark.asyncio
async def test_events_model_change_takes_its_baseline_after_a_slow_boot(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A switch asked for mid-boot is typed after the boot and judged against it.

    While Claude Code starts, the statusLine snapshot is empty, so a baseline
    read at the top of the request is ``None``. The switch then lands under a
    spelling outside the expected set (a gateway's own id for the model), which
    only reads as a change against the booted pane's model.
    """
    events: list[str] = []
    state = {"booted": False, "switched": False}

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, ready_timeout_s, timeout_s
        events.append("wait")
        time.sleep(0.05)
        state["booted"] = True

    def _status(bridge_dir: Any) -> str | None:
        del bridge_dir
        if not state["booted"]:
            return None
        value = "gateway-claude-opus-4-7" if state["switched"] else "claude-opus-4-6"
        events.append(f"status:{value}")
        return value

    def _inject(bridge_dir: Any, *, command: str, **_kwargs: Any) -> None:
        del bridge_dir
        assert state["booted"], f"{command!r} was typed before the prompt was up"
        events.append("inject")
        state["switched"] = True

    with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
        resp = await _post_model_change_through_a_boot(
            monkeypatch, wait=_wait, inject=_inject, status=_status
        )

    assert resp.status_code == 204, resp.text
    assert events[:3] == ["wait", "status:claude-opus-4-6", "inject"], events
    (waited,) = _prompt_wait_events(caplog)
    assert waited.session_id == _BOOT_SESSION_ID
    assert waited.attributes["timed_out"] is False
    assert waited.attributes["waited_ms"] >= 50


@pytest.mark.asyncio
async def test_events_model_change_spends_its_budget_on_the_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow boot comes out of the request's budget instead of adding to it.

    The server abandons the request after ~20s and rolls the pick back, so the
    prompt wait is capped by what is left of the budget, the injection is
    handed only what the wait did not use, and the confirm window shrinks to
    fit. Its own 10s default stays in place here: only the clipping keeps a
    switch that never lands inside the budget. The request runs on virtual
    time, so none of this depends on how fast the machine is.
    """
    clock = _VirtualClock()
    started_at = clock.now
    monkeypatch.setattr(native_controls, "_CLAUDE_CONTROL_PROMPT_WAIT_S", 5.0)
    monkeypatch.setattr(native_controls, "_CLAUDE_CONTROL_BUDGET_S", 1.5)
    budgets: dict[str, float] = {}
    deadlines: list[float | None] = []
    dialog_deadlines: list[float | None] = []

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, timeout_s
        budgets["wait"] = ready_timeout_s
        deadlines.append(_injection_deadline())
        clock.sleep(0.4)

    def _inject(
        bridge_dir: Any,
        *,
        command: str,
        ready_timeout_s: float | None = None,
        **_kwargs: Any,
    ) -> None:
        del bridge_dir, command
        assert ready_timeout_s is not None
        budgets["inject"] = ready_timeout_s
        deadlines.append(_injection_deadline())

    resp = await _post_model_change_through_a_boot(
        monkeypatch,
        wait=_wait,
        inject=_inject,
        status=lambda _bridge_dir: "claude-opus-4-6",
        clock=clock,
        dialog_deadlines=dialog_deadlines,
    )

    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "claude_native_model_unconfirmed"
    # The 5s cap is clipped to the 1.5s budget, then the boot's 0.4s is subtracted.
    assert budgets["wait"] == pytest.approx(1.5)
    assert budgets["inject"] == pytest.approx(1.1)
    # The prompt wait, the injection and every in-request dialog answer stop
    # sending keys at the instant the request's budget ends.
    assert deadlines == [pytest.approx(started_at + 1.5)] * 2
    assert dialog_deadlines
    assert dialog_deadlines == [pytest.approx(started_at + 1.5)] * len(dialog_deadlines)
    # The confirm window ran out with the budget (give or take one poll), not its 10s default.
    assert clock.now - started_at <= 1.5 + _VIRTUAL_CONFIRM_POLL_S


@pytest.mark.asyncio
async def test_events_model_change_keeps_a_short_injection_wait_after_a_long_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A boot that uses up the prompt budget still leaves the injection a 1 s wait.

    The injection re-checks readiness itself, and one torn capture right after
    the prompt rendered must not fail the switch while the request still has
    budget. The floor stays clipped by the request deadline.
    """
    clock = _VirtualClock()
    monkeypatch.setattr(native_controls, "_CLAUDE_CONTROL_PROMPT_WAIT_S", 1.0)
    monkeypatch.setattr(native_controls, "_CLAUDE_CONTROL_BUDGET_S", 3.0)
    budgets: dict[str, float] = {}

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, timeout_s
        budgets["wait"] = ready_timeout_s
        clock.sleep(0.95)

    def _inject(
        bridge_dir: Any, *, command: str, ready_timeout_s: float | None = None, **_kwargs: Any
    ) -> None:
        del bridge_dir, command
        assert ready_timeout_s is not None
        budgets["inject"] = ready_timeout_s

    resp = await _post_model_change_through_a_boot(
        monkeypatch,
        wait=_wait,
        inject=_inject,
        status=lambda _bridge_dir: "claude-opus-4-6",
        clock=clock,
    )

    assert resp.status_code == 503, resp.text
    assert budgets["wait"] == pytest.approx(1.0)
    assert budgets["inject"] == pytest.approx(1.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["wait", "inject"])
async def test_events_model_change_reports_a_tmux_failure_as_503(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    """A tmux failure while waiting for the prompt or typing is a 503, not an unhandled error."""
    typed: list[str] = []

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, ready_timeout_s, timeout_s
        if stage == "wait":
            raise OSError("tmux: command not found")

    def _inject(bridge_dir: Any, *, command: str, **_kwargs: Any) -> None:
        del bridge_dir
        typed.append(command)
        raise OSError("tmux: command not found")

    resp = await _post_model_change_through_a_boot(
        monkeypatch, wait=_wait, inject=_inject, status=lambda _bridge_dir: None
    )

    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "claude_native_model_failed"
    # No person can act on this, so the reply names the log, not the raw text.
    detail = resp.json()["detail"]
    assert detail.startswith("Request failed on the runner; see the runner log for details:")
    assert "command not found" not in detail
    assert typed == ([] if stage == "wait" else ["/model claude-opus-4-7"])


_PASSWORD_PANE_TAIL = (
    " Last terminal output:\n"
    "✔ Unity Gateway connected\n"
    "• Enter password to configure settings for Claude Code.\n"
    "Password:"
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "error", "expected_detail"),
    [
        pytest.param(
            "wait",
            claude_native_bridge.ClaudePromptTimeout(
                "Claude Code terminal did not become ready within 9.0s. "
                "The message was not delivered." + _PASSWORD_PANE_TAIL
            ),
            "Claude Code's input box never appeared. It may still be starting, or waiting "
            "on a prompt such as a password. Check the terminal, then switch models again."
            + _PASSWORD_PANE_TAIL,
            id="launcher-password-prompt",
        ),
        pytest.param(
            "wait",
            claude_native_bridge.ClaudeSignInPending(
                "Claude Code is waiting for a sign-in in this session's terminal.",
                title="Claude Code can't start until you sign in to Databricks",
                remediation="Open the sign-in link and sign in.",
            ),
            "Claude Code can't start until you sign in to Databricks. "
            "Finish the sign-in in the terminal, then switch models again.",
            id="sign-in",
        ),
        pytest.param(
            "inject",
            claude_native_bridge.ClaudeUserPromptPending(
                "Answer the pending Claude question or permission request before "
                "changing settings."
            ),
            "Claude is waiting for an answer to a question or prompt. "
            "Answer it, then switch models again.",
            id="permission-prompt",
        ),
        pytest.param(
            "wait",
            claude_native_bridge.ClaudeTerminalDialog(
                "Claude Code is waiting for an answer in its terminal (Trust this folder?), "
                "so the message was not delivered." + _PASSWORD_PANE_TAIL
            ),
            "Claude Code's terminal is showing a prompt or dialog. Open the terminal, "
            "answer or dismiss it, then switch models again." + _PASSWORD_PANE_TAIL,
            id="dialog",
        ),
        pytest.param(
            "wait",
            claude_native_bridge.ClaudeTerminalExited(
                "The Claude Code terminal has exited (status 1)." + _PASSWORD_PANE_TAIL,
                exit_status="1",
            ),
            "The Claude Code terminal has exited. Relaunch it, then switch models again."
            + _PASSWORD_PANE_TAIL,
            id="exited",
        ),
    ],
)
async def test_events_model_change_names_the_step_a_blocked_terminal_needs(
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
    error: Exception,
    expected_detail: str,
) -> None:
    """A switch refused by a terminal awaiting the person names what to do, not the log path."""

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, ready_timeout_s, timeout_s
        if stage == "wait":
            raise error

    def _inject(bridge_dir: Any, *, command: str, **_kwargs: Any) -> None:
        del bridge_dir, command
        raise error

    resp = await _post_model_change_through_a_boot(
        monkeypatch, wait=_wait, inject=_inject, status=lambda _bridge_dir: None
    )

    assert resp.status_code == 503, resp.text
    expected = {"error": "claude_native_model_failed", "detail": expected_detail}
    if isinstance(
        error,
        claude_native_bridge.ClaudeSignInPending
        | claude_native_bridge.ClaudeTerminalDialog
        | claude_native_bridge.ClaudeUserPromptPending,
    ):
        # Only a pane awaiting the person's answer is flagged; an exit or timeout is a failure.
        expected["waiting_on_person"] = True
    assert resp.json() == expected


@pytest.mark.asyncio
async def test_events_model_change_skips_the_dialog_check_once_its_budget_lapsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A boot that spends the whole budget ends the confirm window without driving the pane."""
    clock = _VirtualClock()
    monkeypatch.setattr(native_controls, "_CLAUDE_CONTROL_PROMPT_WAIT_S", 5.0)
    monkeypatch.setattr(native_controls, "_CLAUDE_CONTROL_BUDGET_S", 1.5)
    dialog_checks: list[str] = []

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, ready_timeout_s, timeout_s
        clock.sleep(1.6)

    def _dialog(_bridge_dir: Any, *, hint: str) -> bool:
        dialog_checks.append(hint)
        return False

    resp = await _post_model_change_through_a_boot(
        monkeypatch,
        wait=_wait,
        inject=lambda _bridge_dir, *, command, **_kwargs: None,
        status=lambda _bridge_dir: "claude-opus-4-6",
        clock=clock,
        dialog=_dialog,
    )

    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "claude_native_model_unconfirmed"
    assert dialog_checks == []


def test_claude_control_deadline_wait_returns_once_the_budget_lapses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``wait`` cannot block past the budget, so a blocked waiter sees the deadline too."""
    monkeypatch.setattr(native_controls, "_CLAUDE_CONTROL_BUDGET_S", 0.2)
    deadline = native_controls._ClaudeControlDeadline()

    started = time.monotonic()
    assert deadline.wait() is True
    assert deadline.wait(5.0) is True
    assert time.monotonic() - started < 2.0


def _tui_composer(draft: str = "") -> str:
    """A Claude input box holding ``draft``, framed the way the bridge locates it."""
    return (
        "──────────────────────────────\n"
        f"❯ {draft}\n"
        "──────────────────────────────\n"
        "  ? for shortcuts\n"
    )


_TUI_SWITCH_DIALOG = "  Switch model?\n  This will invalidate the prompt cache.\n"


class _SlowSwitchTui:
    """A Claude TUI that lags behind the keys it is sent, on a virtual clock.

    The typed command echoes ``draft_after_s`` after the paste, and the
    ``/model`` dialog opens ``dialog_after_s`` after the submit; ``None`` means
    that never happens. Once open, the dialog swallows every Enter, as a
    repainting TUI drops keys. ``sent`` logs each key with the virtual time it
    arrived at.
    """

    def __init__(
        self,
        clock: _VirtualClock,
        *,
        draft_after_s: float | None,
        dialog_after_s: float | None,
    ) -> None:
        self.sent: list[tuple[float, str]] = []
        self._clock = clock
        self._draft_after_s = draft_after_s
        self._dialog_after_s = dialog_after_s
        self._pasted_at: float | None = None
        self._submitted_at: float | None = None

    def run_tmux(self, _socket_path: str, *args: str) -> None:
        """Stand-in for ``_run_tmux``: log the key and track paste and submit."""
        # The real helper refuses a cancelled delivery before it reaches tmux.
        claude_native_bridge._check_injection_cancelled()
        now = self._clock.monotonic()
        self.sent.append((now, args[-1]))
        if "-l" in args:
            self._pasted_at = now
        elif args[-1] == "Enter" and self._submitted_at is None:
            self._submitted_at = now

    def capture_pane(
        self, _socket_path: str, _tmux_target: str, *, join_wrapped: bool = False
    ) -> str:
        """Stand-in for ``_capture_pane``: the pane as the lagging TUI shows it now."""
        del join_wrapped
        claude_native_bridge._check_injection_cancelled()
        now = self._clock.monotonic()
        if self._submitted_at is not None:
            dialog_open = (
                self._dialog_after_s is not None
                and now - self._submitted_at >= self._dialog_after_s
            )
            return _TUI_SWITCH_DIALOG if dialog_open else _tui_composer()
        echoed = (
            self._pasted_at is not None
            and self._draft_after_s is not None
            and now - self._pasted_at >= self._draft_after_s
        )
        return _tui_composer("/model claude-opus-4-7" if echoed else "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("draft_after_s", "dialog_after_s"),
    [(None, None), (3.0, 3.8)],
    ids=["submit-never-echoes", "confirm-enter-swallowed"],
)
async def test_events_model_change_sends_no_key_past_its_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    draft_after_s: float | None,
    dialog_after_s: float | None,
) -> None:
    """A slow submission or dialog cannot type into the terminal after the request failed.

    The boot takes the whole prompt wait, so what is left of the budget is less
    than the paste, dialog watch and confirm retries can spend. Each must stop
    at the request's deadline: a key sent after it would apply the model once
    the server has already rolled the pick back.
    """
    clock = _VirtualClock()
    started_at = clock.now
    budget_s = native_controls._CLAUDE_CONTROL_BUDGET_S
    tui = _SlowSwitchTui(clock, draft_after_s=draft_after_s, dialog_after_s=dialog_after_s)
    pane_dir = tmp_path / "bridge"
    pane_dir.mkdir()
    (pane_dir / "tmux.json").write_text(
        json.dumps({"socket_path": "/tmp/fake.sock", "tmux_target": "claude:0.0"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(claude_native_bridge, "time", clock)
    monkeypatch.setattr(claude_native_bridge, "_run_tmux", tui.run_tmux)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", tui.capture_pane)
    real_inject = claude_native_bridge.inject_slash_command

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, ready_timeout_s, timeout_s
        clock.sleep(native_controls._CLAUDE_CONTROL_PROMPT_WAIT_S)

    def _inject(bridge_dir: Any, **kwargs: Any) -> None:
        # The real injection, aimed at the fake pane's bridge directory.
        del bridge_dir
        real_inject(pane_dir, **kwargs)

    resp = await _post_model_change_through_a_boot(
        monkeypatch,
        wait=_wait,
        inject=_inject,
        status=lambda _bridge_dir: "claude-opus-4-6",
        clock=clock,
    )

    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "claude_native_model_failed"
    keys = [key for _, key in tui.sent]
    clear_composer = "\x1b[107;5u" * 2 + "\x1b[117;5u" * 2
    assert keys[:4] == ["Space", clear_composer, "/model claude-opus-4-7", "Enter"], keys
    late = [
        (round(at - started_at, 2), key) for at, key in tui.sent if at >= started_at + budget_s
    ]
    assert late == [], f"keys reached the terminal after the {budget_s}s budget: {late}"
    assert (
        clock.now - started_at <= budget_s + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S * 2
    )


@pytest.mark.asyncio
async def test_events_model_change_keeps_a_switch_that_landed_before_its_budget_lapsed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow recreation can spend the budget in the dialog watch after ``/model``.

    Claude applies the switch at once and opens no dialog, but the watch for one
    outlasts the request's budget and the injection is cancelled. The statusLine
    already shows the pick, so the reply is success, not a rollback.
    """
    clock = _VirtualClock()
    submitted = False

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, ready_timeout_s, timeout_s
        clock.sleep(native_controls._CLAUDE_CONTROL_PROMPT_WAIT_S)

    def _inject(bridge_dir: Any, **kwargs: Any) -> None:
        nonlocal submitted
        del bridge_dir, kwargs
        submitted = True
        clock.sleep(native_controls._CLAUDE_CONTROL_BUDGET_S)
        raise claude_native_bridge.ClaudeInjectionCancelled("budget lapsed in the dialog watch")

    resp = await _post_model_change_through_a_boot(
        monkeypatch,
        wait=_wait,
        inject=_inject,
        status=lambda _bridge_dir: "claude-opus-4-7" if submitted else "claude-opus-4-6",
        clock=clock,
    )

    assert resp.status_code == 204, resp.text


@pytest.mark.asyncio
async def test_events_model_change_fails_and_logs_when_the_prompt_never_renders(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A terminal still booting when the wait lapses fails before anything is typed."""
    typed: list[str] = []
    status_reads: list[str] = []

    def _wait(bridge_dir: Any, *, ready_timeout_s: float, timeout_s: float = 1.0) -> None:
        del bridge_dir, ready_timeout_s, timeout_s
        raise claude_native_bridge.ClaudePromptTimeout(
            "Claude Code terminal did not become ready within 9.0s"
        )

    def _status(bridge_dir: Any) -> str | None:
        del bridge_dir
        status_reads.append("read")
        return None

    with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
        resp = await _post_model_change_through_a_boot(
            monkeypatch,
            wait=_wait,
            inject=lambda _bridge_dir, *, command, **_kwargs: typed.append(command),
            status=_status,
        )

    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "claude_native_model_failed"
    assert typed == []
    assert status_reads == []
    (waited,) = _prompt_wait_events(caplog)
    assert waited.attributes["timed_out"] is True
    assert waited.attributes["error_type"] == "ClaudePromptTimeout"
    assert waited.attributes["budget_ms"] == round(
        native_controls._CLAUDE_CONTROL_PROMPT_WAIT_S * 1000
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [{"type": "effort_change", "effort": "high"}, {"type": "compact"}],
    ids=["effort_change", "compact"],
)
async def test_events_settings_controls_cap_their_prompt_wait(
    monkeypatch: pytest.MonkeyPatch,
    event: dict[str, Any],
) -> None:
    """Effort and compact stop waiting for a booting prompt inside the server's budget.

    Uncapped, a live-but-booting pane earns the slow-boot extension (up to
    180s), far past the ~20s the server waits for these controls. The whole
    injection also stops sending keys once that budget is spent, so a slow
    submit or dialog cannot apply the control after the server reported it failed.
    """
    caps: list[float | None] = []
    key_deadlines: list[float | None] = []

    def _fake_inject(
        bridge_dir: Any, *, command: str, ready_timeout_s: float | None = None, **_kwargs: Any
    ) -> None:
        del bridge_dir, command
        caps.append(ready_timeout_s)
        key_deadlines.append(_injection_deadline())

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": _BOOT_SESSION_ID, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(f"/v1/sessions/{_BOOT_SESSION_ID}/events", json=event)

    assert resp.status_code in (200, 204), resp.text
    assert caps == [pytest.approx(native_controls._CLAUDE_CONTROL_PROMPT_WAIT_S)]
    (key_deadline,) = key_deadlines
    assert key_deadline is not None
    assert key_deadline - time.monotonic() == pytest.approx(
        native_controls._CLAUDE_CONTROL_BUDGET_S, abs=5.0
    )


@pytest.mark.asyncio
async def test_events_model_change_stays_queued_when_the_turn_settles_mid_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A switch typed into a busy pane is queued even if the turn ends before the deadline.

    Claude applies the queued ``/model`` after the turn settles, which can land after
    the confirmation window. An idle pane at the last poll is not a refusal.
    """
    resp = await _post_model_change_with_status_sequence(
        monkeypatch,
        ["claude-opus-4-6"],
        pane_status="running",
        pane_idle_after_polls=2,
    )
    assert resp.status_code == 204, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pins", "picker_values", "picked", "expected_command"),
    [
        # The reported bug: a gateway config pins the three families but not
        # fable; picking the probed ``fable`` row injected ``/model opus`` —
        # the resolver swapped the alias for the provider default and the
        # vocabulary re-spelled that as its pinned alias.
        pytest.param(
            {
                "ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-5",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "databricks-claude-sonnet-5",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "databricks-claude-haiku-4-5",
            },
            [],
            "fable",
            "/model fable",
            id="gateway-unpinned-family-is-never-swapped-for-the-default",
        ),
        # Bracket aliases are the harness's own /model vocabulary. On a
        # pinned env the old vocabulary had no spelling for them (503);
        pytest.param(
            {
                "ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "databricks-claude-sonnet-5",
            },
            [],
            "sonnet[1m]",
            "/model sonnet[1m]",
            id="pinned-bracket-alias-passes-through",
        ),
        # on a bare login it stepped down to the family alias, silently
        # dropping the 1M-context marker.
        pytest.param(
            {},
            [],
            "sonnet[1m]",
            "/model sonnet[1m]",
            id="bare-login-bracket-alias-keeps-its-context-marker",
        ),
        # Managed picker ids can name models outside Claude's family aliases.
        pytest.param(
            {
                "ANTHROPIC_BASE_URL": "https://example.databricks.com/ai-gateway/anthropic",
                "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8[1m]",
                "ANTHROPIC_DEFAULT_SONNET_MODEL": "system.ai.claude-sonnet-4-6[1m]",
                "ANTHROPIC_DEFAULT_HAIKU_MODEL": "system.ai.claude-haiku-4-5",
            },
            ["system.ai.claude-opus-4-8[1m]", "system.ai.glm-5-3"],
            "system.ai.glm-5-3",
            "/model system.ai.glm-5-3",
            id="managed-picker-row-of-no-claude-family-is-typed-as-itself",
        ),
    ],
)
async def test_events_model_change_applies_the_picked_alias_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    pins: dict[str, str],
    picker_values: list[str],
    picked: str,
    expected_command: str,
) -> None:
    """
    A picker alias reaches the pane as itself, never as another model.

    The harness enumerated these aliases itself (they are its ``/model``
    vocabulary), so the injected command must carry the pick verbatim and
    leave resolution to Claude — anything else switches the pane to a
    model the user did not choose.
    """
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig

    captured: list[str] = []

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        ready_timeout_s: float | None = None,
    ) -> None:
        """Record the injected command without touching tmux."""
        del bridge_dir, timeout_s, auto_confirm, confirm_hint, ready_timeout_s
        captured.append(command)

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)
    monkeypatch.setattr(claude_native_bridge, "read_model_env", lambda _bridge_dir: dict(pins))
    monkeypatch.setattr(
        claude_native_bridge,
        "read_model_picker_values",
        lambda _bridge_dir: list(picker_values),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main._CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ()
    )
    config = (
        ClaudeNativeUcodeConfig(env=dict(pins), model=pins.get("ANTHROPIC_DEFAULT_OPUS_MODEL"))
        if pins
        else None
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.resolve_native_claude_config",
        lambda *, spec: config,
    )

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)
    conv_id = uuid.uuid4().hex

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": conv_id, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            f"/v1/sessions/{conv_id}/events",
            json={"type": "model_change", "model": picked},
        )

    assert resp.status_code == 204, (
        f"model_change for {picked!r} must apply; got {resp.status_code}: {resp.text}"
    )
    assert captured == [expected_command], (
        f"picking {picked!r} must inject {expected_command!r}; injecting anything else "
        f"switches the pane to a model the user did not choose (got {captured!r})"
    )


@pytest.mark.asyncio
async def test_events_model_change_rejects_a_model_the_picker_cannot_spell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A model outside the pane's ``/model`` vocabulary fails loud, typing nothing.

    Typing a bare catalog id the picker has no row for leaves the pane on its
    old model while the handler reports success, so the session's recorded
    model diverges from the one it is running.
    """

    captured: list[Any] = []

    def _fake_inject(bridge_dir: Any, **kwargs: Any) -> None:
        """Record any injection so the assertion can prove none happened."""
        captured.append((bridge_dir, kwargs))

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)
    # Every alias is pinned to something else, so the routed id maps to nothing
    # ``/model`` accepts.
    monkeypatch.setattr(
        claude_native_bridge,
        "read_model_env",
        lambda _bridge_dir: {"ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-5"},
    )

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "57c7c1acc5eeec3978c5e62043da51a5",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        resp = await client.post(
            "/v1/sessions/57c7c1acc5eeec3978c5e62043da51a5/events",
            json={"type": "model_change", "model": "databricks-claude-opus-4-8"},
        )

    assert resp.status_code == 503, resp.text
    assert resp.json()["error"] == "claude_native_model_unsupported"
    assert captured == []


@pytest.mark.asyncio
async def test_events_model_change_on_kiro_session_types_slash_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` ``{"type":"model_change","model":"claude-haiku-4.5"}`` on a
    kiro-native session drives ``inject_model_command`` (which types
    ``/model claude-haiku-4.5`` into the live kiro TUI).

    Pins that the runner dispatch routes model_change to the kiro handler.
    Mirrors ``test_events_model_change_on_native_session_types_slash_command``.
    """
    from omnigent.runner.app import _session_event_queues_ref

    captured: list[Any] = []

    def _fake_inject(bridge_dir: Any, *, model: str, timeout_s: float) -> None:
        """Record the call and return without touching tmux."""
        captured.append((bridge_dir, model, timeout_s))

    monkeypatch.setattr(kiro_native_bridge, "inject_model_command", _fake_inject)

    native_spec = _harness_spec("kiro-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "b07013b8f257ae8e087e343a0d7008a3",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text
        # Drain kiro auto-create events so nothing below trips on them.
        _drain_session_event_queue(
            _session_event_queues_ref.get("b07013b8f257ae8e087e343a0d7008a3")
        )

        resp = await client.post(
            "/v1/sessions/b07013b8f257ae8e087e343a0d7008a3/events",
            json={"type": "model_change", "model": "claude-haiku-4.5"},
        )

    assert resp.status_code == 204, (
        f"Kiro model_change must return 204 from /events; got {resp.status_code}: {resp.text}"
    )
    assert len(captured) == 1, (
        f"Expected one inject_model_command call from kiro model_change, got {len(captured)}."
    )
    _bridge_dir, model, timeout_s = captured[0]
    assert model == "claude-haiku-4.5"
    assert timeout_s == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model_value",
    # Claude Code has no slash form for "use spawn default", so
    # ``None`` (clear) must skip injection. Empty / whitespace-only
    # strings must also skip — typing ``/model `` with nothing after
    # would land as a TUI error.
    [None, "", "   "],
)
async def test_events_model_change_on_native_session_skips_inject_for_empty_or_null(
    monkeypatch: pytest.MonkeyPatch,
    model_value: str | None,
) -> None:
    """
    Null / empty / whitespace-only model values 204 without typing.

    Pins that the empty-value validation lives in the runner native
    handler, not in the Omnigent server.
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
    ) -> None:
        """Fail the test if the runner reaches inject for an empty value."""
        del bridge_dir, command, timeout_s
        raise AssertionError(
            f"inject_slash_command must not be called for model={model_value!r}; "
            f"the native handler should skip empty / null values."
        )

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "5aaed5c8eac5f60a5030e6e830602018",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/5aaed5c8eac5f60a5030e6e830602018/events",
            json={"type": "model_change", "model": model_value},
        )

    assert resp.status_code == 204, (
        f"Native model_change with empty / null value must return "
        f"204 (no-op); got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_events_model_change_on_native_session_returns_503_when_bridge_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Bridge-not-ready RuntimeError surfaces as 503 from /events.

    Sister to the happy-path test. Pins that the failure mode of the
    native model dispatch (tmux pane gone / bridge dir not yet
    advertised) returns 503 with the same error code shape the
    legacy ``/claude-native-model`` route used. Omnigent server's PATCH
    swallows this 503 and still returns 200 with the persisted
    value — the next spawn applies the new model via ``--model``.
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
        ready_timeout_s: float | None = None,
    ) -> None:
        """Simulate the bridge-not-ready path."""
        del bridge_dir, command, timeout_s
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    native_spec = _harness_spec("claude-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "75db03d3ecf58400bd53ce0326f49c4d",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/75db03d3ecf58400bd53ce0326f49c4d/events",
            json={"type": "model_change", "model": "claude-opus-4-7"},
        )

    assert resp.status_code == 503, (
        f"Native model_change with inject failure must return 503; "
        f"got {resp.status_code}: {resp.text}"
    )
    body = resp.json()
    assert body.get("error") == "claude_native_model_failed", (
        f"503 body must carry the bridge-failure error code; got {body!r}"
    )


@pytest.mark.asyncio
async def test_events_model_change_on_non_native_session_is_204_noop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Non-native sessions accept model_change and 204 without side effects.

    In-process harnesses re-read the persisted ``model_override`` on
    each turn (or via the per-event override). Omnigent server is harness-
    agnostic and POSTs model_change for every PATCH, so the runner
    must accept the event with a 204 — never reach the slash-command
    injector.
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        command: str,
        timeout_s: float,
        auto_confirm: bool = False,
        confirm_hint: str | None = None,
    ) -> None:
        """Fail the test if a non-native session reaches the injector."""
        del bridge_dir, command, timeout_s
        raise AssertionError(
            "inject_slash_command must never be called for non-native "
            "sessions — model_change is a no-op for in-process harnesses."
        )

    monkeypatch.setattr(claude_native_bridge, "inject_slash_command", _fake_inject)

    # Default harness (in-process LLM loop), NOT claude-native.
    default_spec = AgentSpec(
        spec_version=1,
        name="t",
        executor=ExecutorSpec(type="omnigent", config={}),
    )

    app, _ = await _build_app_for_spec(default_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "3bd7b988ac7f00912b39823dbb0c6956",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/3bd7b988ac7f00912b39823dbb0c6956/events",
            json={"type": "model_change", "model": "claude-opus-4-7"},
        )

    assert resp.status_code == 204, (
        f"Non-native model_change must return 204 no-op; got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_events_model_change_on_cursor_native_session_types_slash_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    POST ``/events`` with ``model_change`` on a cursor-native session
    drives cursor-agent's ``/model`` picker via ``inject_model_command``.

    Cursor analog of the claude-native happy-path test: the runner
    dispatch must route cursor-native model_change to its TUI handler
    (not the claude slash injector and not a 204 no-op) and pass the
    model id straight through.
    """

    captured: list[tuple[Any, str, str | None, float]] = []

    def _fake_inject(
        bridge_dir: Any,
        *,
        model: str,
        expected_display_name: str | None,
        timeout_s: float,
    ) -> None:
        """Record the call and return without touching tmux."""
        captured.append((bridge_dir, model, expected_display_name, timeout_s))

    monkeypatch.setattr(cursor_native_bridge, "inject_model_command", _fake_inject)

    native_spec = _harness_spec("cursor-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "c42dbcb16fd3a87ee8f5d1fe4cabfdf8",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/c42dbcb16fd3a87ee8f5d1fe4cabfdf8/events",
            json={"type": "model_change", "model": "gpt-5.2"},
        )

    assert resp.status_code == 204, (
        f"cursor-native model_change must return 204 from /events; "
        f"got {resp.status_code}: {resp.text}"
    )
    assert len(captured) == 1, f"Expected one inject_model_command call, got {len(captured)}."
    _bridge_dir, model, expected_display_name, timeout_s = captured[0]
    assert model == "gpt-5.2", f"Expected the model id passed through, got {model!r}."
    assert expected_display_name is None
    assert timeout_s == 1.0


@pytest.mark.asyncio
@pytest.mark.parametrize("model_value", [None, "", "   "])
async def test_events_model_change_on_cursor_native_session_skips_inject_for_empty(
    monkeypatch: pytest.MonkeyPatch,
    model_value: str | None,
) -> None:
    """
    Null / empty / whitespace-only model values 204 without driving the picker.

    cursor-agent has no slash form for "use the spawn default", so a
    clear only takes effect on the next spawn — mirrors the claude-native
    skip test.
    """

    def _fake_inject(bridge_dir: Any, *, model: str, timeout_s: float) -> None:
        """Fail the test if the runner reaches inject for an empty value."""
        del bridge_dir, timeout_s
        raise AssertionError(f"inject_model_command must not be called for model={model_value!r}.")

    monkeypatch.setattr(cursor_native_bridge, "inject_model_command", _fake_inject)

    native_spec = _harness_spec("cursor-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "1f86fc567a3d953efdbbc6409ca286e3",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/1f86fc567a3d953efdbbc6409ca286e3/events",
            json={"type": "model_change", "model": model_value},
        )

    assert resp.status_code == 204, (
        f"cursor-native model_change with empty / null value must return "
        f"204 (no-op); got {resp.status_code}: {resp.text}"
    )


@pytest.mark.asyncio
async def test_events_model_change_on_cursor_native_session_returns_503_when_not_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Bridge-not-ready RuntimeError surfaces as 503 from /events.

    Cursor analog of the claude-native 503 test: a missing tmux target
    (pane not attached yet) returns 503 with the cursor-specific error
    code; Omnigent server swallows it and the next spawn applies ``--model``.
    """

    def _fake_inject(
        bridge_dir: Any,
        *,
        model: str,
        expected_display_name: str | None,
        timeout_s: float,
    ) -> None:
        """Simulate the bridge-not-ready path."""
        del bridge_dir, model, expected_display_name, timeout_s
        raise RuntimeError("tmux target is not advertised")

    monkeypatch.setattr(cursor_native_bridge, "inject_model_command", _fake_inject)

    native_spec = _harness_spec("cursor-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "ccf1b995c37a1ae8339d408fb227dff5",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/ccf1b995c37a1ae8339d408fb227dff5/events",
            json={"type": "model_change", "model": "gpt-5.2"},
        )

    assert resp.status_code == 503, (
        f"cursor-native model_change with inject failure must return 503; "
        f"got {resp.status_code}: {resp.text}"
    )
    body = resp.json()
    assert body.get("error") == "cursor_native_model_failed", (
        f"503 body must carry the cursor bridge-failure error code; got {body!r}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("effort_value", ["high", None, ""])
async def test_events_effort_change_on_cursor_native_session_is_disabled_noop(
    effort_value: str | None,
) -> None:
    """
    cursor-native effort switching is intentionally dropped (for now): a model
    switch resets cursor's per-model effort to that model's default, so a web
    effort would silently diverge from the TUI. The dispatch must 204 for ANY
    effort value (cursor-native is excluded from the effort_change gate, and the
    effort injector no longer exists).
    """

    native_spec = _harness_spec("cursor-native")

    app, _ = await _build_app_for_spec(native_spec)

    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={
                "session_id": "6d57cf20b7c9680bd7bfe465b4b666d5",
                "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb",
            },
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            "/v1/sessions/6d57cf20b7c9680bd7bfe465b4b666d5/events",
            json={"type": "effort_change", "effort": effort_value},
        )

    assert resp.status_code == 204, (
        f"cursor-native effort_change must 204 (disabled); got {resp.status_code}: {resp.text}"
    )


def _body_input_blocks(node: Any) -> list[str]:
    """Collect every ``input_text`` block's text under *node*, recursively."""
    out: list[str] = []

    def _walk(n: Any) -> None:
        if isinstance(n, dict):
            if n.get("type") == "input_text" and isinstance(n.get("text"), str):
                out.append(n["text"])
            _walk(n.get("content"))
        elif isinstance(n, list):
            for item in n:
                _walk(item)

    _walk(node)
    return out


def _body_carries_text(body: dict[str, Any], needle: str) -> bool:
    """Return whether *needle* appears in any ``input_text`` block of *body*.

    The runner forwards history as nested ``message`` items, so the
    ``input_text`` block carrying the text can sit one or more levels deep
    inside ``content`` lists; walk them recursively.

    :param body: A harness request body (from ``posted_bodies``).
    :param needle: Substring to search for in ``input_text`` blocks.
    :returns: ``True`` if any ``input_text`` block contains *needle*.
    """

    def _walk(node: Any) -> bool:
        if isinstance(node, dict):
            if node.get("type") == "input_text" and needle in (node.get("text") or ""):
                return True
            return _walk(node.get("content"))
        if isinstance(node, list):
            return any(_walk(child) for child in node)
        return False

    return _walk(body.get("content"))


@pytest.mark.asyncio
async def test_events_compact_on_claude_sdk_session_dispatches_compact_turn() -> None:
    """
    POST ``/events`` with ``{"type":"compact"}`` on a claude-sdk session
    dispatches a ``/compact`` turn to the harness and returns 200.

    The Claude SDK owns its own context window in the harness subprocess;
    the only effective way to compact it is to send the literal ``/compact``
    slash command to the live client, which triggers native compaction (the
    same PreCompact path the auto-compact machinery already handles and whose
    ``response.compaction.completed`` the executor already emits). The runner
    turns the compact control into a resumed ``/compact`` turn and forwards it
    to the harness like any user message.

    The 200 (not 204) is load-bearing: the Omnigent server reads it to know
    the harness handled the control and skips its own (transcript-only,
    ineffective for SDK) compaction. A regression returning 204 would make
    the server surface a 400 "not available for this session type" error.
    """
    sse_frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    hc = _ScriptedHarnessClient(sse_frames)
    pm = _FakeProcessManager(hc)

    sdk_spec = _harness_spec("claude-sdk")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the claude-sdk spec for any agent_id."""
        del agent_id, session_id
        return sdk_spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    sid = "b1d0f6a2c3e14f5a9b8c7d6e5f403122"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        resp = await client.post(
            f"/v1/sessions/{sid}/events",
            json={"type": "compact"},
        )

        # The turn runs in the background; wait for it to forward the
        # synthesized /compact message to the harness.
        for _ in range(100):
            if hc.posted_bodies:
                break
            await asyncio.sleep(0.02)

    # 200 = handled by the harness (server skips its own compaction).
    # 204 would make the server return 400 "not available for this
    # session type" — the regression this pins against.
    assert resp.status_code == 200, (
        f"claude-sdk compact must return 200 (handled) from /events; "
        f"got {resp.status_code}: {resp.text}"
    )
    # Exactly one forwarded turn. 0 = compact didn't dispatch; 2+ = it
    # dispatched more than a single compact turn.
    assert len(hc.posted_bodies) == 1, (
        f"Expected exactly one forwarded turn from claude-sdk compact, "
        f"got {len(hc.posted_bodies)}: {hc.posted_bodies}"
    )
    # Body contract: the literal ``/compact`` is what the Claude CLI
    # interprets as the slash command that runs native compaction. Plain
    # prompt text (missing slash) would land as a normal chat turn instead.
    assert _body_carries_text(hc.posted_bodies[0], "/compact"), (
        f"The forwarded turn must carry the literal '/compact' slash command "
        f"so the SDK runs native compaction; got {hc.posted_bodies[0]}"
    )


@pytest.mark.asyncio
async def test_events_compact_on_claude_sdk_buffers_behind_active_turn() -> None:
    """
    Compact on a busy claude-sdk session buffers ``/compact`` for the next
    turn instead of starting a second concurrent one.

    The harness holds a single live client per conversation, so a ``/compact``
    issued while a turn is in flight must not race it. The runner buffers the
    synthesized ``/compact`` message; the normal continuation drain runs it
    once the active turn ends. It still returns 200 (handled) so the server
    skips its own compaction.
    """
    hc = _ScriptedHarnessClient([])
    pm = _FakeProcessManager(hc)

    sdk_spec = _harness_spec("claude-sdk")
    sdk_spec.executor.model = "claude-test"

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        """Return the claude-sdk spec for any agent_id."""
        del agent_id, session_id
        return sdk_spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    sid = "c2e1a7b3d4f05a6b8c9d0e1f20314233"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        # Simulate an in-flight turn holding the slot (a non-Task sentinel so
        # nothing tries to await/cancel it during teardown).
        active_turns = app.state.active_turns
        sentinel = object()
        active_turns[sid] = sentinel

        resp = await client.post(
            f"/v1/sessions/{sid}/events",
            json={"type": "compact"},
        )

    # 200 = handled (buffered for the next turn); the server skips its own
    # compaction just as it would for an immediately-dispatched compact.
    assert resp.status_code == 200, (
        f"claude-sdk compact on a busy session must still return 200; "
        f"got {resp.status_code}: {resp.text}"
    )
    # The active slot must be untouched — no second turn was started.
    assert app.state.active_turns.get(sid) is sentinel, (
        "compact must not start a second turn while one is in flight; the "
        "active-turn slot was replaced."
    )
    # The /compact message was buffered for the continuation drain.
    buffered = app.state.session_message_buffers.get(sid) or []
    assert len(buffered) == 1, f"Expected exactly one buffered /compact message, got {buffered!r}."
    assert _body_carries_text(buffered[0], "/compact"), (
        f"Buffered message must carry the literal '/compact'; got {buffered[0]!r}."
    )
    # Nothing was forwarded to the harness yet — it runs after the active turn.
    assert hc.posted_bodies == [], (
        f"Buffered compact must not forward to the harness immediately; got {hc.posted_bodies!r}."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", ["active_turn", "buffered_message", "ingesting", None])
async def test_events_clear_on_claude_sdk_releases_the_idle_client(
    busy: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A server-coordinated ``clear`` drops an idle claude-sdk session's client and history.

    The server continues the work in a fresh session, so the old session's
    SDK client must not keep the old context warm. A turn in flight, or a
    message waiting for one, refuses with 409 and leaves everything intact.
    A clear that arrives while a message is still being ingested waits for
    it, then sees the turn it started.
    """
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _session_histories_ref

    app, pm = await _build_app_for_spec(_harness_spec("claude-sdk"))
    ingest_held, release_ingest = asyncio.Event(), asyncio.Event()
    finish_turn = asyncio.Event()
    if busy == "ingesting":
        resolve_content = runner_app._resolve_forwarded_message_content

        async def held_ingest(*args: Any, **kwargs: Any) -> Any:
            ingest_held.set()
            await release_ingest.wait()
            return await resolve_content(*args, **kwargs)

        monkeypatch.setattr(runner_app, "_resolve_forwarded_message_content", held_ingest)
        stream = pm._client.stream

        def held_stream(*args: Any, **kwargs: Any) -> Any:
            opened = stream(*args, **kwargs)

            class _HeldTurn:
                status_code = 200

                async def __aenter__(self) -> Any:
                    await finish_turn.wait()
                    return await opened.__aenter__()

                async def __aexit__(self, *exc: Any) -> None:
                    await opened.__aexit__(*exc)

            return _HeldTurn()

        monkeypatch.setattr(pm._client, "stream", held_stream)
    sid = "d3f2b8c4e5a16b7c9d0e1f2a31425344"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        history = [{"type": "message", "role": "user", "content": "earlier"}]
        _session_histories_ref[sid] = history
        if busy == "active_turn":
            app.state.active_turns[sid] = object()
        elif busy == "buffered_message":
            app.state.session_message_buffers[sid] = [{"type": "message"}]
        message = None
        if busy == "ingesting":
            message = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{sid}/events",
                    json={
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "next"}],
                    },
                )
            )
            await asyncio.wait_for(ingest_held.wait(), timeout=5)

        clear = asyncio.create_task(
            client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "clear", "continue_in_new_session": True},
            )
        )
        if message is not None:
            # The clear queues behind the ingest instead of releasing under it.
            await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- non-event
            assert not clear.done() and pm.released == []
            release_ingest.set()
            assert (await asyncio.wait_for(message, timeout=5)).status_code < 300
        resp = await asyncio.wait_for(clear, timeout=5)
        finish_turn.set()
        turn = app.state.active_turns.get(sid) if message is not None else None
        if turn is not None:
            await asyncio.wait_for(asyncio.shield(turn), timeout=5)

    try:
        if busy is None:
            assert resp.status_code == 200, resp.text
            assert sid in pm.released
            assert sid not in _session_histories_ref
        else:
            assert resp.status_code == 409, resp.text
            assert resp.json()["error"] == "claude_sdk_clear_busy"
            assert sid not in pm.released
            assert _session_histories_ref.get(sid) is history
    finally:
        _session_histories_ref.pop(sid, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("queued_ahead", ["message", "held_ticket"])
async def test_cancelled_claude_sdk_clear_does_not_block_later_input(
    monkeypatch: pytest.MonkeyPatch, queued_ahead: str
) -> None:
    """A clear cancelled while queued behind an ingest leaves the gate usable.

    Tunnel teardown cancels in-flight requests. The cancelled clear's place in
    the ingest gate is given up once the message ahead of it finishes, so the
    next input for the session still runs. With an earlier ticket that is
    never served still ahead of it, the clear's retirement waits; deleting the
    session still ends it.
    """
    from omnigent.runner import app as runner_app

    gate: dict[str, Any] = {}
    build = runner_app.build_native_controls

    def keep_gate(**kwargs: Any) -> Any:
        gate["next_seq"] = kwargs["_ingest_next_seq"]
        return build(**kwargs)

    monkeypatch.setattr(runner_app, "build_native_controls", keep_gate)
    sdk_spec = _harness_spec("claude-sdk")
    sdk_spec.executor.model = "claude-test"
    app, pm = await _build_app_for_spec(sdk_spec)
    sid = "f5b4cad6e7f38d9e1f2a3b4c53647566"
    ingest_held, release_ingest = asyncio.Event(), asyncio.Event()
    resolve_content = runner_app._resolve_forwarded_message_content

    async def held_ingest(*args: Any, **kwargs: Any) -> Any:
        if not ingest_held.is_set():
            ingest_held.set()
            await release_ingest.wait()
        return await resolve_content(*args, **kwargs)

    monkeypatch.setattr(runner_app, "_resolve_forwarded_message_content", held_ingest)
    message = {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": "next"}],
    }
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        ahead = asyncio.create_task(client.post(f"/v1/sessions/{sid}/events", json=message))
        await asyncio.wait_for(ingest_held.wait(), timeout=5)
        held_ticket = queued_ahead == "held_ticket"
        if held_ticket:
            # An input between the message and the clear holds its place unserved.
            gate["next_seq"][sid] += 1
        clear = asyncio.create_task(
            client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "clear", "continue_in_new_session": True},
            )
        )
        for _ in range(20):  # Let the clear take its place in line.
            await asyncio.sleep(0)  # custom-lint: disable=sleep-then-assert -- queue it
        clear.cancel()
        with pytest.raises(asyncio.CancelledError):
            await clear
        release_ingest.set()
        assert (await asyncio.wait_for(ahead, timeout=5)).status_code < 300
        if held_ticket:
            retiring = [
                task for task in asyncio.all_tasks() if task.get_name() == f"retire-ingest-{sid}"
            ]
            assert retiring and not any(task.done() for task in retiring)
            deleted = await client.delete(f"/v1/sessions/{sid}")
            assert deleted.status_code == 200, deleted.text
            await asyncio.wait_for(asyncio.gather(*retiring), timeout=5)
            return
        turn = app.state.active_turns.get(sid)
        if turn is not None:
            await asyncio.wait_for(asyncio.shield(turn), timeout=5)

        later = await asyncio.wait_for(
            client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "clear", "continue_in_new_session": True},
            ),
            timeout=5,
        )
        followed = await asyncio.wait_for(
            client.post(
                f"/v1/sessions/{sid}/events",
                json={**message, "content": [{"type": "input_text", "text": "after the clear"}]},
            ),
            timeout=5,
        )
        turn = app.state.active_turns.get(sid)
        if turn is not None:
            await asyncio.wait_for(asyncio.shield(turn), timeout=5)

    assert later.status_code == 200, later.text
    assert sid in pm.released
    # A message after it still reaches the harness.
    assert followed.status_code < 300, followed.text
    assert any("after the clear" in json.dumps(body) for body in pm._client.posted_bodies)


@pytest.mark.asyncio
async def test_queued_claude_sdk_clear_ends_when_its_session_is_deleted_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A clear whose turn comes just as its session is deleted does not strand.

    Ordering: the input ahead finishes and passes the gate to the clear, then
    the session is deleted (dropping its gate) before the clear resumes. The
    clear must notice its gate is gone, answer, and not recreate the gate.
    """
    from omnigent.runner import app as runner_app

    gate: dict[str, Any] = {}
    build = runner_app.build_native_controls

    def keep_gate(**kwargs: Any) -> Any:
        gate.update(
            cond=kwargs["_ingest_cond"],
            next_seq=kwargs["_ingest_next_seq"],
            now_serving=kwargs["_ingest_now_serving"],
        )
        return build(**kwargs)

    monkeypatch.setattr(runner_app, "build_native_controls", keep_gate)
    sdk_spec = _harness_spec("claude-sdk")
    sdk_spec.executor.model = "claude-test"
    app, _pm = await _build_app_for_spec(sdk_spec)
    sid = "b7c6dce8f9a05b1c2d3e4f5a67584930"
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert created.status_code == 201, created.text
        # An input ahead holds ticket 0.
        gate["next_seq"][sid] = 1
        cond = gate["cond"].setdefault(sid, asyncio.Condition())
        clear = asyncio.create_task(
            client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "clear", "continue_in_new_session": True},
            )
        )
        for _ in range(20):  # Let the clear take ticket 1 and wait.
            await asyncio.sleep(0)  # custom-lint: disable=sleep-then-assert -- queue it
        assert gate["next_seq"][sid] == 2 and not clear.done()

        # The input ahead finishes and passes the gate to the clear ...
        async with cond:
            gate["now_serving"][sid] = 1
            cond.notify_all()
        # ... and, before the clear resumes, deletion drops the session's gate.
        gate["now_serving"].pop(sid, None)
        gate["next_seq"].pop(sid, None)
        gate["cond"].pop(sid, None)
        async with cond:
            cond.notify_all()

        answered = await asyncio.wait_for(clear, timeout=5)

    assert answered.status_code == 410, answered.text
    assert sid not in gate["now_serving"] and sid not in gate["next_seq"]
    assert sid not in gate["cond"]


@pytest.mark.asyncio
async def test_deleting_a_session_the_runner_never_set_up_is_harmless() -> None:
    """The server's rollback of an unconfirmed continuation can repeat its delete."""
    app, _pm = await _build_app_for_spec(_harness_spec("claude-sdk"))
    async with _runner_client(app) as client:
        responses = [
            await client.delete("/v1/sessions/a6b5cbd7e8f49a0b1c2d3e4f56473829") for _ in range(2)
        ]
    assert [response.status_code for response in responses] == [200, 200]


@pytest.mark.asyncio
async def test_events_legacy_clear_on_claude_sdk_stays_unsupported() -> None:
    """
    An unmarked ``clear`` (an older server's) keeps claude-sdk's unsupported 204.

    An older server treats 200 as a completed clear without moving the work
    to a new session, so the next message would restore the old context.
    The runner must leave the client and history alone and answer 204.
    """
    from omnigent.runner.app import _session_histories_ref

    app, pm = await _build_app_for_spec(_harness_spec("claude-sdk"))
    sid = "e4a3c9d5f6b27c8d0e1f2a3b42536455"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        history = [{"type": "message", "role": "user", "content": "earlier"}]
        _session_histories_ref[sid] = history

        resp = await client.post(f"/v1/sessions/{sid}/events", json={"type": "clear"})

    try:
        assert resp.status_code == 204, resp.text
        assert sid not in pm.released
        assert _session_histories_ref.get(sid) is history
    finally:
        _session_histories_ref.pop(sid, None)


async def _accumulate_session_events(
    sid: str,
    *,
    until_types: set[str],
    timeout_s: float = 3.0,
) -> list[dict[str, Any]]:
    """Drain a session's event queue repeatedly until a terminal type appears.

    The compact turn runs in the background, so its events land on the queue
    over time. Accumulate across polls (the drain is destructive) and stop once
    any of ``until_types`` is seen or the timeout elapses.

    :param sid: Conversation id whose queue to drain.
    :param until_types: Event ``type`` values that end the wait.
    :param timeout_s: Upper bound on how long to poll.
    :returns: Every dict event seen, in arrival order.
    """
    from omnigent.runner.app import _session_event_queues_ref

    seen: list[dict[str, Any]] = []
    waited = 0.0
    while waited < timeout_s:
        seen.extend(_drain_session_event_queue(_session_event_queues_ref.get(sid)))
        if any(e.get("type") in until_types for e in seen):
            return seen
        await asyncio.sleep(0.02)
        waited += 0.02
    return seen


def _build_claude_sdk_compact_app(
    sse_frames: list[str],
    *,
    executor_model: str | None = None,
    harness: str = "claude-sdk",
) -> tuple[Any, _FakeProcessManager, _ScriptedHarnessClient]:
    """Wire a runner app whose *harness* turns stream *sse_frames*.

    :param sse_frames: The SSE frames the scripted harness relays for the
        dispatched ``/compact`` turn.
    :param executor_model: Explicit model for callers that must skip catalog
        discovery.
    :param harness: Harness of the single fixed agent spec.
    :returns: ``(app, process_manager, harness_client)``.
    """
    hc = _ScriptedHarnessClient(sse_frames)
    pm = _FakeProcessManager(hc)

    spec = _harness_spec(harness)
    spec.executor.model = executor_model

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    return app, pm, hc


def _sdk_turn_is_compact(harness: _ScriptedHarnessClient, index: int = -1) -> bool:
    """Whether a turn's own prompt (its newest input_text block) is /compact."""
    blocks = _body_input_blocks(json.loads(harness.posted_snapshots[index]))
    return bool(blocks) and blocks[-1] == "/compact"


def _sdk_turn_texts(harness: _ScriptedHarnessClient, index: int = -1) -> str:
    """Concatenate every input_text block of a harness POST snapshot."""
    return " ".join(_body_input_blocks(json.loads(harness.posted_snapshots[index])))


def _hold_sdk_model(monkeypatch: pytest.MonkeyPatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Hold every scripted harness stream until the returned release event.

    :returns: ``(model_started, release_model)`` — set when a stream enters,
        and gates it until set.
    """
    model_started, release_model = asyncio.Event(), asyncio.Event()
    stream = _ScriptedHarnessClient._StreamHandle.aiter_text

    async def held_model(handle: Any) -> Any:
        model_started.set()
        await release_model.wait()
        async for frame in stream(handle):
            yield frame

    monkeypatch.setattr(_ScriptedHarnessClient._StreamHandle, "aiter_text", held_model)
    return model_started, release_model


_SELF_COMPACT_TOOL_CALL = {
    "method": "tools/call",
    "params": {"name": "sys_session_compact", "arguments": {}},
}


@asynccontextmanager
async def _native_compact_session(
    monkeypatch: pytest.MonkeyPatch,
    *,
    harness: str = "claude-native",
    compact: Callable[[str], Coroutine[Any, Any, Any]] | None = None,
    clear: Callable[[str], Coroutine[Any, Any, Any]] | None = None,
    app_builder: Callable[[], Coroutine[Any, Any, tuple[Any, _FakeProcessManager]]] | None = None,
) -> AsyncIterator[tuple[Any, Any, str, list[str]]]:
    """Build a native app with a recording compact control and one idle session.

    :param harness: Harness name whose compact control the recording handler replaces.
    :param compact: Compact control to install; the default records and returns 200.
    :param clear: Optional clear control to install alongside.
    :param app_builder: Optional builder overriding the default spec-built app.
    :returns: ``(app, client, session_id, compacted)`` — the recorded calls.
    """
    from dataclasses import replace

    from fastapi.responses import Response

    from omnigent.runner import app as runner_app

    compacted: list[str] = []
    build_controls = runner_app.build_native_controls

    async def recording_compact(session_id: str) -> Response:
        compacted.append(session_id)
        return Response(status_code=200)

    def controls_with_compact(**kwargs: Any) -> native_controls.NativeControls:
        handler = compact if compact is not None else recording_compact
        replacements = {f"handle_{harness.replace('-', '_')}_compact": handler}
        if clear is not None:
            replacements[f"handle_{harness.replace('-', '_')}_clear"] = clear
        return replace(build_controls(**kwargs), **replacements)

    async def terminal_ready(*_args: Any, **_kwargs: Any) -> bool:
        return True

    monkeypatch.setattr(runner_app, "build_native_controls", controls_with_compact)
    monkeypatch.setattr(runner_app, "_launch_native_terminal", terminal_ready)
    monkeypatch.setattr(
        runner_app.NativeInterruptRunner,
        "interrupt",
        AsyncMock(return_value=Response(status_code=204)),
    )
    if app_builder is None:
        app, _pm = await _build_app_for_spec(_harness_spec(harness))
    else:
        app, _pm = await app_builder()
    async with _runner_client(app) as client:
        session_id = uuid.uuid4().hex
        created = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        app.state.session_resource_registry.note_external_session_status(session_id, "idle")
        app.state.native_pane_status[session_id] = "idle"
        try:
            yield app, client, session_id, compacted
        finally:
            app.state.session_compact_pending.discard(session_id)


@pytest.mark.asyncio
async def test_events_compact_on_claude_sdk_publishes_in_progress_up_front() -> None:
    """A claude-sdk `/compact` publishes `response.compaction.in_progress` at once.

    Native `/compact` shows a "Compacting conversation…" spinner immediately;
    the claude-sdk turn otherwise only surfaces the generic running status
    ("Working…") until the executor's own late `in_progress` (fired when the
    SDK PreCompact hook hits). Publishing up front gives the same instant
    feedback as the other harnesses.
    """
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    app, _pm, _hc = _build_claude_sdk_compact_app(frames)

    sid = "d3f0a1b2c3d4e5f60718293a4b5c6d7e"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        from omnigent.runner.app import _session_event_queues_ref as _queues

        _drain_session_event_queue(_queues.get(sid))

        resp = await client.post(f"/v1/sessions/{sid}/events", json={"type": "compact"})
        assert resp.status_code == 200, resp.text

        events = await _accumulate_session_events(
            sid, until_types={"response.compaction.in_progress"}
        )

    in_progress = [e for e in events if e.get("type") == "response.compaction.in_progress"]
    assert in_progress, (
        f"claude-sdk compact must publish response.compaction.in_progress up front so the "
        f"'Compacting conversation…' spinner shows immediately; got events {events!r}"
    )


@pytest.mark.asyncio
async def test_events_compact_on_claude_sdk_swallows_executor_duplicate_in_progress() -> None:
    """The executor's own `in_progress` is swallowed so the web shows one spinner.

    The runner publishes an up-front `in_progress`; the executor then emits its
    own when the PreCompact hook fires. Two spinners would leave one stranded
    (the web removes only a single `compaction_loading` on `completed`), so the
    relay must drop the executor's duplicate. On a real compaction (a
    `completed` arrives), no `failed` is published.
    """
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.compaction.in_progress"}),
        _sse(
            {
                "type": "response.compaction.completed",
                "summary": "compacted",
                "total_tokens": 1234,
                "compacted_messages": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "hi"}],
                    }
                ],
            }
        ),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    app, _pm, _hc = _build_claude_sdk_compact_app(frames)

    sid = "e4a1b2c3d4e5f60718293a4b5c6d7e8f"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        from omnigent.runner.app import _session_event_queues_ref as _queues

        _drain_session_event_queue(_queues.get(sid))

        resp = await client.post(f"/v1/sessions/{sid}/events", json={"type": "compact"})
        assert resp.status_code == 200, resp.text

        events = await _accumulate_session_events(
            sid, until_types={"response.compaction.completed"}
        )

    in_progress = [e for e in events if e.get("type") == "response.compaction.in_progress"]
    completed = [e for e in events if e.get("type") == "response.compaction.completed"]
    failed = [e for e in events if e.get("type") == "response.compaction.failed"]
    assert len(in_progress) == 1, (
        f"Exactly one in_progress must reach the web (up-front published, executor's "
        f"duplicate swallowed); got {len(in_progress)}: {events!r}"
    )
    assert len(completed) == 1, f"Expected the completed event to pass through; got {events!r}"
    assert failed == [], (
        f"No failed must be published when compaction actually completes; got {events!r}"
    )


@pytest.mark.asyncio
async def test_events_compact_on_claude_sdk_publishes_failed_when_no_compaction() -> None:
    """When the `/compact` turn ends with no compaction, publish `failed`.

    The up-front spinner is only cleared by `completed` (→ marker) or `failed`
    (→ removed). If the turn ends without the executor reporting a compaction
    (e.g. nothing to compact), the runner must publish `failed` so the spinner
    is not stranded.
    """
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    app, _pm, _hc = _build_claude_sdk_compact_app(frames)

    sid = "f5b2c3d4e5f60718293a4b5c6d7e8f90"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        from omnigent.runner.app import _session_event_queues_ref as _queues

        _drain_session_event_queue(_queues.get(sid))

        resp = await client.post(f"/v1/sessions/{sid}/events", json={"type": "compact"})
        assert resp.status_code == 200, resp.text

        events = await _accumulate_session_events(sid, until_types={"response.compaction.failed"})

    failed = [e for e in events if e.get("type") == "response.compaction.failed"]
    completed = [e for e in events if e.get("type") == "response.compaction.completed"]
    assert failed, (
        f"A compact turn that ends without a compaction must publish failed to clear the "
        f"stranded spinner; got {events!r}"
    )
    assert completed == [], f"No completed should appear when nothing compacted; got {events!r}"


@pytest.mark.asyncio
async def test_events_compact_on_claude_sdk_clears_flag_on_pre_stream_failure() -> None:
    """A `/compact` turn that fails before streaming still clears the spinner.

    The up-front `response.compaction.in_progress` and the in-progress flag are
    set before the turn task runs, but the loop that clears them runs only once
    streaming starts. A setup-phase failure (here: no live harness) ends the turn
    before that loop, so cleanup cannot live only inside the stream loop:
    `_on_proxy_stream_end` — reached on every turn-end path — must publish
    `failed` and discard the flag. Otherwise the spinner is stranded and the
    stale flag corrupts the NEXT turn's compaction signalling (a real
    `in_progress` is swallowed, or an unrelated turn emits a spurious `failed`).
    """

    class _FailingProcessManager(_FakeProcessManager):
        """Process manager that fails to hand out a client once armed."""

        def __init__(self, client: _ScriptedHarnessClient) -> None:
            super().__init__(client)
            self.fail_get_client = False

        async def get_client(
            self, conversation_id: str, harness: str, env: Any = None
        ) -> _ScriptedHarnessClient:
            if self.fail_get_client:
                raise RuntimeError("no live harness")
            return await super().get_client(conversation_id, harness, env)

    hc = _ScriptedHarnessClient([])
    pm = _FailingProcessManager(hc)
    sdk_spec = _harness_spec("claude-sdk")

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return sdk_spec

    app = create_runner_app(
        process_manager=pm,  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )

    sid = "a6c3d4e5f60718293a4b5c6d7e8f9012"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        from omnigent.runner.app import _session_event_queues_ref as _queues

        _drain_session_event_queue(_queues.get(sid))

        # Arm the setup-phase failure, then dispatch /compact. The handler still
        # returns 200 (the turn runs in the background); the failure lands inside
        # the turn task, before any streaming.
        pm.fail_get_client = True
        resp = await client.post(f"/v1/sessions/{sid}/events", json={"type": "compact"})
        assert resp.status_code == 200, resp.text

        events = await _accumulate_session_events(sid, until_types={"response.compaction.failed"})

    failed = [e for e in events if e.get("type") == "response.compaction.failed"]
    assert failed, (
        f"A /compact turn that fails during setup (before streaming) must still publish "
        f"failed to clear the up-front spinner; got {events!r}"
    )
    # The flag must not leak past the turn: a stale entry would swallow the next
    # turn's real in_progress or make an unrelated turn emit a spurious failed.
    assert sid not in app.state.sdk_compact_inprogress, (
        "the in-progress flag must be cleared on the setup-failure path; a leaked "
        "entry corrupts later compaction signalling for this conversation."
    )


@pytest.mark.asyncio
async def test_events_compact_on_claude_sdk_buffered_compact_dispatches_standalone() -> None:
    """A buffered /compact ahead of a follow-up message still dispatches on its own.

    The non-native continuation drain coalesces the whole buffer and dispatches
    only the last body. Left unguarded, a /compact buffered behind an active turn
    with a user message queued after it would be buried in history (never the
    turn prompt) and silently no-op — the runner already returned 200, so the
    server won't fall back. The drain must dispatch a buffered /compact as its
    own turn instead.
    """
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    app, _pm, hc = _build_claude_sdk_compact_app(frames)

    sid = "b7d4e5f60718293a4b5c6d7e8f901234"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text

        # Post-active-turn state: a /compact buffered first, then a follow-up
        # user message queued after it (the ordering that would bury /compact).
        app.state.session_message_buffers[sid] = [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "/compact"}],
                "conversation_id": sid,
            },
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "a follow-up message"}],
                "conversation_id": sid,
            },
        ]

        # Drain as the prior turn's continuation would, then wait for the turns
        # it dispatches to reach the harness.
        await app.state.check_and_start_next_turn(sid)

        for _ in range(200):
            if len(hc.posted_bodies) >= 2:
                break
            await asyncio.sleep(0.02)

    # The fix drains one at a time when a /compact is buffered, so /compact
    # dispatches as its OWN turn and the follow-up as a SECOND turn (the scripted
    # /compact turn completes immediately, kicking off the next drain) → two
    # dispatches. The buggy coalescing drain folds both into ONE turn (follow-up
    # as the prompt, /compact buried in history, never run as a slash command)
    # → a single dispatch. Assert on the count, not body content: the harness
    # fake captures the shared history list by reference, so a later append is
    # visible on an already-captured body.
    n = len(hc.posted_bodies)
    assert n == 2, (
        "a buffered /compact must dispatch as its own turn (two dispatches: /compact, then "
        f"the follow-up), not be coalesced into one; got {n} dispatch(es)"
    )
    assert _body_carries_text(hc.posted_bodies[0], "/compact"), (
        "the first dispatched turn must carry the /compact command"
    )


@pytest.mark.asyncio
async def test_events_compact_on_claude_sdk_buffered_compact_failed_fallback() -> None:
    """A buffered /compact that drains and ends with no compaction still clears the spinner.

    When a buffered /compact dispatches as its own turn, the executor can emit
    `response.compaction.in_progress` (the PreCompact hook) without a matching
    `response.compaction.completed` (e.g. the compaction-complete event resolves
    to None). The buffered path must set `_sdk_compact_inprogress` like the idle
    path so `_on_proxy_stream_end` publishes `response.compaction.failed` and the
    "Compacting…" spinner is not stranded — and so the relay swallows the
    executor's own in_progress, leaving exactly one spinner on the web.
    """
    frames = [
        _sse({"type": "response.created", "response": {"id": "resp_1"}}),
        _sse({"type": "response.compaction.in_progress"}),
        _sse({"type": "response.completed", "response": {"id": "resp_1"}}),
    ]
    app, _pm, _hc = _build_claude_sdk_compact_app(frames)

    sid = "c8e5f60718293a4b5c6d7e8f90123456"
    async with _runner_client(app) as client:
        create_resp = await client.post(
            "/v1/sessions",
            json={"session_id": sid, "agent_id": "880b5afda28ad55ff74cbeb9b5fc67fb"},
        )
        assert create_resp.status_code == 201, create_resp.text
        from omnigent.runner.app import _session_event_queues_ref as _queues

        _drain_session_event_queue(_queues.get(sid))

        # A /compact buffered behind an active turn drains as its own turn.
        app.state.session_message_buffers[sid] = [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "/compact"}],
                "conversation_id": sid,
            },
        ]
        await app.state.check_and_start_next_turn(sid)

        events = await _accumulate_session_events(sid, until_types={"response.compaction.failed"})

    failed = [e for e in events if e.get("type") == "response.compaction.failed"]
    in_progress = [e for e in events if e.get("type") == "response.compaction.in_progress"]
    completed = [e for e in events if e.get("type") == "response.compaction.completed"]
    assert failed, (
        "a buffered /compact that ends without a compaction must publish failed to clear the "
        "spinner (the busy path must set the in-progress flag like the idle path); "
        f"got types {[e.get('type') for e in events]}"
    )
    assert len(in_progress) == 1, (
        "exactly one in_progress must reach the web (up-front published, executor's duplicate "
        f"swallowed); got {len(in_progress)} from types {[e.get('type') for e in events]}"
    )
    assert completed == [], "no completed should appear when nothing compacted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "compact_status", "cancel_control", "settle_while_forwarding"),
    [
        ("claude-native", 200, None, False),
        ("codex-native", 200, None, False),
        ("claude-native", 503, None, False),
        ("claude-native", 200, "delete", False),
        ("codex-native", 200, "interrupt", False),
        ("codex-native", 200, "interrupt", True),
        ("claude-native", 200, "clear", False),
        ("codex-native", 200, "stop_session", False),
    ],
)
async def test_session_compact_tool_waits_for_native_turn_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    compact_status: int,
    cancel_control: str | None,
    settle_while_forwarding: bool,
) -> None:
    """A self-request survives prompt delivery and runs only after native idle.

    The settle loop waits for the pane, the registry and a forwarded turn slot
    before typing the control; cancelling the request keeps it from running.
    """
    from fastapi.responses import Response

    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _SESSION_COMPACT_POLL_INTERVAL_S
    from tests._helpers.polling import poll_until_async

    compacted: list[str] = []
    controls: list[str] = []
    forwarding, finish_forwarding = asyncio.Event(), asyncio.Event()
    control_task = None

    async def compact(session_id: str) -> Response:
        compacted.append(session_id)
        return Response(status_code=compact_status)

    async def clear(_session_id: str) -> Response:
        assert session_id not in app.state.session_compact_pending
        controls.append("clear")
        return Response(status_code=200)

    async def interrupt(_self: Any, _harness: str | None, _session_id: str) -> Response:
        assert session_id not in app.state.session_compact_pending
        controls.append("interrupt")
        forwarding.set()
        await finish_forwarding.wait()
        return Response(status_code=204)

    async def stop(_self: Any, _harness: str | None, _session_id: str) -> Response:
        assert session_id not in app.state.session_compact_pending
        controls.append("stop_session")
        forwarding.set()
        await finish_forwarding.wait()
        return Response(status_code=204)

    async with _native_compact_session(
        monkeypatch, harness=harness, compact=compact, clear=clear
    ) as (app, client, session_id, _recorded):
        # The held interrupt/stop handlers replace the fixture's default mock.
        monkeypatch.setattr(runner_app.NativeInterruptRunner, "interrupt", interrupt)
        monkeypatch.setattr(runner_app.NativeInterruptRunner, "stop", stop)
        registry = app.state.session_resource_registry
        turn_is_active = registry.session_turn_is_active

        def pending() -> bool:
            return session_id in app.state.session_compact_pending

        responses = [
            await client.post(
                f"/v1/sessions/{session_id}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            for _ in range(2)
        ]
        for response in responses:
            assert response.status_code == 200, response.text
            output = json.loads(response.json()["result"]["output"])
            assert output["status"] == "queued"
            assert output["session_id"] == session_id
        assert app.state.native_pane_status[session_id] == "running"
        assert turn_is_active(session_id)
        assert session_id not in app.state.active_turns
        assert compacted == []
        assert pending()

        # The settle loop waits for the pane, the registry AND a forwarded turn
        # slot; each leg alone keeps the request waiting.
        probe_s = _SESSION_COMPACT_POLL_INTERVAL_S * 3
        app.state.native_pane_status[session_id] = "idle"
        await asyncio.sleep(probe_s)
        assert pending()
        assert compacted == []
        app.state.native_pane_status[session_id] = "running"
        registry.note_external_session_status(session_id, "idle")
        await asyncio.sleep(probe_s)
        assert pending()
        assert compacted == []
        app.state.native_pane_status[session_id] = "idle"
        app.state.active_turns[session_id] = None
        await asyncio.sleep(probe_s)
        assert pending()
        assert compacted == []
        app.state.active_turns.pop(session_id, None)
        # Re-mark the session busy so the settle loop waits for the interrupt
        # to settle rather than firing mid-control.
        app.state.native_pane_status[session_id] = "running"
        registry.note_external_session_status(session_id, "running")

        if cancel_control is not None:
            if cancel_control == "delete":
                cancelled = await client.delete(f"/v1/sessions/{session_id}")
            elif cancel_control in {"interrupt", "stop_session"}:
                control_task = asyncio.create_task(
                    client.post(f"/v1/sessions/{session_id}/events", json={"type": cancel_control})
                )
                await asyncio.wait_for(forwarding.wait(), timeout=2)
                if settle_while_forwarding:
                    await client.post(
                        f"/v1/sessions/{session_id}/events",
                        json={"type": "external_session_status", "data": {"status": "idle"}},
                    )
                late = await client.post(
                    f"/v1/sessions/{session_id}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
                )
                assert json.loads(late.json()["result"]["output"])["error"] == (
                    "The current turn is being interrupted."
                )
                assert not pending()
                finish_forwarding.set()
                cancelled = await asyncio.wait_for(control_task, timeout=3)
            else:
                cancelled = await client.post(
                    f"/v1/sessions/{session_id}/events", json={"type": cancel_control}
                )
                assert controls == [cancel_control]
            expected_status = 204 if cancel_control in {"interrupt", "stop_session"} else 200
            assert cancelled.status_code == expected_status, cancelled.text
            assert not pending()
            assert compacted == []
            if cancel_control in {"interrupt", "stop_session"}:
                if not settle_while_forwarding:
                    after_stop = await client.post(
                        f"/v1/sessions/{session_id}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
                    )
                    assert json.loads(after_stop.json()["result"]["output"])["error"] == (
                        "The current turn is being interrupted."
                    )
                await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "external_session_status", "data": {"status": "idle"}},
                )
                assert not pending()
                assert compacted == []
                # A turn typed into the TUI has no runner message or turn slot.
                followed = await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "external_session_status", "data": {"status": "running"}},
                )
                assert followed.status_code == 204, followed.text
                accepted = await client.post(
                    f"/v1/sessions/{session_id}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
                )
                assert json.loads(accepted.json()["result"]["output"])["status"] == "queued"
                await client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={"type": "external_session_status", "data": {"status": "idle"}},
                )
                await poll_until_async(lambda: not pending())
                assert compacted == [session_id]
            return

        # Settle directly: the claude-native None row releases by state
        # changes instead of an events-route idle.
        if harness == "claude-native":
            app.state.native_pane_status[session_id] = "idle"
            registry.note_external_session_status(session_id, "idle")
        else:
            idle = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
            assert idle.status_code == 204, idle.text
        await poll_until_async(lambda: not pending())
        assert compacted == [session_id]
        if compact_status == 503:
            events = await _accumulate_session_events(
                session_id, until_types={"response.compaction.failed"}
            )
            assert any(event["type"] == "response.compaction.failed" for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("running_first", [True, False])
async def test_terminal_typed_turn_after_stop_can_request_compaction(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, running_first: bool
) -> None:
    """Idle and running edges from the status watcher reopen admission after Stop."""
    from fastapi.responses import Response

    from omnigent.runner import app as runner_app
    from tests._helpers.polling import poll_until_async

    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "claude-bridge")
    monkeypatch.setattr(claude_native_bridge, "post_tools_changed", lambda *_a, **_k: None)
    executors: list[Any] = []
    start_relay = claude_native_bridge.start_tool_relay

    def capture_relay(**kwargs: Any) -> Any:
        executors.append(kwargs["tool_executor"])
        return start_relay(**kwargs)

    class GuardProbe:
        """Stand in for policy evaluation and report the retained admission guard."""

        def __init__(self, *_args: Any, compaction_admission_guard: Any = None, **_kw: Any):
            self.guard = compaction_admission_guard

        async def call_tool(self, *_args: Any) -> str:
            return json.dumps({"origin_valid": self.guard is not None and self.guard()})

    monkeypatch.setattr(claude_native_bridge, "start_tool_relay", capture_relay)
    monkeypatch.setattr(runner_app, "ProxyMcpManager", GuardProbe)
    monkeypatch.setattr(runner_app, "_launch_native_terminal", AsyncMock(return_value=True))
    monkeypatch.setattr(
        runner_app.NativeInterruptRunner,
        "interrupt",
        AsyncMock(return_value=Response(status_code=204)),
    )
    app, _ = await _build_app_for_spec(_harness_spec("claude-native"))
    registry = app.state.session_resource_registry
    session_id = uuid.uuid4().hex

    def watcher_edge(status: str) -> None:
        # The status watcher claims the edge in the registry, then publishes it.
        registry._set_session_status_memo(session_id, status)
        registry._session_status_publisher(session_id, status, None)

    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        await poll_until_async(lambda: bool(executors))
        executor = executors[0]

        watcher_edge("running")
        assert await executor("sys_session_compact", {}) == {"origin_valid": True}
        # Stop returns before Claude's pane settles, so admission stays closed.
        stopped = await client.post(
            f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
        )
        assert stopped.status_code == 204, stopped.text
        assert await executor("sys_session_compact", {}) == {"origin_valid": False}

        # Claude fires no Stop hook on an interrupt: the settled idle comes from the watcher.
        watcher_edge("idle")
        for _ in range(3):
            await asyncio.sleep(0)
        # A turn typed into the terminal starts; its running edge also comes from the watcher.
        if running_first:
            watcher_edge("running")
        assert await executor("sys_session_compact", {}) == {"origin_valid": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["no queued messages", "two queued messages", "shutdown during turn"]
)
async def test_sdk_compaction_runs_after_the_requesting_turn(
    monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """A queued claude-sdk request runs as its own /compact turn once settled.

    The requesting turn is a real held scripted stream. Messages queued
    behind it still coalesce, and a shutdown during the turn withdraws the
    request without dispatching anything.
    """
    from omnigent.runner.app import _SESSION_COMPACT_POLL_INTERVAL_S
    from tests._helpers.polling import poll_until_async

    frames = [
        _sse({"type": "response.created", "response": {"id": "resp_compact"}}),
        _sse({"type": "response.compaction.in_progress"}),
        _sse({"type": "response.compaction.completed"}),
        _sse({"type": "response.completed", "response": {"id": "resp_compact"}}),
    ]
    model_started, release_model = _hold_sdk_model(monkeypatch)
    app, _, harness = _build_claude_sdk_compact_app(frames, executor_model="claude-test")
    session_id = uuid.uuid4().hex
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions",
            json={"session_id": session_id, "agent_id": uuid.uuid4().hex},
        )
        assert created.status_code == 201, created.text
        requesting_turn = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "content": [{"type": "input_text", "text": "requesting turn"}],
            },
        )
        assert requesting_turn.status_code == 202, requesting_turn.text
        await asyncio.wait_for(model_started.wait(), timeout=2)
        try:
            response = await client.post(
                f"/v1/sessions/{session_id}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert response.status_code == 200, response.text
            assert json.loads(response.json()["result"]["output"])["status"] == "queued"
            assert not _sdk_turn_is_compact(harness)
            if scenario == "two queued messages":
                for text in ("queued one", "queued two"):
                    buffered = await client.post(
                        f"/v1/sessions/{session_id}/events",
                        json={
                            "type": "message",
                            "content": [{"type": "input_text", "text": text}],
                        },
                    )
                    assert buffered.status_code == 202, buffered.text

            if scenario == "shutdown during turn":
                # The shutdown withdraws the request; the turn ends, nothing
                # is dispatched, and no /compact turn is ever posted.
                app.state.shutting_down.set()
                release_model.set()
                await poll_until_async(lambda: session_id not in app.state.active_turns)
                await asyncio.sleep(_SESSION_COMPACT_POLL_INTERVAL_S * 3)
                assert len(harness.posted_snapshots) == 1
                assert not _sdk_turn_is_compact(harness)
                assert session_id not in app.state.session_compact_dispatching
                return

            # Ending the requesting turn lets the settle loop run the request
            # through the claude-sdk control as its own /compact turn.
            release_model.set()
            await poll_until_async(
                lambda: _sdk_turn_is_compact(harness) and session_id not in app.state.active_turns
            )
            events = await _accumulate_session_events(
                session_id, until_types={"response.compaction.completed"}
            )
            if scenario == "two queued messages":
                # The queued messages ran as ONE coalesced turn first.
                assert len(harness.posted_snapshots) == 3
                assert "queued one" in _sdk_turn_texts(harness, 1)
                assert "queued two" in _sdk_turn_texts(harness, 1)
                assert not _sdk_turn_is_compact(harness, 1)
            else:
                assert len(harness.posted_snapshots) == 2
                assert not _sdk_turn_is_compact(harness, 0)
            assert _sdk_turn_is_compact(harness, -1)
            assert any(event["type"] == "response.compaction.completed" for event in events)
            assert session_id not in app.state.session_compact_pending
            assert session_id not in app.state.session_compact_dispatching
            app.state.shutting_down.set()
            refused = await client.post(
                f"/v1/sessions/{session_id}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert json.loads(refused.json()["result"]["output"])["error"] == (
                "Runner is shutting down."
            )
            assert session_id not in app.state.session_compact_pending
        finally:
            release_model.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
async def test_late_sdk_compaction_is_refused_while_interrupt_forwarding(
    monkeypatch: pytest.MonkeyPatch, control: str
) -> None:
    """A tool held in policy evaluation cannot requeue compaction after Stop."""
    from tests._helpers.polling import poll_until_async

    frames = [_sse({"type": "response.completed", "response": {"id": "resp_next"}})]
    app, _, harness = _build_claude_sdk_compact_app(frames, executor_model="claude-test")
    forwarding, finish_forwarding = asyncio.Event(), asyncio.Event()
    post = harness.post

    async def held_interrupt(url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
        if json.get("type") == "interrupt":
            forwarding.set()
            await finish_forwarding.wait()
        return await post(url, json=json, timeout=timeout)

    monkeypatch.setattr(harness, "post", held_interrupt)
    sid = uuid.uuid4().hex
    stop = None
    old_turn = None
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        try:
            old_turn = asyncio.create_task(asyncio.Event().wait())
            app.state.active_turns[sid] = old_turn
            stop = asyncio.create_task(
                client.post(f"/v1/sessions/{sid}/events", json={"type": control})
            )
            await asyncio.wait_for(forwarding.wait(), timeout=2)
            assert sid not in app.state.session_compact_pending
            late = await client.post(
                f"/v1/sessions/{sid}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert json.loads(late.json()["result"]["output"])["error"] == (
                "The current turn is being interrupted."
            )
            assert sid not in app.state.session_compact_pending
            finish_forwarding.set()
            stopped = await asyncio.wait_for(stop, timeout=3)
            assert stopped.status_code == 204, stopped.text
            assert not any(_body_carries_text(body, "/compact") for body in harness.posted_bodies)
            after_stop = await client.post(
                f"/v1/sessions/{sid}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert json.loads(after_stop.json()["result"]["output"])["error"] == (
                "The current turn is being interrupted."
            )
            # A fresh turn can request compaction again; the settle loop then
            # runs the request through the claude-sdk control.
            model_started, release_model = _hold_sdk_model(monkeypatch)
            followed = await client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "message", "content": [{"type": "input_text", "text": "next turn"}]},
            )
            assert followed.status_code == 202, followed.text
            await asyncio.wait_for(model_started.wait(), timeout=2)
            accepted = await client.post(
                f"/v1/sessions/{sid}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert json.loads(accepted.json()["result"]["output"])["status"] == "queued"
            release_model.set()
            await poll_until_async(
                lambda: _sdk_turn_is_compact(harness) and sid not in app.state.active_turns
            )
            assert len(harness.posted_snapshots) == 2
            assert not _sdk_turn_is_compact(harness, 0)
            assert _sdk_turn_is_compact(harness, 1)
            assert sid not in app.state.session_compact_pending
        finally:
            finish_forwarding.set()
            for task in (stop, old_turn):
                if task is not None:
                    task.cancel()
            await asyncio.gather(
                *(task for task in (stop, old_turn) if task is not None), return_exceptions=True
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["interrupt", "stop_session"])
async def test_sdk_compaction_queued_behind_a_message_is_dropped_by_stop(
    monkeypatch: pytest.MonkeyPatch, control: str
) -> None:
    """A request queued behind buffered input never runs once Stop lands.

    The earlier turn is a real held scripted stream, and the real claude-sdk
    interrupt path runs: the interrupt is forwarded to the harness client and
    the live turn is torn down.
    """
    from tests._helpers.polling import poll_until_async

    frames = [_sse({"type": "response.completed", "response": {"id": "resp_after_stop"}})]
    model_started, release_model = _hold_sdk_model(monkeypatch)
    app, _, harness = _build_claude_sdk_compact_app(frames, executor_model="claude-test")
    sid = uuid.uuid4().hex
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        try:
            # A live turn keeps later input buffered until it ends.
            earlier = await client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "message", "content": [{"type": "input_text", "text": "earlier"}]},
            )
            assert earlier.status_code == 202, earlier.text
            await asyncio.wait_for(model_started.wait(), timeout=2)
            ahead = await client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "message", "content": [{"type": "input_text", "text": "ahead"}]},
            )
            assert ahead.status_code == 202, ahead.text
            queued = await client.post(
                f"/v1/sessions/{sid}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert json.loads(queued.json()["result"]["output"])["status"] == "queued"
            assert sid in app.state.session_compact_pending
            assert not _sdk_turn_is_compact(harness)

            stopped = await client.post(f"/v1/sessions/{sid}/events", json={"type": control})
            assert stopped.status_code == 204, stopped.text
            assert sid not in app.state.session_compact_pending
            assert not any(
                _sdk_turn_is_compact(harness, i) for i in range(len(harness.posted_snapshots))
            )
            # The real interrupt path reached the harness client.
            assert any(body.get("type") == "interrupt" for body in harness.patched_events)
            # Stop did not silently drop the already-queued message.
            assert any(
                "ahead" in json.dumps(body) for body in app.state.session_message_buffers[sid]
            )
            release_model.set()
            await poll_until_async(lambda: sid not in app.state.active_turns)

            # The gate must not be blocked: a fresh message still runs as a turn.
            later = await client.post(
                f"/v1/sessions/{sid}/events",
                json={
                    "type": "message",
                    "content": [{"type": "input_text", "text": "after stop"}],
                },
            )
            assert later.status_code == 202, later.text
            await poll_until_async(
                lambda: (
                    any(
                        "after stop" in _sdk_turn_texts(harness, i)
                        for i in range(len(harness.posted_snapshots))
                    )
                    and sid not in app.state.active_turns
                )
            )
            assert not any(
                _sdk_turn_is_compact(harness, i) for i in range(len(harness.posted_snapshots))
            )
        finally:
            release_model.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_stop", [False, True])
async def test_native_compaction_stop_waits_for_inflight_typing_and_keeps_gate(
    monkeypatch: pytest.MonkeyPatch, cancel_stop: bool
) -> None:
    """Stop awaits a dispatching control; a queued message still runs after.

    Cancelling the awaiting Stop request cannot abandon the control.
    """
    from fastapi.responses import Response

    from tests._helpers.polling import poll_until_async

    started, finished, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    message_ingesting = asyncio.Event()

    async def compact(_session_id: str) -> Response:
        started.set()
        await finish.wait()
        finished.set()
        return Response(status_code=200)

    async with _native_compact_session(monkeypatch, compact=compact) as (
        app,
        client,
        session_id,
        _compacted,
    ):
        registry = app.state.session_resource_registry
        note_turn_started = registry.note_session_turn_started

        def observed_turn_started(target: str) -> None:
            note_turn_started(target)
            message_ingesting.set()

        monkeypatch.setattr(registry, "note_session_turn_started", observed_turn_started)
        stop_task = None
        message_task = None
        try:
            app.state.request_session_compaction(session_id)
            # The settle loop waits out the synthetic running edge; once the
            # pane and the runner both settle it starts typing, and Stop then
            # awaits that in-flight typing.
            settled = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
            assert settled.status_code == 204, settled.text
            await asyncio.wait_for(started.wait(), timeout=2)

            stop_task = asyncio.create_task(
                client.post(f"/v1/sessions/{session_id}/events", json={"type": "interrupt"})
            )
            # Stop blocks while the control is still typing: it does not return.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(stop_task), timeout=0.05)
            late = await client.post(
                f"/v1/sessions/{session_id}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert json.loads(late.json()["result"]["output"])["error"] == (
                "The current turn is being interrupted."
            )

            if cancel_stop:
                stop_task.cancel()
                await asyncio.gather(stop_task, return_exceptions=True)

                finish.set()
                await poll_until_async(
                    lambda: session_id not in app.state.session_compact_dispatching
                )
                assert finished.is_set()
                assert session_id not in app.state.session_compact_pending
                message_task = asyncio.create_task(
                    client.post(
                        f"/v1/sessions/{session_id}/events",
                        json={
                            "type": "message",
                            "content": [{"type": "input_text", "text": "after cancelled stop"}],
                        },
                    )
                )
                delivered = await asyncio.wait_for(message_task, timeout=3)
                assert delivered.status_code == 202, delivered.text
                return

            message_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "message",
                        "content": [{"type": "input_text", "text": "Continue after compaction"}],
                    },
                )
            )
            await asyncio.wait_for(message_ingesting.wait(), timeout=2)
            assert not message_task.done()
            assert session_id not in app.state.active_turns
            finish.set()
            stopped = await asyncio.wait_for(stop_task, timeout=2)
            assert stopped.status_code == 204, stopped.text
            delivered = await asyncio.wait_for(message_task, timeout=2)
            assert delivered.status_code == 202, delivered.text
            await poll_until_async(lambda: session_id not in app.state.active_turns)
            assert session_id not in app.state.session_compact_pending
            assert session_id not in app.state.session_compact_dispatching
        finally:
            finish.set()
            for task in (stop_task, message_task):
                if task is not None and not task.done():
                    task.cancel()
            await asyncio.gather(
                *(task for task in (stop_task, message_task) if task is not None),
                return_exceptions=True,
            )


@pytest.mark.asyncio
async def test_native_stop_is_prompt_while_the_ingest_gate_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop never waits for a delivery holding the gate; only for typed controls.

    The settle loop waits for the gate, so Stop must withdraw the request and
    return at once, letting the held message finish later.
    """
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _SESSION_COMPACT_POLL_INTERVAL_S

    resolve_content = runner_app._resolve_forwarded_message_content
    held, release = asyncio.Event(), asyncio.Event()

    async def hold_content(*args: Any, **kwargs: Any) -> Any:
        held.set()
        await release.wait()
        return await resolve_content(*args, **kwargs)

    monkeypatch.setattr(runner_app, "_resolve_forwarded_message_content", hold_content)
    async with _native_compact_session(monkeypatch) as (app, client, session_id, compacted):
        message_task = None
        try:
            app.state.request_session_compaction(session_id)
            assert session_id in app.state.session_compact_pending
            # A message delivery takes the ingest ticket and holds it across
            # content resolution while the pane is already idle.
            message_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "message",
                        "content": [{"type": "input_text", "text": "held delivery"}],
                    },
                )
            )
            await asyncio.wait_for(held.wait(), timeout=2)
            settled = await client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
            assert settled.status_code == 204, settled.text
            assert session_id in app.state.session_compact_pending

            # Stop returns while the held message task is still not done.
            stopped = await client.post(
                f"/v1/sessions/{session_id}/events", json={"type": "interrupt"}
            )
            assert stopped.status_code == 204, stopped.text
            assert not message_task.done()
            assert session_id not in app.state.session_compact_pending
            assert session_id not in app.state.session_compact_dispatching

            release.set()
            delivered = await asyncio.wait_for(message_task, timeout=3)
            assert delivered.status_code == 202, delivered.text
            # The withdrawn loop wakes within a few poll intervals and must
            # not dispatch anything once the gate freed up.
            await asyncio.sleep(_SESSION_COMPACT_POLL_INTERVAL_S * 3)
            assert session_id not in app.state.session_compact_dispatching
            assert session_id not in app.state.session_compact_pending
            assert compacted == []
        finally:
            release.set()
            if message_task is not None:
                if not message_task.done():
                    message_task.cancel()
                await asyncio.gather(message_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_pending_native_request_follows_a_switch_to_claude_sdk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending native request is served by the claude-sdk control after a switch.

    The request runs exactly once; a deadlock shows as the poll below never
    finding a finished /compact with nothing left dispatching.
    """
    from tests._helpers.polling import poll_until_async

    frames = [
        _sse({"type": "response.created", "response": {"id": "resp"}}),
        _sse({"type": "response.completed", "response": {"id": "resp"}}),
    ]
    harness_client: dict[str, _ScriptedHarnessClient] = {}

    async def build() -> tuple[Any, _FakeProcessManager]:
        app, pm, hc = _build_claude_sdk_compact_app(
            frames, executor_model="claude-test", harness="claude-native"
        )
        harness_client["hc"] = hc
        return app, pm

    async with _native_compact_session(
        monkeypatch, harness="claude-native", app_builder=build
    ) as (app, client, session_id, native_compacted):
        queued = await client.post(
            f"/v1/sessions/{session_id}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
        )
        assert json.loads(queued.json()["result"]["output"])["status"] == "queued"
        assert session_id in app.state.session_compact_pending

        # The session's harness becomes claude-sdk via a routed turn.
        switch = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "harness_override": "claude-sdk",
                "content": [{"type": "input_text", "text": "switch turn"}],
            },
        )
        assert switch.status_code == 202, switch.text
        await poll_until_async(lambda: session_id not in app.state.active_turns)

        await poll_until_async(
            lambda: (
                _sdk_turn_is_compact(harness_client["hc"])
                and session_id not in app.state.session_compact_dispatching
            )
        )
        assert (
            sum(
                _sdk_turn_is_compact(harness_client["hc"], i)
                for i in range(len(harness_client["hc"].posted_snapshots))
            )
            == 1
        )
        assert native_compacted == []
        assert session_id not in app.state.session_compact_pending


@pytest.mark.asyncio
async def test_pending_sdk_request_follows_a_switch_to_native(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending claude-sdk request is served by the native control after a switch.

    The native control runs exactly once once the session settles; the
    claude-sdk control never posts a /compact.
    """
    from omnigent.runner import app as runner_app
    from omnigent.runner.app import _SESSION_COMPACT_POLL_INTERVAL_S
    from tests._helpers.polling import poll_until_async

    frames = [_sse({"type": "response.completed", "response": {"id": "resp"}})]
    resolve_content = runner_app._resolve_forwarded_message_content
    held, release = asyncio.Event(), asyncio.Event()

    async def hold_content(*args: Any, **kwargs: Any) -> Any:
        held.set()
        await release.wait()
        return await resolve_content(*args, **kwargs)

    harness_client: dict[str, _ScriptedHarnessClient] = {}

    async def build() -> tuple[Any, _FakeProcessManager]:
        app, pm, hc = _build_claude_sdk_compact_app(frames, executor_model="claude-test")
        harness_client["hc"] = hc
        return app, pm

    monkeypatch.setattr(runner_app, "_resolve_forwarded_message_content", hold_content)
    async with _native_compact_session(
        monkeypatch, harness="claude-native", app_builder=build
    ) as (app, client, sid, native_compacted):
        switch_task = None
        try:
            # The switch message holds the ingest gate mid-resolution, so the
            # request lands while the harness is still claude-sdk.
            switch_task = asyncio.create_task(
                client.post(
                    f"/v1/sessions/{sid}/events",
                    json={
                        "type": "message",
                        "harness_override": "claude-native",
                        "content": [{"type": "input_text", "text": "switch turn"}],
                    },
                )
            )
            await asyncio.wait_for(held.wait(), timeout=2)
            queued = await client.post(
                f"/v1/sessions/{sid}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert json.loads(queued.json()["result"]["output"])["status"] == "queued"
            assert sid in app.state.session_compact_pending
            # While the switch message still holds the ingest ticket, the
            # settle loop must stay parked: a loop that dispatches on an
            # outstanding ticket fails here, not by a poll timeout.
            await asyncio.sleep(_SESSION_COMPACT_POLL_INTERVAL_S * 3)
            assert sid in app.state.session_compact_pending
            assert sid not in app.state.session_compact_dispatching

            release.set()
            switched = await asyncio.wait_for(switch_task, timeout=5)
            assert switched.status_code == 202, switched.text
            await poll_until_async(lambda: sid not in app.state.active_turns)
            # The now-native session settles through a pane idle edge.
            settled = await client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "external_session_status", "data": {"status": "idle"}},
            )
            assert settled.status_code == 204, settled.text

            await poll_until_async(lambda: native_compacted == [sid])
            assert sid not in app.state.session_compact_pending
            assert sid not in app.state.session_compact_dispatching
            # The claude-sdk control never posted a /compact turn.
            assert not any(
                _sdk_turn_is_compact(harness_client["hc"], i)
                for i in range(len(harness_client["hc"].posted_snapshots))
            )
            assert not any(
                _body_carries_text(body, "/compact")
                for body in app.state.session_message_buffers.get(sid, [])
            )
        finally:
            release.set()
            if switch_task is not None:
                if not switch_task.done():
                    switch_task.cancel()
                await asyncio.gather(switch_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_sdk_control_failure_reports_one_event_and_keeps_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claude-sdk control failing its turn start reports exactly one failure."""
    from omnigent.runner import app as runner_app
    from tests._helpers.polling import poll_until_async

    build = runner_app.build_native_controls

    def controls_with_failing_history(**kwargs: Any) -> native_controls.NativeControls:
        async def failing_load(_session_id: str) -> Any:
            raise RuntimeError("history load failed while compacting")

        kwargs["_load_history_as_input"] = failing_load
        return build(**kwargs)

    monkeypatch.setattr(runner_app, "build_native_controls", controls_with_failing_history)
    frames = [_sse({"type": "response.completed", "response": {"id": "resp"}})]
    app, _, _harness = _build_claude_sdk_compact_app(frames, executor_model="claude-test")
    sid = uuid.uuid4().hex
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        queued = await client.post(f"/v1/sessions/{sid}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL)
        assert json.loads(queued.json()["result"]["output"])["status"] == "queued"
        events = await _accumulate_session_events(sid, until_types={"response.compaction.failed"})
        await poll_until_async(
            lambda: (
                sid not in app.state.session_compact_pending
                and sid not in app.state.session_compact_dispatching
            )
        )
        # The accumulator stops at the first failure; count the TOTAL across
        # both reads to prove exactly one was published.
        from omnigent.runner.app import _session_event_queues_ref

        events.extend(_drain_session_event_queue(_session_event_queues_ref.get(sid)))
        assert sum(event["type"] == "response.compaction.failed" for event in events) == 1
        later = await client.post(
            f"/v1/sessions/{sid}/events",
            json={"type": "message", "content": [{"type": "input_text", "text": "later"}]},
        )
        assert later.status_code == 202, later.text
        await poll_until_async(lambda: sid not in app.state.active_turns)


@pytest.mark.asyncio
async def test_stop_waits_for_a_dispatching_sdk_control_and_interrupts_its_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop waits out a dispatching claude-sdk control, then interrupts its turn."""
    from omnigent.runner import app as runner_app
    from tests._helpers.polling import poll_until_async

    build = runner_app.build_native_controls
    held, release = asyncio.Event(), asyncio.Event()

    def controls_with_held_history(**kwargs: Any) -> native_controls.NativeControls:
        load_history = kwargs["_load_history_as_input"]

        async def held_load(session_id: str) -> Any:
            held.set()
            await release.wait()
            return await load_history(session_id)

        kwargs["_load_history_as_input"] = held_load
        return build(**kwargs)

    monkeypatch.setattr(runner_app, "build_native_controls", controls_with_held_history)
    model_started, release_model = _hold_sdk_model(monkeypatch)
    frames = [_sse({"type": "response.created", "response": {"id": "resp"}})]
    app, _, harness = _build_claude_sdk_compact_app(frames, executor_model="claude-test")
    sid = uuid.uuid4().hex
    stop_task = None
    async with _runner_client(app) as client:
        created = await client.post(
            "/v1/sessions", json={"session_id": sid, "agent_id": uuid.uuid4().hex}
        )
        assert created.status_code == 201, created.text
        try:
            queued = await client.post(
                f"/v1/sessions/{sid}/mcp/execute", json=_SELF_COMPACT_TOOL_CALL
            )
            assert json.loads(queued.json()["result"]["output"])["status"] == "queued"
            await asyncio.wait_for(held.wait(), timeout=2)
            assert sid in app.state.session_compact_dispatching

            stop_task = asyncio.create_task(
                client.post(f"/v1/sessions/{sid}/events", json={"type": "interrupt"})
            )
            # Stop waits out the dispatching control before returning.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(stop_task), timeout=0.05)

            release.set()
            await asyncio.wait_for(model_started.wait(), timeout=2)
            stopped = await asyncio.wait_for(stop_task, timeout=15)
            assert stopped.status_code == 204, stopped.text
            # The compaction turn is interrupted like any turn; its stream never completes.
            assert (
                sum(_sdk_turn_is_compact(harness, i) for i in range(len(harness.posted_snapshots)))
                == 1
            )
            await poll_until_async(lambda: sid not in app.state.active_turns)
            events = await _accumulate_session_events(
                sid, until_types={"response.compaction.completed"}, timeout_s=1.0
            )
            assert not any(event["type"] == "response.compaction.completed" for event in events)
            assert sid not in app.state.session_compact_dispatching
            # The gate is healthy afterwards: a fresh message still runs.
            release_model.set()
            later = await client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "message", "content": [{"type": "input_text", "text": "later"}]},
            )
            assert later.status_code == 202, later.text
            await poll_until_async(lambda: sid not in app.state.active_turns)
        finally:
            release.set()
            release_model.set()
            if stop_task is not None:
                if not stop_task.done():
                    stop_task.cancel()
                await asyncio.gather(stop_task, return_exceptions=True)
            app.state.session_compact_pending.discard(sid)
