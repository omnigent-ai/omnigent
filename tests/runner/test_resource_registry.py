"""Tests for runner-side SessionResourceRegistry (Phase 2)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import errno
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from omnigent.debug_logging import record_to_row
from omnigent.entities import DEFAULT_ENVIRONMENT_ID
from omnigent.entities.session_resources import terminal_resource_id
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.os_env import EditEntry, OpResult, OSEnvironment
from omnigent.inner.terminal import TerminalInstance, note_process_start_refusal
from omnigent.runner.resource_registry import (
    _TERMINAL_EXIT_OUTPUT_MAX_CHARS,
    _TERMINAL_EXIT_OUTPUT_MAX_LINES,
    CLAUDE_NATIVE_TERMINAL_ROLE,
    CODEX_NATIVE_TERMINAL_ROLE,
    PI_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
    TerminalExitEvent,
    TerminalLifecycle,
    _sanitize_session_id,
    _session_workspace,
    _terminal_exit_diagnostics,
    trim_terminal_output,
)
from omnigent.terminals import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.runner.helpers import make_test_terminal_instance

# Stands in for Claude: completes OSC negotiation, reports working, then one report per key.
_CLAUDE_OSC_PEER_SCRIPT = (
    "import os,sys,tty\n"
    "tty.setraw(0)\n"
    "def read_reply(prefix,ending):\n"
    " reply=b''\n"
    " while prefix not in reply or not reply.endswith(ending): reply+=os.read(0,1)\n"
    " return reply.partition(prefix)[0]\n"
    "pending=b''\n"
    "if sys.argv[1]=='osc':\n"
    " os.write(1,b'\\x1b]7501;?\\x1b\\\\\\x1b[c')\n"
    # Terminal replies share the input stream with keys typed during startup.
    " pending+=read_reply(b'\\x1b]7501;?',b'\\x1b\\\\')\n"
    " pending+=read_reply(b'\\x1b[',b'c')\n"
    " os.write(1,b'\\x1b]7501;state=working:app=claude-code\\x07')\n"
    "reports={b'b':b'state=blocked:kind=permission',b'd':b'state=done',"
    "b'i':b'state=idle',b'e':b'state=error',b'w':b'state=working',"
    "b'c':b'state=clear',b'u':b'state=clear',b'x':b'state=idle:id=child',"
    "b'o':b'state=idle:app=other',b'a':b'state=clear:app=other',"
    "b'y':b'state=clear:id=child'}\n"
    "while True:\n"
    " if pending: key,pending=pending[:1],pending[1:]\n"
    " else: key=os.read(0,1)\n"
    " if key==b'q': break\n"
    " if key==b'r':\n"
    "  open(sys.argv[2],'w').write(str(tuple(os.get_terminal_size())))\n"
    "  continue\n"
    " body=(b'' if key==b'u' else b'app=claude-code:')+reports[key]\n"
    " os.write(1,b'\\x1b]7501;'+body+b'\\x1b\\\\')\n"
)


def _claude_osc_peer(path: Path, *, error_detail: str | None = None) -> Path:
    script = _CLAUDE_OSC_PEER_SCRIPT
    if error_detail is not None:
        report = b"state=error:msg=" + base64.b64encode(error_detail.encode())
        script = script.replace("b'e':b'state=error'", f"b'e':{report!r}")
    path.write_text(script)
    return path


@pytest.mark.posix_only
def test_claude_osc_peer_preserves_keys_around_negotiation_replies(tmp_path: Path) -> None:
    import pty
    import select

    from tests._helpers.live_server import terminate_process

    master, slave = pty.openpty()
    try:
        peer = _claude_osc_peer(tmp_path / "peer.py")
        process = subprocess.Popen(
            [sys.executable, str(peer), "osc"],
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert select.select([process.stdout], [], [], 5)[0], "The peer did not negotiate."
            assert os.read(process.stdout.fileno(), 4096) == b"\x1b]7501;?\x1b\\\x1b[c"
            os.write(master, b"b\x1b]7501;?1\x1b\\d\x1b[?1;2cq")
            output, errors = process.communicate(timeout=5)
            assert process.returncode == 0, errors.decode()
            assert output == (
                b"\x1b]7501;state=working:app=claude-code\x07"
                b"\x1b]7501;app=claude-code:state=blocked:kind=permission\x1b\\"
                b"\x1b]7501;app=claude-code:state=done\x1b\\"
            )
        finally:
            terminate_process(process)
    finally:
        os.close(master)
        os.close(slave)


def _claude_osc_spec(
    tmp_path: Path, peer: Path, protocol: str, sandbox_type: str
) -> TerminalEnvSpec:
    return TerminalEnvSpec(
        command=sys.executable,
        args=[str(peer), protocol, str(tmp_path / "size")],
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(
                type=sandbox_type,
                read_paths=[str(Path(__file__).resolve().parents[2])],
                write_paths=[str(tmp_path)],
            ),
        ),
        keep_alive_after_exit=True,
    )


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["osc", "legacy", "disabled"])
@pytest.mark.parametrize(
    "sandbox_type",
    [
        "none",
        pytest.param(
            "darwin_seatbelt" if sys.platform == "darwin" else "linux_bwrap",
            marks=pytest.mark.skipif(
                shutil.which("sandbox-exec" if sys.platform == "darwin" else "bwrap") is None,
                reason="native sandbox unavailable",
            ),
        ),
    ],
)
async def test_claude_program_status_real_launch_and_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    protocol: str,
    sandbox_type: str,
) -> None:
    """Exercise startup negotiation, raw PTY transport, status arbitration and cleanup."""
    caplog.set_level(logging.INFO)
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    if protocol == "disabled":
        monkeypatch.setenv("OMNIGENT_FEATURES", "-claude_osc_status")
    config = tmp_path / "claude-config"
    sessions = config / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    peer = _claude_osc_peer(tmp_path / "peer.py")
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals)
    statuses: list[tuple[str, str | None]] = []
    registry.set_session_status_publisher(
        lambda _, state, reason: statuses.append((state, reason))
    )
    background: list[bool] = []
    registry.set_session_background_publisher(lambda _, running: background.append(running))
    spec = _claude_osc_spec(tmp_path, peer, protocol, sandbox_type)

    async def wait_status(state: str, reason: str | None = None) -> None:
        async with asyncio.timeout(10):
            while not statuses or statuses[-1] != (state, reason):
                await asyncio.sleep(0.02)

    async def wait_background(running: bool) -> None:
        # A resync re-asserts the current value, so only the latest one is checked.
        with contextlib.suppress(AssertionError):
            await poll_until_async(lambda: bool(background) and background[-1] is running)
        assert background and background[-1] is running, background

    def write_status_file(status: str) -> None:
        previous = status_file.stat().st_mtime if status_file.exists() else None
        status_file.write_text(json.dumps({"kind": "interactive", "status": status}))
        if previous is not None:
            # Consecutive writes must stay observable on coarse-mtime filesystems.
            mtime = max(status_file.stat().st_mtime, previous + 1)
            os.utime(status_file, (mtime, mtime))

    try:
        await registry.launch_required_terminal(
            "osc-test", "claude", "main", spec, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
        )
        instance = terminals.get("osc-test", "claude", "main")
        assert instance is not None
        reader = instance.program_status
        if protocol == "disabled":
            assert reader is None
            status_pid = instance.pane_pid_sync()
            assert status_pid is not None
        else:
            assert reader is not None
            async with asyncio.timeout(5):
                while reader.child_pid is None:
                    await asyncio.sleep(0.02)
            status_pid = reader.child_pid
        status_file = sessions / f"{status_pid}.json"
        status_file.write_text(json.dumps({"kind": "interactive", "status": "busy"}))
        await wait_status("running")
        await instance._tmux("resize-window", "-t", "main", "-x", "93", "-y", "37")
        async with asyncio.timeout(5):
            while (
                not (tmp_path / "size").exists() or (tmp_path / "size").read_text() != "(93, 37)"
            ):
                assert await instance.is_alive(), instance.last_exit_text()
                await instance.send(keys="r")
                await asyncio.sleep(0.05)
        if protocol != "osc":
            assert reader is None or reader.status is None
            # The turn ends with a background shell still running.
            write_status_file("shell")
            await wait_status("idle")
            await wait_background(True)
            return
        assert reader is not None
        async with asyncio.timeout(5):
            while reader.status is None:
                await asyncio.sleep(0.02)
        assert reader.status.state == "working"
        # A contradictory file and a quiet screen must not override live OSC.
        status_file.write_text(json.dumps({"kind": "interactive", "status": "idle"}))
        # Real elapsed time, longer than the pane idle threshold.
        # custom-lint: disable-next=sleep-then-assert -- the fixed window is what's tested
        await asyncio.sleep(1.4)
        assert statuses == [("running", None)]
        # Child and other-app reports are ignored. The permission report arrives on the
        # same stream after them, so once it is published they have all been read.
        for key in ("x", "o", "a", "y", "b"):
            await instance.send(keys=key)
        await wait_status("running", "permission prompt")
        assert statuses == [("running", None), ("running", "permission prompt")]
        for source in ("reconnect", "forwarded_idle"):
            before = len(statuses)
            if source == "reconnect":
                registry.resync_session_statuses()
            else:
                registry.note_external_session_status("osc-test", "idle")
            async with asyncio.timeout(5):
                while len(statuses) == before:
                    await asyncio.sleep(0.02)
            assert statuses[-1] == ("running", "permission prompt")
        for key, state in (("d", "idle"), ("w", "running"), ("i", "idle")):
            await instance.send(keys=key)
            await wait_status(state)
        for forwarded in ("running", "waiting"):
            before = len(statuses)
            registry.note_external_session_status("osc-test", forwarded)
            async with asyncio.timeout(5):
                while len(statuses) == before:
                    await asyncio.sleep(0.02)
            assert statuses[-1] == ("idle", None)
            assert not registry.session_turn_is_active("osc-test")
        # OSC cannot report a background shell; the file's ``shell`` does, as a
        # separate signal that never moves the session's status.
        published = len(statuses)
        write_status_file("shell")
        await wait_background(True)
        write_status_file("idle")
        await wait_background(False)
        assert len(statuses) == published
        for key in ("c", "u"):
            await instance.send(keys=key)
            await wait_status("idle")  # Falls back to the still-unchanged status file.
            await instance.send(keys="w")
            await wait_status("running")
        # An error report publishes nothing; the StopFailure hook owns the failed edge.
        await instance.send(keys="e")
        async with asyncio.timeout(5):
            while reader.status is None or reader.status.state != "error":
                await asyncio.sleep(0.02)
        # Receiving the report does not mean the background poller has observed it yet.
        await poll_until_async(
            lambda: any(
                getattr(record, "event_name", None) == "claude_program_error_observed"
                for record in caplog.records
            ),
            timeout_s=5,
        )
        assert statuses[-1] == ("running", None)
        observations = [
            record_to_row(record, source="runner")
            for record in caplog.records
            if getattr(record, "event_name", None) == "claude_program_error_observed"
        ]
        assert len(observations) == 1
        assert observations[0]["session_id"] == "osc-test"
        assert observations[0]["attributes"]["terminal_instance_id"] == instance.diagnostic_id
        assert (
            observations[0]["attributes"]["terminal_launch_id"]
            == instance.lifecycle_trace.launch_id
        )
        reader.path.unlink()
        reader.path.mkdir()  # Make snapshot replacement fail while the command keeps running.
        await instance.send(keys="b")
        await wait_status("idle")
        assert await instance.is_alive()
        reader.path.rmdir()
        await instance.send(keys="q")
        async with asyncio.timeout(5):
            while await instance.is_alive():
                await asyncio.sleep(0.05)
    finally:
        await terminals.shutdown()
    assert reader.status is None
    assert not reader.path.exists()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize("error_detail", [None, "API Error: 499"])
async def test_claude_osc_error_without_a_hook_fails_the_turn_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_detail: str | None
) -> None:
    """A turn whose StopFailure hook never reaches the runner still ends, failed once."""
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals)
    statuses: list[tuple[str, str | None]] = []
    registry.set_session_status_publisher(
        lambda _, state, reason: statuses.append((state, reason))
    )
    failures: list[tuple[str, str]] = []
    if error_detail is not None:

        def publish_failure(session_id: str, detail: str) -> None:
            failures.append((session_id, detail))
            statuses.append(("failed", None))

        registry.set_session_failure_publisher(publish_failure)
    spec = _claude_osc_spec(
        tmp_path, _claude_osc_peer(tmp_path / "peer.py", error_detail=error_detail), "osc", "none"
    )
    try:
        await registry.launch_required_terminal(
            "osc-test", "claude", "main", spec, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
        )
        instance = terminals.get("osc-test", "claude", "main")
        assert instance is not None and instance.program_status is not None
        poller = registry._status_pollers["osc-test"]
        raw_status = Mock(wraps=poller._on_status)
        monkeypatch.setattr(poller, "_on_status", raw_status)
        async with asyncio.timeout(5):
            while instance.program_status.child_pid is None:
                await asyncio.sleep(0.02)
        await _wait_for_status_edge(statuses, ("running", None))
        await instance.send(keys="e")
        # No hook edge arrives, so the runner's grace period is what ends the turn.
        await _wait_for_status_edge(statuses, ("failed", None), timeout=15)
        await asyncio.sleep(0.5)
        assert statuses.count(("failed", None)) == 1
        assert raw_status.call_args_list.count(call("failed", None)) == int(error_detail is None)
        assert failures == ([("osc-test", error_detail)] if error_detail is not None else [])
    finally:
        await terminals.shutdown()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")
@pytest.mark.asyncio
async def test_claude_osc_error_is_not_failed_again_once_the_hook_lands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A forwarded StopFailure edge ends the turn, so the grace period adds no second failure."""
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals)
    statuses: list[tuple[str, str | None]] = []
    registry.set_session_status_publisher(
        lambda _, state, reason: statuses.append((state, reason))
    )
    spec = _claude_osc_spec(tmp_path, _claude_osc_peer(tmp_path / "peer.py"), "osc", "none")
    try:
        await registry.launch_required_terminal(
            "osc-test", "claude", "main", spec, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
        )
        instance = terminals.get("osc-test", "claude", "main")
        assert instance is not None and instance.program_status is not None
        poller = registry._status_pollers["osc-test"]
        raw_status = Mock(wraps=poller._on_status)
        monkeypatch.setattr(poller, "_on_status", raw_status)
        async with asyncio.timeout(5):
            while instance.program_status.child_pid is None:
                await asyncio.sleep(0.02)
        await _wait_for_status_edge(statuses, ("running", None))
        await instance.send(keys="e")
        async with asyncio.timeout(5):
            while instance.program_status.status is None or (
                instance.program_status.status.state != "error"
            ):
                await asyncio.sleep(0.02)
        # The StopFailure edge reaches the runner as a terminal edge, clearing the turn.
        registry.note_external_session_status("osc-test", "failed")
        await asyncio.sleep(6.0)  # Past the production grace period.
        assert statuses[-1] == ("running", None)
        assert ("failed", None) not in statuses
        assert call("failed", None) not in raw_status.call_args_list
        epoch = registry.session_activity_epoch("osc-test")
        before = len(statuses)
        await instance.send(keys="w")
        async with asyncio.timeout(5):
            while len(statuses) == before:
                await asyncio.sleep(0.02)
        assert statuses[-1] == ("running", None)
        assert registry.session_turn_is_active("osc-test")
        assert registry.session_activity_epoch("osc-test") > epoch
    finally:
        await terminals.shutdown()


async def _wait_for_status_edge(
    statuses: list[tuple[str, str | None]], edge: tuple[str, str | None], *, timeout: float = 10
) -> None:
    async with asyncio.timeout(timeout):
        while not statuses or statuses[-1] != edge:
            await asyncio.sleep(0.02)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "features", "expected"),
    [
        (CLAUDE_NATIVE_TERMINAL_ROLE, None, "claude-code"),
        (CLAUDE_NATIVE_TERMINAL_ROLE, "", "claude-code"),
        (CLAUDE_NATIVE_TERMINAL_ROLE, "usage_page", "claude-code"),
        (CLAUDE_NATIVE_TERMINAL_ROLE, "claude_osc_status", "claude-code"),
        (CLAUDE_NATIVE_TERMINAL_ROLE, "-claude_osc_status", None),
        (PI_NATIVE_TERMINAL_ROLE, None, None),
        (CODEX_NATIVE_TERMINAL_ROLE, None, None),
        (None, None, None),
    ],
)
async def test_program_status_respects_flag_and_claude_role(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str | None,
    features: str | None,
    expected: str | None,
) -> None:
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    if features is not None:
        monkeypatch.setenv("OMNIGENT_FEATURES", features)
    monkeypatch.setenv("OMNIGENT_CLAUDE_OSC_STATUS", "1")
    terminals = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminals)
    # Like server release flags, the runner keeps one startup snapshot.
    monkeypatch.setenv(
        "OMNIGENT_FEATURES", "-claude_osc_status" if expected else "claude_osc_status"
    )
    seen = []

    async def launch(**kwargs):
        seen.append(kwargs.get("program_status_app"))
        return make_test_terminal_instance("agent", "main", tmp_path)

    monkeypatch.setattr(terminals, "launch", launch)
    await registry.launch_required_terminal(
        "flag-test", "agent", "main", TerminalEnvSpec(), resource_role=role
    )
    assert seen == [expected]


@dataclass
class _FakeOSEnvironment(OSEnvironment):
    """Minimal concrete OSEnvironment for registry tests."""

    _closed: bool = False

    async def read(
        self,
        path: str,
        offset: int = 1,
        limit: int | None = None,
    ) -> OpResult:
        del path, offset, limit
        return {}

    async def write(self, path: str, content: str) -> OpResult:
        del path, content
        return {}

    async def edit(
        self,
        path: str,
        *,
        old_text: str | None = None,
        new_text: str | None = None,
        edits: Sequence[EditEntry] | None = None,
    ) -> OpResult:
        del path, old_text, new_text, edits
        return {}

    async def shell(
        self,
        command: str,
        timeout: int | None = None,
    ) -> OpResult:
        del command, timeout
        return {}

    def close(self) -> None:
        self._closed = True


def _agent_spec_with_sandbox_none(cwd: Path) -> SimpleNamespace:
    """
    Return an agent-like object with an explicit sandbox-free OS env.

    :param cwd: Working directory for the OS environment.
    :returns: Object exposing an ``os_env`` attribute.
    """
    cwd.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(cwd),
            sandbox=OSEnvSandboxSpec(type="none"),
        ),
    )


def _seed_terminal(
    registry: TerminalRegistry,
    conversation_id: str,
    name: str,
    session_key: str,
    tmp_path: Path,
    *,
    os_env: OSEnvironment | None = None,
) -> None:
    """Seed a running terminal in the registry."""
    slot = registry._by_conversation.setdefault(conversation_id, {})
    slot[(name, session_key)] = TerminalInstance(
        name=name,
        session_key=session_key,
        socket_path=tmp_path / f"{name}-{session_key}.sock",
        private_dir=tmp_path / f"{name}-{session_key}",
        os_env=os_env,
        running=True,
    )


def test_list_resources_includes_default_env() -> None:
    """Registry always includes the logical default environment."""
    reg = SessionResourceRegistry()
    page = reg.list_resources("conv_1")

    ids = [r.id for r in page.data]
    assert DEFAULT_ENVIRONMENT_ID in ids
    default = page.data[0]
    assert default.type == "environment"
    assert default.metadata["role"] == "primary"


def test_list_resources_includes_terminals(tmp_path: Path) -> None:
    """Registry includes running terminals from the TerminalRegistry."""
    tr = TerminalRegistry()
    _seed_terminal(tr, "conv_1", "bash", "s1", tmp_path)
    reg = SessionResourceRegistry(terminal_registry=tr)

    page = reg.list_resources("conv_1")
    ids = [r.id for r in page.data]
    assert "terminal_bash_s1" in ids


def test_list_resources_filters_by_type(tmp_path: Path) -> None:
    """Registry filters by resource_type when specified."""
    tr = TerminalRegistry()
    _seed_terminal(tr, "conv_1", "bash", "s1", tmp_path)
    reg = SessionResourceRegistry(terminal_registry=tr)

    env_page = reg.list_resources("conv_1", resource_type="environment")
    assert all(r.type == "environment" for r in env_page.data)

    term_page = reg.list_resources("conv_1", resource_type="terminal")
    assert all(r.type == "terminal" for r in term_page.data)


def test_wake_session_terminal_watchers_targets_only_status_terminals(tmp_path: Path) -> None:
    """A turn edge wakes native agent terminals' watchers, not generic ones."""
    tr = TerminalRegistry()
    _seed_terminal(tr, "conv_1", "claude", "main", tmp_path)
    _seed_terminal(tr, "conv_1", "bash", "s1", tmp_path)
    reg = SessionResourceRegistry(terminal_registry=tr)
    reg._terminal_roles[("conv_1", terminal_resource_id("claude", "main"))] = (
        CLAUDE_NATIVE_TERMINAL_ROLE
    )

    woke: list[tuple[str, bool]] = []
    for entry in tr.list_for_conversation("conv_1"):
        entry.instance.wake_idle_watcher = (  # type: ignore[method-assign]
            lambda name=entry.terminal_name, *, expect_output=False: woke.append(
                (name, expect_output)
            )
        )

    reg.wake_session_terminal_watchers("conv_1")

    assert woke == [("claude", True)]


def test_wake_session_terminal_watchers_without_registry_is_noop() -> None:
    """With no terminal registry the wake hook is a safe no-op."""
    SessionResourceRegistry().wake_session_terminal_watchers("conv_x")


@pytest.mark.asyncio
async def test_terminal_resource_role_is_private_and_cleared_on_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Terminal role markers stay private and follow close lifecycle.

    The Codex ensure route relies on this internal marker to distinguish a
    runner-owned Codex TUI from a generic ``codex/main`` terminal. If the
    marker leaks into public resource metadata, or if close leaves the marker
    behind, stale generic terminals can be misclassified on a later ensure.

    :param tmp_path: Temporary directory for fake terminal paths.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("codex", "main", tmp_path)
    registry.set_client_surface("conv_codex", "desktop")
    registry.set_execution_source("conv_codex", "automation")

    async def _fake_launch(
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        **kwargs: object,
    ) -> TerminalInstance:
        """
        Register a fake terminal instead of starting tmux.

        :param conversation_id: Owning session id, e.g. ``"conv_codex"``.
        :param terminal_name: Terminal name, e.g. ``"codex"``.
        :param session_key: Terminal session key, e.g. ``"main"``.
        :param spec: Terminal spec passed by the caller.
        :param kwargs: Additional launch kwargs.
        :returns: The fake terminal instance.
        """
        del kwargs
        assert spec.env == {
            "OMNIGENT_CLIENT_SURFACE": "desktop",
            "OMNIGENT_EXECUTION_SOURCE": "automation",
            "KEEP_ME": "present",
        }
        terminal_registry._by_conversation.setdefault(conversation_id, {})[
            (terminal_name, session_key)
        ] = instance
        return instance

    async def _fake_close(
        conversation_id: str,
        terminal_name: str,
        session_key: str,
    ) -> bool:
        """
        Remove the fake terminal from the registry.

        :param conversation_id: Owning session id, e.g. ``"conv_codex"``.
        :param terminal_name: Terminal name, e.g. ``"codex"``.
        :param session_key: Terminal session key, e.g. ``"main"``.
        :returns: ``True`` when the fake terminal existed.
        """
        slot = terminal_registry._by_conversation.get(conversation_id, {})
        return slot.pop((terminal_name, session_key), None) is not None

    monkeypatch.setattr(terminal_registry, "launch", _fake_launch)
    monkeypatch.setattr(terminal_registry, "close", _fake_close)

    view = await registry.launch_auxiliary_terminal(
        "conv_codex",
        "codex",
        "main",
        TerminalEnvSpec(
            command="codex",
            args=["--remote", "ws://127.0.0.1:1234"],
            env={"OMNIGENT_CLIENT_SURFACE": "cli", "KEEP_ME": "present"},
        ),
        resource_role=CODEX_NATIVE_TERMINAL_ROLE,
    )

    assert registry.terminal_resource_role("conv_codex", view.id) == CODEX_NATIVE_TERMINAL_ROLE
    assert "command" not in view.metadata
    assert "args" not in view.metadata

    with caplog.at_level(logging.INFO, logger="omnigent.runner.resource_registry"):
        closed = await registry.close_terminal("conv_codex", view.id)

    assert closed is True
    assert registry.terminal_resource_role("conv_codex", view.id) is None
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "terminal_close_requested"
    )
    assert record.session_id == "conv_codex"
    assert record.attributes["terminal_id"] == view.id
    assert record.attributes["terminal_instance_id"] == instance.diagnostic_id
    await registry.cleanup_session("conv_codex")
    assert registry.client_surface_env("conv_codex") == {
        "OMNIGENT_CLIENT_SURFACE": "unknown",
        "OMNIGENT_EXECUTION_SOURCE": "unknown",
    }


@pytest.mark.asyncio
async def test_terminal_resource_role_moves_on_transfer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Private terminal role markers follow terminal transfer.

    Native Codex can rotate ownership between Omnigent sessions. If the role stays
    on the old session id, a warm reattach to the new session would look like
    a generic terminal and be replaced incorrectly.

    :param tmp_path: Temporary directory for fake terminal paths.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("codex", "main", tmp_path)

    async def _fake_launch(
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        **kwargs: object,
    ) -> TerminalInstance:
        """
        Register a fake terminal instead of starting tmux.

        :param conversation_id: Owning session id, e.g. ``"conv_old"``.
        :param terminal_name: Terminal name, e.g. ``"codex"``.
        :param session_key: Terminal session key, e.g. ``"main"``.
        :param spec: Terminal spec passed by the caller.
        :param kwargs: Additional launch kwargs.
        :returns: The fake terminal instance.
        """
        del spec, kwargs
        terminal_registry._by_conversation.setdefault(conversation_id, {})[
            (terminal_name, session_key)
        ] = instance
        return instance

    async def _no_status_link(_link: str) -> None:
        """
        Avoid tmux calls while transfer updates the conversation link.

        :param _link: New conversation link.
        :returns: None.
        """

    monkeypatch.setattr(terminal_registry, "launch", _fake_launch)
    monkeypatch.setattr(instance, "set_conversation_link", _no_status_link)

    view = await registry.launch_auxiliary_terminal(
        "conv_old",
        "codex",
        "main",
        TerminalEnvSpec(command="codex", args=["--remote", "ws://127.0.0.1:1234"]),
        resource_role=CODEX_NATIVE_TERMINAL_ROLE,
    )

    moved = await registry.transfer_terminal("conv_old", "conv_new", view.id)

    assert moved is not None
    assert registry.terminal_resource_role("conv_old", view.id) is None
    assert registry.terminal_resource_role("conv_new", view.id) == CODEX_NATIVE_TERMINAL_ROLE


@pytest.mark.asyncio
async def test_terminal_lifecycle_cannot_change_after_observe(tmp_path: Path) -> None:
    """A terminal cannot silently switch between auxiliary and required lifecycle."""
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("worker", "main", tmp_path)

    await registry.observe_auxiliary_terminal("conv_lifecycle", "worker", "main", instance)

    with pytest.raises(RuntimeError, match="already observed as auxiliary"):
        await registry.observe_required_terminal("conv_lifecycle", "worker", "main", instance)


@pytest.mark.asyncio
async def test_auxiliary_terminal_exit_publishes_resource_exit_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Auxiliary terminal exit is reported with auxiliary lifecycle metadata."""
    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("sidecar", "s1", tmp_path)
    instance.command = "worker-cli"
    instance.args = ["--verbose"]
    instance.launch_cwd = str(tmp_path)
    instance._remember_pane_snapshot("\x1b[31mstartup failed\x1b[0m\nretry login")
    terminal_registry._by_conversation.setdefault("conv_exit", {})[("sidecar", "s1")] = instance
    exits: list[TerminalExitEvent] = []
    exit_published = asyncio.Event()
    callbacks: dict[str, object] = {}

    def _publish_exit(event: TerminalExitEvent) -> None:
        exits.append(event)
        exit_published.set()

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        idle_poll_backoff_allowed: object | None = None,
        replace: bool = False,
    ) -> None:
        del on_idle, on_activity, on_tick, idle_threshold_s
        del poll_interval_s, idle_poll_backoff_allowed
        callbacks["on_exit"] = on_exit
        callbacks["replace"] = replace

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    registry.set_terminal_exit_publisher(_publish_exit)

    await registry.observe_auxiliary_terminal("conv_exit", "sidecar", "s1", instance)
    on_exit = callbacks["on_exit"]
    assert callable(on_exit)
    on_exit()
    await asyncio.wait_for(exit_published.wait(), timeout=1.0)

    assert [event.lifecycle for event in exits] == [TerminalLifecycle.AUXILIARY]
    assert exits[0].terminal_id == "terminal_sidecar_s1"
    assert exits[0].command == "worker-cli"
    assert exits[0].args_count == 1
    assert exits[0].cwd == str(tmp_path)
    assert exits[0].last_output == "startup failed\nretry login"
    assert terminal_registry.get("conv_exit", "sidecar", "s1") is None
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "terminal_exit_observed"
    )
    assert record.session_id == "conv_exit"
    assert record.attributes["terminal_lifecycle"] == "auxiliary"
    assert record.attributes["terminal_instance_id"] == instance.diagnostic_id
    assert record.attributes["session_status_before_exit"] == "unknown"
    assert record.attributes["superseded"] is False
    # A non-Codex terminal keeps the guarantee: no pane contents, no cwd in
    # the lifecycle-event attributes.
    assert record.attributes["terminal_last_output"] is None
    assert "startup failed" not in str(record.attributes)
    assert str(tmp_path) not in str(record.attributes)


@pytest.mark.asyncio
async def test_auxiliary_codex_exit_persists_redacted_final_screen(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A Codex (auxiliary) exit records a redacted final-screen excerpt on the event.

    The exit publisher drops ``last_output`` for auxiliary terminals, so the
    ``terminal_exit_observed`` debug event is the only durable path to the final
    screen; it must carry a credential-redacted excerpt.
    """
    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("codex", "main", tmp_path)
    instance._remember_pane_snapshot(
        "gateway ready\napi_key=sk-supersecretvalue1234\n> Ask Codex to do anything"
    )
    terminal_registry._by_conversation.setdefault("conv_codex", {})[("codex", "main")] = instance
    exits: list[TerminalExitEvent] = []
    exit_published = asyncio.Event()
    callbacks: dict[str, object] = {}

    def _publish_exit(event: TerminalExitEvent) -> None:
        exits.append(event)
        exit_published.set()

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        idle_poll_backoff_allowed: object | None = None,
        replace: bool = False,
    ) -> None:
        del on_idle, on_activity, on_tick, idle_threshold_s
        del poll_interval_s, idle_poll_backoff_allowed, replace
        callbacks["on_exit"] = on_exit

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    registry.set_terminal_exit_publisher(_publish_exit)

    await registry.observe_auxiliary_terminal(
        "conv_codex", "codex", "main", instance, resource_role=CODEX_NATIVE_TERMINAL_ROLE
    )
    on_exit = callbacks["on_exit"]
    assert callable(on_exit)
    on_exit()
    await asyncio.wait_for(exit_published.wait(), timeout=1.0)

    # The published event is dropped for auxiliary terminals and still carries
    # the raw screen; the persisted debug event must carry a redacted excerpt.
    assert exits[0].lifecycle == TerminalLifecycle.AUXILIARY
    assert "sk-supersecretvalue1234" in (exits[0].last_output or "")
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "terminal_exit_observed"
    )
    excerpt = record.attributes["terminal_last_output"]
    assert "gateway ready" in excerpt
    assert "Ask Codex to do anything" in excerpt
    assert "sk-supersecretvalue1234" not in excerpt
    assert "[REDACTED]" in excerpt


async def _observe_native_agent_terminal_and_capture(
    registry: SessionResourceRegistry,
    terminal_registry: TerminalRegistry,
    instance: object,
    session_id: str,
) -> dict[str, object]:
    """Observe *instance* as the native agent terminal, capturing its watcher.

    Returns the captured ``on_idle`` / ``on_activity`` / ``on_exit`` callbacks
    so a test can drive the PTY-status edges directly.
    """
    callbacks: dict[str, object] = {}

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        idle_poll_backoff_allowed: object | None = None,
        replace: bool = False,
    ) -> None:
        del idle_threshold_s, poll_interval_s, idle_poll_backoff_allowed, replace
        callbacks["on_idle"] = on_idle
        callbacks["on_activity"] = on_activity
        callbacks["on_exit"] = on_exit
        callbacks["on_tick"] = on_tick

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[attr-defined]
    # A status publisher is required for the native agent terminal's watcher to
    # wire its running/idle edges (and thus record the PTY status).
    registry.set_session_status_publisher(lambda _sid, _status, _reason=None: None)
    await registry.observe_required_terminal(
        session_id,
        instance.name,  # type: ignore[attr-defined]
        instance.session_key,  # type: ignore[attr-defined]
        instance,
        resource_role=CLAUDE_NATIVE_TERMINAL_ROLE,
    )
    return callbacks


class _FakeStatusPoller:
    """Controllable stand-in for the claude-native status-file poller.

    Lets a test flip :attr:`active` (file resolved and therefore owning the
    session's status, vs. the PTY watcher falling back) and fire status edges
    through the registry's callback, without touching a real
    ``sessions/<pid>.json``.
    """

    def __init__(
        self,
        on_status: object,
        on_failure: Callable[[str], None] | None = None,
        on_background: object = None,
    ) -> None:
        self._on_status = on_status
        self._on_failure = on_failure
        self.on_background = on_background
        self.active = False
        self.reports_idle = False
        self.blocked_on: str | None = None
        self.ticks = 0
        self.retired = False
        self.resyncs = 0

    def tick(self) -> None:
        self.ticks += 1

    def retire(self) -> None:
        self.retired = True
        self.active = False

    def resync(self) -> None:
        self.resyncs += 1

    def emit(self, status: str, blocked_on: str | None = None) -> None:
        """Simulate the file reporting a new status."""
        self._on_status(status, blocked_on)

    def emit_failure(self, detail: str) -> None:
        assert self._on_failure is not None
        self._on_failure(detail)


async def _observe_native_with_fake_poller(
    tmp_path: Path,
    session_id: str,
    activity_publisher: Callable[[str, str], None] | None = None,
    *,
    failure_publisher: Callable[[str, str], None] | None = None,
    background_publisher: Callable[[str, bool], None] | None = None,
) -> tuple[dict[str, object], list[str], list[_FakeStatusPoller], SessionResourceRegistry]:
    """Observe a claude-native terminal with an injected fake poller.

    :returns: ``(callbacks, statuses, pollers, registry)`` — the wired watcher
        callbacks, the list the status publisher appends to, the
        single-element list holding the injected poller (so the test can
        drive ``active`` / ``running_level`` / ``emit``), and the registry
        itself (so the test can post external status edges).
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    terminal_registry._by_conversation.setdefault(session_id, {})[("claude", "main")] = instance
    statuses: list[str] = []
    pollers: list[_FakeStatusPoller] = []
    registry.set_session_status_publisher(
        lambda _sid, status, _reason=None: statuses.append(status)
    )
    if activity_publisher is not None:
        registry.set_terminal_activity_publisher(activity_publisher)
    if failure_publisher is not None:
        registry.set_session_failure_publisher(failure_publisher)
    if background_publisher is not None:
        registry.set_session_background_publisher(background_publisher)

    def _fake_build(
        *,
        session_id: str,
        instance: object,
        on_status: object,
        on_failure: Callable[[str], None],
        on_replay: Callable[[str, str | None], None],
        on_background: object = None,
    ) -> _FakeStatusPoller:
        del session_id, instance
        poller = _FakeStatusPoller(on_status, on_failure, on_background=on_background)
        pollers.append(poller)
        return poller

    registry._build_claude_native_status_poller = _fake_build  # type: ignore[method-assign]

    callbacks: dict[str, object] = {}

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        idle_poll_backoff_allowed: object | None = None,
        replace: bool = False,
    ) -> None:
        del idle_threshold_s, poll_interval_s, replace
        callbacks["on_idle"] = on_idle
        callbacks["on_activity"] = on_activity
        callbacks["on_exit"] = on_exit
        callbacks["on_tick"] = on_tick
        callbacks["idle_poll_backoff_allowed"] = idle_poll_backoff_allowed

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[attr-defined]
    await registry.observe_required_terminal(
        session_id, "claude", "main", instance, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
    )
    return callbacks, statuses, pollers, registry


async def _observe_native_with_real_poller(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    *,
    program_status_path: Path | None = None,
    instance: TerminalInstance | None = None,
    published: list[tuple[str, str | None]] | None = None,
    inferred_edges: list[tuple[str, str | None]] | None = None,
    accepts_inferred_status: bool = True,
    background_publisher: Callable[[str, bool], None] | None = None,
) -> tuple[Callable[[], None], list[str], SessionResourceRegistry, Path]:
    """Observe a Claude terminal with a real poller and caller-written status file.

    :param program_status_path: A PTY relay's OSC status report for the terminal, if any.
    :param instance: Terminal to observe; a fresh test terminal when ``None``.
    :param published: Collects each published ``(status, blocked_on)`` edge.
    :param inferred_edges: Collects the edges among them published as pane-inferred.
    :param accepts_inferred_status: Whether the server accepts pane-inferred edges.
    """
    config_dir = tmp_path / "claude"
    status_file = config_dir / "sessions" / "123.json"
    status_file.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "bridges"
    )
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    if instance is None:
        instance = make_test_terminal_instance("claude", "main", tmp_path)
    if program_status_path is not None:
        from omnigent.terminals.program_status import ProgramStatusReader

        instance.program_status = ProgramStatusReader(program_status_path)
    terminal_registry._by_conversation.setdefault(session_id, {})[("claude", "main")] = instance
    watcher = Mock()
    monkeypatch.setattr(instance, "start_idle_watcher_thread", watcher)
    monkeypatch.setattr(instance, "pane_pid_sync", lambda: 123)
    statuses: list[str] = []

    def _publish(
        _sid: str, status: str, reason: str | None = None, *, inferred: bool = False
    ) -> None:
        statuses.append(status)
        if published is not None:
            published.append((status, reason))
        if inferred_edges is not None and inferred:
            inferred_edges.append((status, reason))

    registry.set_session_status_publisher(
        _publish, accepts_inferred_status=lambda: accepts_inferred_status
    )
    if background_publisher is not None:
        registry.set_session_background_publisher(background_publisher)
    await registry.observe_required_terminal(
        session_id, "claude", "main", instance, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
    )
    return watcher.call_args.kwargs["on_tick"], statuses, registry, status_file


@pytest.mark.asyncio
@pytest.mark.parametrize("closing", ["terminal", "session"])
async def test_closing_a_shell_reporting_terminal_clears_its_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, closing: str
) -> None:
    """
    Closing a Claude terminal, or cleaning up its session, clears its background flag.

    Neither path runs the pane's exit callback, and nothing else would report the
    shells ending with the pane. A watcher read that lands after the close
    cannot set the flag again.
    """
    session_id = "conv_close_shells"
    reports: list[bool] = []
    on_tick, _statuses, registry, status_file = await _observe_native_with_real_poller(
        tmp_path,
        monkeypatch,
        session_id,
        background_publisher=lambda _session_id, running: reports.append(running),
    )
    record = {
        "pid": 123,
        "sessionId": "claude-close-shells",
        "kind": "interactive",
        "status": "shell",
        "statusUpdatedAt": 1000,
    }
    status_file.write_text(json.dumps(record), encoding="utf-8")
    on_tick()
    await asyncio.sleep(0)
    assert reports == [True]
    late_report = registry._status_pollers[session_id]._on_background
    assert callable(late_report)

    if closing == "terminal":
        assert await registry.close_terminal(session_id, "terminal_claude_main")
    else:
        await registry.cleanup_session(session_id)
    await asyncio.sleep(0)
    # A read that passed the poller's checks before the close publishes after it.
    late_report(True)
    await asyncio.sleep(0)

    assert reports == [True, False]


@pytest.mark.asyncio
async def test_closing_a_terminal_spares_a_replacement_launched_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A Claude terminal launched while the old one shuts down keeps its status poller.

    The registry frees the slot before the old pane finishes closing, so a
    replacement can be observed in between; the close retires only its own poller.
    """
    session_id = "conv_close_replaced"
    _, _, pollers, registry = await _observe_native_with_fake_poller(tmp_path, session_id)
    terminals = registry.terminal_registry
    old = terminals._by_conversation[session_id][("claude", "main")]
    shutdown_started = asyncio.Event()
    finish_shutdown = asyncio.Event()

    async def slow_close() -> None:
        shutdown_started.set()
        await finish_shutdown.wait()

    monkeypatch.setattr(old, "close", slow_close)
    closing = asyncio.create_task(registry.close_terminal(session_id, "terminal_claude_main"))
    await asyncio.wait_for(shutdown_started.wait(), timeout=5.0)
    replacement = make_test_terminal_instance("claude", "main", tmp_path / "replacement")
    monkeypatch.setattr(replacement, "start_idle_watcher_thread", lambda *_args, **_kwargs: None)
    terminals._by_conversation.setdefault(session_id, {})[("claude", "main")] = replacement
    await registry.observe_required_terminal(
        session_id, "claude", "main", replacement, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
    )
    finish_shutdown.set()

    assert await asyncio.wait_for(closing, timeout=5.0)
    assert pollers[0].retired and not pollers[1].retired
    assert registry._status_pollers[session_id] is pollers[1]


@pytest.mark.asyncio
async def test_claude_native_wires_status_poller_tick(tmp_path: Path) -> None:
    """The claude-native watcher is wired with an ``on_tick`` that drives
    the status-file poller."""
    callbacks, _statuses, pollers, _registry = await _observe_native_with_fake_poller(
        tmp_path, "conv_tick"
    )
    assert len(pollers) == 1
    on_tick = callbacks["on_tick"]
    assert callable(on_tick)
    on_tick()
    on_tick()
    assert pollers[0].ticks == 2


@pytest.mark.asyncio
async def test_claude_native_backoff_predicate_tracks_file_idle(tmp_path: Path) -> None:
    """Native idle-poll backoff is gated on the status file's idle reading.

    While the file owns the session's status the predicate holds the base
    cadence until Claude itself reads idle, so a quiet-but-working pane never
    delays the file-driven turn edge. Without the file, pane quiescence alone
    governs backoff.
    """
    callbacks, _statuses, pollers, _registry = await _observe_native_with_fake_poller(
        tmp_path, "conv_backoff"
    )
    allowed = callbacks["idle_poll_backoff_allowed"]
    assert callable(allowed)
    poller = pollers[0]

    # File unresolved: pane quiescence governs, so backoff is allowed.
    poller.active = False
    poller.reports_idle = False
    assert allowed()

    # File owns status while Claude runs (or is unknown): hold the base cadence.
    poller.active = True
    poller.reports_idle = False
    assert not allowed()

    # File owns status and Claude reads idle: allow backoff.
    poller.reports_idle = True
    assert allowed()


@pytest.mark.asyncio
async def test_non_claude_native_terminal_has_no_idle_poll_backoff_gate(
    tmp_path: Path,
) -> None:
    """Only claude-native wires the status-file backoff gate.

    Other native roles have no status file to arbitrate their turn edge, so
    the watcher receives no backoff predicate and pane quiescence alone
    governs their polling.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    registry.set_session_status_publisher(lambda *_args: None)
    registry.set_terminal_exit_publisher(lambda *_args: None)
    instance = make_test_terminal_instance("codex", "main", tmp_path)
    terminal_registry._by_conversation.setdefault("conv_codex_gate", {})[("codex", "main")] = (
        instance
    )
    captured: dict[str, object] = {"backoff": "unset"}

    def _capture_watcher(
        *_args: object, idle_poll_backoff_allowed: object | None = None, **_kwargs: object
    ) -> None:
        captured["backoff"] = idle_poll_backoff_allowed

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    await registry.observe_required_terminal(
        "conv_codex_gate", "codex", "main", instance, resource_role=CODEX_NATIVE_TERMINAL_ROLE
    )
    assert captured["backoff"] is None


@pytest.mark.asyncio
async def test_pane_publishes_no_status_while_the_file_owns_it(tmp_path: Path) -> None:
    """An active file poller is the only status source; the pane publishes none.

    Claude redraws its prompt after a turn and blinks a cursor, so the pane
    keeps changing once the file has already said ``idle``. Letting both
    publish is what made that redraw contradict the file and needed a
    freshness window to arbitrate — so while the file is readable it decides,
    and the pane's edges are dropped.
    """
    callbacks, statuses, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path, "conv_file_owns"
    )
    poller = pollers[0]
    poller.active = True

    initial_activity = registry.session_activity_epoch("conv_file_owns")
    poller.emit("running")
    callbacks["on_activity"]()  # pane redraws mid-turn — no second edge
    await asyncio.sleep(0)
    assert statuses == ["running"]

    poller.emit("idle")
    callbacks["on_activity"]()  # post-turn prompt redraw is not a new turn
    callbacks["on_idle"]()  # nor does a quiet pane re-assert idle
    await asyncio.sleep(0)
    assert statuses == ["running", "idle"]

    assert registry.session_activity_epoch("conv_file_owns") > initial_activity


@pytest.mark.asyncio
async def test_parked_pane_stays_running_then_recovers_on_pane_death(tmp_path: Path) -> None:
    """A dialog keeps the session running; a dead pane still ends it.

    While Claude is parked on a prompt the pane is quiet but the turn is not
    over, and only the file knows that — so the quiet pane must not publish
    ``idle``. But a killed Claude leaves that ``waiting`` record behind, so
    pane death retires the poller and the PTY side owns the outcome. Without
    that, the session would spin forever.
    """
    callbacks, statuses, pollers, _registry = await _observe_native_with_fake_poller(
        tmp_path, "conv_parked"
    )
    poller = pollers[0]
    poller.active = True

    poller.emit("running", "permission prompt")
    callbacks["on_idle"]()  # pane quiet under the dialog — turn is NOT over
    await asyncio.sleep(0)
    assert statuses == ["running"]

    # Claude is killed at the prompt. Its file survives holding ``waiting``.
    callbacks["on_exit"]()
    assert poller.retired is True
    assert poller.active is False

    # The pane now owns status again, so the session can settle.
    callbacks["on_idle"]()
    await asyncio.sleep(0)
    assert statuses == ["running", "idle"]


@pytest.mark.asyncio
async def test_hook_status_resyncs_watcher_dedup(tmp_path: Path) -> None:
    """A forwarder's hook-derived edge rebases the shared dedup baseline.

    ``Stop`` → ``idle`` is posted to the server by the claude-native forwarder,
    bypassing this watcher. Adopting it as the baseline is what makes the pair
    idempotent: the file's own ``idle`` lands on the same edge and is collapsed,
    so the two agree regardless of which arrives first.
    """
    callbacks, statuses, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path, "conv_resync"
    )
    poller = pollers[0]
    on_activity = callbacks["on_activity"]
    assert callable(on_activity)
    on_activity()
    assert registry.session_activity_epoch("conv_resync") == 0
    assert not registry.session_turn_is_active("conv_resync")
    poller.active = True

    poller.emit("running")
    await asyncio.sleep(0)
    assert statuses == ["running"]
    assert registry.session_activity_epoch("conv_resync") > 0
    assert registry.session_turn_is_active("conv_resync")

    # The forwarder posts Stop → idle straight to the server.
    registry.note_external_session_status("conv_resync", "idle")
    assert not registry.session_turn_is_active("conv_resync")

    # The file catches up moments later with the same edge — deduped away, so
    # the user sees one idle rather than a flicker.
    poller.emit("idle")
    await asyncio.sleep(0)
    assert statuses == ["running"]

    # Next turn: the file reports work again and must publish.
    poller.emit("running")
    await asyncio.sleep(0)
    assert statuses == ["running", "running"]
    del callbacks


@pytest.mark.asyncio
@pytest.mark.parametrize("intervening_event", ["none", "failed-hook", "idle-hook", "new-turn"])
@pytest.mark.parametrize("with_detail", [False, True])
async def test_queued_fallback_failure_preserves_newer_turn_state(
    tmp_path: Path,
    intervening_event: str,
    with_detail: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A pending watcher failure must not replace a hook or end a newer turn."""
    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    session_id = "conv_queued_failure"
    failures: list[tuple[str, str]] = []
    _, statuses, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path, session_id, failure_publisher=lambda sid, detail: failures.append((sid, detail))
    )
    poller = pollers[0]
    poller.emit("running")
    await asyncio.sleep(0)
    poller._last = SimpleNamespace(state="error")
    if with_detail:
        poller.emit_failure("API Error: 499")
    else:
        poller.emit("failed")
    poller._last = SimpleNamespace(state="blocked")
    if intervening_event != "none":
        registry.note_external_session_status(
            session_id, "idle" if intervening_event == "idle-hook" else "failed"
        )
    if intervening_event == "new-turn":
        registry.note_session_turn_started(session_id)
    await asyncio.sleep(0)
    assert statuses == (
        ["running", "failed"] if intervening_event == "none" and not with_detail else ["running"]
    )
    assert failures == (
        [(session_id, "API Error: 499")] if intervening_event == "none" and with_detail else []
    )
    assert registry.session_turn_is_active(session_id) == (intervening_event == "new-turn")

    rows = [
        r.getMessage()
        for r in caplog.records
        if str(r.msg).startswith("Claude native status published:")
        and "status=failed" in r.getMessage()
    ]
    assert len(rows) == (1 if intervening_event == "none" else 0)
    if rows:
        assert "source=osc replay=False raw=error" in rows[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason", "with_detail"),
    [
        ("running", None, False),
        ("running", "permission prompt", False),
        ("idle", None, False),
        ("failed", None, False),
        ("failed", None, True),
    ],
)
@pytest.mark.parametrize("replacement", [False, True], ids=["removed", "replaced"])
@pytest.mark.parametrize("queued_first", [False, True], ids=["late-read", "queued-read"])
async def test_old_terminal_status_cannot_change_its_successor(
    tmp_path: Path,
    status: str,
    reason: str | None,
    with_detail: bool,
    replacement: bool,
    queued_first: bool,
) -> None:
    """A stale watcher must not publish or change activity after its terminal leaves."""
    session_id = "conv_terminal_replaced"
    failures: list[tuple[str, str]] = []
    _, statuses, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path, session_id, failure_publisher=lambda sid, detail: failures.append((sid, detail))
    )
    poller = pollers[0]
    poller.emit("running")
    await asyncio.sleep(0)

    def emit() -> None:
        if with_detail:
            poller.emit_failure("API Error: 499")
        else:
            poller.emit(status, reason)

    if queued_first:
        emit()
    terminals = registry._terminal_registry
    assert terminals is not None
    if replacement:
        terminals._by_conversation[session_id][("claude", "main")] = make_test_terminal_instance(
            "claude", "main", tmp_path / "replacement"
        )
        registry.note_session_turn_started(session_id)
    else:
        terminals._by_conversation[session_id].pop(("claude", "main"))
        registry.note_external_session_status(session_id, "idle")
    current_epoch = registry.session_activity_epoch(session_id)
    if not queued_first:
        emit()
    await asyncio.sleep(0)
    assert statuses == ["running"]
    assert failures == []
    assert registry.session_turn_is_active(session_id) is replacement
    assert registry.session_activity_epoch(session_id) == current_epoch


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_change", ["none", "removed", "replaced"])
@pytest.mark.parametrize("queued_first", [False, True], ids=["late-read", "queued-read"])
async def test_a_replaced_terminal_cannot_report_background_shells(
    tmp_path: Path, terminal_change: str, queued_first: bool
) -> None:
    """
    An old terminal's background-shell report cannot change its replacement's.

    A terminal that closed with no replacement still clears its own flag.
    """
    reports: list[bool] = []
    _, _, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path,
        "conv_background_replaced",
        background_publisher=lambda _session_id, running: reports.append(running),
    )
    on_background = pollers[0].on_background
    assert callable(on_background)
    if queued_first:
        on_background(False)
    terminals = registry.terminal_registry
    if terminal_change == "replaced":
        terminals._by_conversation["conv_background_replaced"][("claude", "main")] = (
            make_test_terminal_instance("claude", "main", tmp_path / "replacement")
        )
    elif terminal_change == "removed":
        closed = terminals._by_conversation["conv_background_replaced"].pop(("claude", "main"))
        closed.running = False
    if not queued_first:
        on_background(False)
    await asyncio.sleep(0)
    assert reports == ([] if terminal_change == "replaced" else [False])


@pytest.mark.asyncio
async def test_a_transferred_terminal_clears_the_source_flag_for_good(tmp_path: Path) -> None:
    """
    Moving a running pane to another session clears the source session's flag.

    A report the source's watcher had queued before the move cannot restore it,
    and the target's own watcher reports for the target.
    """
    reports: list[tuple[str, bool]] = []
    _, _, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path,
        "conv_source",
        background_publisher=lambda session_id, running: reports.append((session_id, running)),
    )
    source_report = pollers[0].on_background
    assert callable(source_report)
    source_report(True)

    moved = await registry.transfer_terminal("conv_source", "conv_target", "terminal_claude_main")
    await asyncio.sleep(0)

    assert moved is not None
    assert reports == [("conv_source", False)]
    target_report = pollers[-1].on_background
    assert callable(target_report) and target_report is not source_report
    source_report(True)
    target_report(True)
    await asyncio.sleep(0)
    assert reports == [("conv_source", False), ("conv_target", True)]


@pytest.mark.asyncio
async def test_moving_another_terminal_leaves_the_claude_flag_with_the_source(
    tmp_path: Path,
) -> None:
    """Moving a session's other terminal keeps its Claude pane's flag and status poller."""
    reports: list[tuple[str, bool]] = []
    _, _, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path,
        "conv_source",
        background_publisher=lambda session_id, running: reports.append((session_id, running)),
    )
    registry.terminal_registry._by_conversation["conv_source"][("bash", "main")] = (
        make_test_terminal_instance("bash", "main", tmp_path / "bash")
    )

    moved = await registry.transfer_terminal("conv_source", "conv_target", "terminal_bash_main")
    await asyncio.sleep(0)

    assert moved is not None
    assert reports == []
    assert registry._status_pollers["conv_source"] is pollers[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_change", ["none", "removed", "replaced"])
@pytest.mark.parametrize("queued_first", [False, True], ids=["late-read", "queued-read"])
async def test_terminal_activity_and_ticks_require_the_observed_instance(
    tmp_path: Path, terminal_change: str, queued_first: bool
) -> None:
    """Old watcher callbacks cannot wake a removed session or inspect its replacement."""
    session_id = "conv_activity_replaced"
    activity: list[str] = []
    callbacks, _, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path, session_id, lambda _session_id, terminal_id: activity.append(terminal_id)
    )
    poller = pollers[0]
    poller.active = True
    on_activity, on_tick = callbacks["on_activity"], callbacks["on_tick"]
    assert callable(on_activity) and callable(on_tick)
    if queued_first:
        on_activity()
    terminals = registry.terminal_registry
    if terminal_change == "replaced":
        terminals._by_conversation[session_id][("claude", "main")] = make_test_terminal_instance(
            "claude", "main", tmp_path / "replacement"
        )
    elif terminal_change == "removed":
        terminals._by_conversation[session_id].pop(("claude", "main"))
    if not queued_first:
        on_activity()
    on_tick()
    await asyncio.sleep(0)
    assert activity == (["terminal_claude_main"] if terminal_change == "none" else [])
    assert poller.ticks == (1 if terminal_change == "none" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "poll_before_stop", [False, True], ids=["busy-read-after-stop", "busy-read-before-stop"]
)
async def test_queued_turn_republishes_running_after_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, poll_before_stop: bool
) -> None:
    """A prior turn's Stop must not leave a queued turn reported as idle."""
    session_id = "conv_queued_status"
    on_tick, statuses, registry, status_file = await _observe_native_with_real_poller(
        tmp_path, monkeypatch, session_id
    )
    record = {
        "pid": 123,
        "sessionId": "claude-queued-status",
        "kind": "interactive",
        "status": "busy",
        "statusUpdatedAt": 1000,
    }
    status_file.write_text(json.dumps(record), encoding="utf-8")
    initial_mtime_ns = status_file.stat().st_mtime_ns

    on_tick()
    await asyncio.sleep(0)
    assert statuses == ["running"]
    assert registry.session_turn_is_active(session_id)

    # The queued turn overwrites idle before the real poller gets another tick.
    for status, updated_at in [("idle", 2000), ("busy", 3000)]:
        status_file.write_text(
            json.dumps({**record, "status": status, "statusUpdatedAt": updated_at}),
            encoding="utf-8",
        )
    next_mtime_ns = initial_mtime_ns + 1_000_000_000
    os.utime(status_file, ns=(next_mtime_ns, next_mtime_ns))
    if poll_before_stop:
        on_tick()
        await asyncio.sleep(0)
        assert statuses == ["running"]

    # The forwarder posts the previous turn's Stop directly to the server.
    registry.note_external_session_status(session_id, "idle")
    assert not registry.session_turn_is_active(session_id)

    on_tick()
    await asyncio.sleep(0)
    assert statuses == ["running", "running"]
    assert registry.session_turn_is_active(session_id)

    on_tick()
    await asyncio.sleep(0)
    assert statuses == ["running", "running"]

    # The queued turn's own Stop and idle file still produce one completion.
    registry.note_external_session_status(session_id, "idle")
    status_file.write_text(
        json.dumps({**record, "status": "idle", "statusUpdatedAt": 4000}),
        encoding="utf-8",
    )
    final_mtime_ns = next_mtime_ns + 1_000_000_000
    os.utime(status_file, ns=(final_mtime_ns, final_mtime_ns))
    on_tick()
    await asyncio.sleep(0)
    assert statuses == ["running", "running"]
    assert not registry.session_turn_is_active(session_id)


_CLAUDE_WORKING_PANE = """\
❯ summarize the repository
● Reading the files
✻ Recombobulating… (16s · ↓ 27 tokens)
──────────────────────────────────────────
❯\u00a0
──────────────────────────────────────────
  ⏸ manual mode on · ? for shortcuts
"""
_CLAUDE_NOTICE_PANE = """\
❯ summarize the repository
●
✻ Recombobulating… (31s · ↓ 27 tokens)
▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔
   What's new in Claude Code
   Press Enter to continue
"""
# Input modes Claude Code 2.1.295 drew mid-reply, with the input box still in use.
_CLAUDE_SHELL_MODE_PANE = """\
● word0 word1 word2
* Jitterbugging… (23s · ↓ 40 tokens)
──────────────────────────────────────────
!\u00a0
──────────────────────────────────────────
  ! for shell mode
"""
_CLAUDE_HISTORY_SEARCH_PANE = """\
● word0 word1 word2
✢ Jitterbugging… (29s · ↓ 50 tokens)
──────────────────────────────────────────
  Search prompts · everywhere
                      ╭──────────────────╮
                      │ Write a reply.   │
  ❯ 24s ago  Write …  ╰──────────────────╯
  ╭──────────────────────────────────────╮
  │ ⌕ Filter history…                    │
  ╰──────────────────────────────────────╯
  ↑/↓ to navigate · Enter to use · Esc to cancel · ctrl+s to scope
"""
# A 28-column pane, where the footer tip and a draft both wrap.
_CLAUDE_NARROW_DRAFT_PANE = """\
  word42 word43 word44
· Jitterbugging… (45s)
  ⎿ \u00a0Tip: Use /btw to ask a
     quick side question
     without interrupting
     Claude's current work
────────────────────────────
❯\u00a0please also summarize
  the follow-up items
  afterwards
────────────────────────────
  ⏵⏵ auto mode on
"""


class _HiddenInputBoxSession:
    """A Claude terminal under a real poller, driven by a fake clock and pane."""

    def __init__(
        self,
        tick: Callable[[], None],
        instance: TerminalInstance,
        registry: SessionResourceRegistry,
        status_file: Path,
        published: list[tuple[str, str | None]],
        inferred_edges: list[tuple[str, str | None]],
        clock: dict[str, float],
    ) -> None:
        self.registry = registry
        self.published = published
        self.inferred_edges = inferred_edges
        self._tick = tick
        self._instance = instance
        self._status_file = status_file
        self._clock = clock

    def write_claude_status(self, status: str, waiting_for: str | None = None) -> None:
        record = {"pid": 123, "sessionId": "claude-hidden", "kind": "interactive"}
        record |= {"status": status, "statusUpdatedAt": int(self._clock["now"] * 1000)}
        if waiting_for is not None:
            record["waitingFor"] = waiting_for
        previous_mtime_ns = (
            self._status_file.stat().st_mtime_ns if self._status_file.exists() else 0
        )
        self._status_file.write_text(json.dumps(record), encoding="utf-8")
        modified = max(previous_mtime_ns, self._status_file.stat().st_mtime_ns) + 1_000_000_000
        os.utime(self._status_file, ns=(modified, modified))

    async def tick_at(self, now: float, pane: str, *, drain: bool = True) -> None:
        self._clock["now"] = now
        self._instance._remember_pane_snapshot(pane)
        self._tick()
        if drain:
            await asyncio.sleep(0)


async def _hidden_input_box_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    session_id: str,
    *,
    during_probe: Callable[[], None] | None = None,
    accepts_inferred_status: bool = True,
) -> _HiddenInputBoxSession:
    """Observe a Claude terminal whose input-box probe can run *during_probe*."""
    clock = {"now": 100.0}
    monkeypatch.setattr("omnigent.runner.resource_registry._monotonic", lambda: clock["now"])
    if during_probe is not None:
        import omnigent.harnesses.claude_native.bridge as claude_bridge

        real_probe = claude_bridge.claude_pane_input_box_shown

        def probe(pane: str) -> bool:
            shown = real_probe(pane)
            during_probe()
            return shown

        monkeypatch.setattr(claude_bridge, "claude_pane_input_box_shown", probe)
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    published: list[tuple[str, str | None]] = []
    inferred_edges: list[tuple[str, str | None]] = []
    on_tick, _statuses, registry, status_file = await _observe_native_with_real_poller(
        tmp_path,
        monkeypatch,
        session_id,
        instance=instance,
        published=published,
        inferred_edges=inferred_edges,
        accepts_inferred_status=accepts_inferred_status,
    )
    return _HiddenInputBoxSession(
        on_tick, instance, registry, status_file, published, inferred_edges, clock
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "poll_before_idle_edge", [False, True], ids=["edge-then-poll", "poll-then-edge"]
)
@pytest.mark.parametrize("status_source", ["status_file", "osc"])
async def test_stop_leaving_a_background_agent_settles_a_busy_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    poll_before_idle_edge: bool,
    status_source: str,
) -> None:
    """A Stop that leaves a background agent running settles the turn as waiting.

    Claude keeps its status file busy and its OSC report working for the agent's
    lifetime, so the idle edge's resync must republish waiting rather than running
    or leave the forwarded idle standing, and so must a restarted runner; a
    blocking Stop hook's continuation or the next prompt's turn reports running.
    """
    from omnigent.harnesses.claude_native.bridge import (
        bridge_dir_for_conversation_id,
        record_hook_event,
    )

    session_id = "conv_background_agent"
    claude_session_id = "claude-background-agent"
    report: Path | None = None
    if status_source == "osc":
        report = tmp_path / "program-status.json"
        report.write_text(
            json.dumps(
                {
                    "relay_pid": os.getpid(),
                    "pid": 123,
                    "status": {"state": "working", "app": "claude-code"},
                }
            )
        )
    on_tick, statuses, registry, status_file = await _observe_native_with_real_poller(
        tmp_path, monkeypatch, session_id, program_status_path=report
    )
    bridge_dir = bridge_dir_for_conversation_id(session_id)

    def hook(event_name: str, **fields: object) -> None:
        record_hook_event(
            bridge_dir, {"hook_event_name": event_name, "session_id": claude_session_id, **fields}
        )

    async def tick() -> None:
        on_tick()
        await asyncio.sleep(0)

    async def stop_leaving_the_agent_running() -> None:
        hook(
            "Stop",
            transcript_path=str(transcript),
            background_tasks=[
                {"id": "a1", "type": "subagent", "status": "running", "description": "Audit"},
                {"id": "s1", "type": "shell", "status": "running", "command": "sleep 9"},
            ],
        )
        if poll_before_idle_edge:
            await tick()
        registry.note_external_session_status(session_id, "idle")
        await tick()
        await tick()
        assert not registry.session_turn_is_active(session_id)
        assert registry.session_has_background_agents(session_id)
        assert registry.session_background_agents(session_id) == [
            {"id": "a1", "type": "subagent", "status": "running", "description": "Audit"}
        ]

    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        '{"type": "user", "message": {"content": "go"}}\n'
        '{"type": "assistant", "message": {"content": []}}\n',
        encoding="utf-8",
    )
    record = {"pid": 123, "sessionId": claude_session_id, "kind": "interactive", "status": "busy"}
    status_file.write_text(json.dumps(record), encoding="utf-8")
    hook("UserPromptSubmit")
    await tick()
    assert statuses == ["running"]

    await stop_leaving_the_agent_running()
    # The forwarded idle overwrites a waiting edge already sent, so it is resent.
    settled = (
        ["running", "waiting", "waiting"] if poll_before_idle_edge else ["running", "waiting"]
    )
    assert statuses == settled

    restarted_tick, restarted_statuses, restarted, _ = await _observe_native_with_real_poller(
        tmp_path, monkeypatch, session_id, program_status_path=report
    )
    restarted_tick()
    await asyncio.sleep(0)
    assert restarted_statuses == ["waiting"]
    assert restarted.session_has_background_agents(session_id)

    feedback = {
        "type": "user",
        "isMeta": True,
        "message": {"content": "Stop hook feedback:\nwait"},
    }
    with transcript.open("a", encoding="utf-8") as transcript_file:
        transcript_file.write(json.dumps(feedback) + "\n")
    await tick()
    assert statuses == [*settled, "running"]
    assert registry.session_turn_is_active(session_id)
    assert not registry.session_has_background_agents(session_id)
    assert registry.session_background_agents(session_id) == []

    with transcript.open("a", encoding="utf-8") as transcript_file:
        transcript_file.write('{"type": "assistant", "message": {"content": []}}\n')
    await stop_leaving_the_agent_running()
    hook("UserPromptSubmit")
    await tick()
    assert registry.session_turn_is_active(session_id)
    assert not registry.session_has_background_agents(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "file_settles_before_idle_edge", [False, True], ids=["edge-then-file", "file-then-edge"]
)
async def test_stop_leaving_only_a_background_shell_settles_a_working_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_settles_before_idle_edge: bool
) -> None:
    """A Stop that leaves only a background shell running settles the turn as idle.

    Claude's OSC report stays working while the shell runs, but its status file
    says ``shell`` once the turn ends, so the session reads idle with the shell
    reported as background work, and so does a restarted runner; the next prompts run.
    """
    import omnigent.harnesses.claude_native.status_file as status_file_module
    from omnigent.harnesses.claude_native.bridge import (
        bridge_dir_for_conversation_id,
        record_hook_event,
    )
    from omnigent.harnesses.claude_native.status_file import SessionStatus

    session_id = "conv_background_shell"
    claude_session_id = "claude-background-shell"
    report = tmp_path / "program-status.json"
    report.write_text(
        json.dumps(
            {
                "relay_pid": os.getpid(),
                "pid": 123,
                "status": {"state": "working", "app": "claude-code"},
            }
        )
    )
    background: list[bool] = []
    on_tick, statuses, registry, status_file = await _observe_native_with_real_poller(
        tmp_path,
        monkeypatch,
        session_id,
        program_status_path=report,
        background_publisher=lambda _session_id, running: background.append(running),
    )
    bridge_dir = bridge_dir_for_conversation_id(session_id)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        '{"type": "user", "message": {"content": "go"}}\n'
        '{"type": "assistant", "message": {"content": []}}\n',
        encoding="utf-8",
    )

    def hook(event_name: str, **fields: object) -> None:
        record_hook_event(
            bridge_dir, {"hook_event_name": event_name, "session_id": claude_session_id, **fields}
        )

    def write_status(status: str) -> None:
        previous = status_file.stat().st_mtime if status_file.exists() else None
        record = {"pid": 123, "sessionId": claude_session_id, "kind": "interactive"}
        status_file.write_text(json.dumps({**record, "status": status}), encoding="utf-8")
        if previous is not None:
            mtime = max(status_file.stat().st_mtime, previous + 1)
            os.utime(status_file, (mtime, mtime))

    async def tick() -> None:
        on_tick()
        await asyncio.sleep(0)

    shell_tasks = [{"id": "s1", "type": "shell", "status": "running", "command": "sleep 9"}]
    write_status("busy")
    registry.note_session_turn_started(session_id)
    hook("UserPromptSubmit")
    await tick()
    assert statuses == ["running"]

    # Claude runs Stop hooks inside its turn, so the file reads busy until they finish.
    hook("Stop", transcript_path=str(transcript), background_tasks=shell_tasks)
    if file_settles_before_idle_edge:
        write_status("shell")
        await tick()
        # The Stop hook, not the file, ends a prompted turn.
        assert registry.session_turn_is_active(session_id)
        registry.note_external_session_status(session_id, "idle")
    else:
        registry.note_external_session_status(session_id, "idle")
        await tick()
        write_status("shell")
    await tick()
    await tick()
    assert registry._published_status_edge(session_id) == ("idle", None)
    assert not registry.session_turn_is_active(session_id)
    assert not registry.session_has_background_agents(session_id)
    # A resync re-reports the flag.
    assert set(background) == {True}

    restarted_background: list[bool] = []
    restarted_tick, restarted_statuses, restarted, _ = await _observe_native_with_real_poller(
        tmp_path,
        monkeypatch,
        session_id,
        program_status_path=report,
        background_publisher=lambda _session_id, running: restarted_background.append(running),
    )
    restarted_tick()
    await asyncio.sleep(0)
    assert restarted_statuses == ["idle"]
    assert restarted_background == [True]
    assert not restarted.session_turn_is_active(session_id)

    settled = list(statuses)
    registry.note_session_turn_started(session_id)
    await tick()
    write_status("busy")
    await tick()
    assert statuses == [*settled, "running"]
    assert registry.session_turn_is_active(session_id)

    async def end_turn_while_the_file_is_busy() -> None:
        write_status("busy")
        await tick()
        hook("Stop", transcript_path=str(transcript), background_tasks=shell_tasks)
        registry.note_external_session_status(session_id, "idle")

    # A busy read replayed after Stop reopens the turn. The file's next shell may
    # predate a prompt sent after that replay, before it, or during the file read.
    await end_turn_while_the_file_is_busy()
    await tick()
    write_status("shell")
    registry.note_session_turn_started(session_id)
    await tick()
    assert statuses[-1] == "running"
    assert registry.session_turn_is_active(session_id)

    await end_turn_while_the_file_is_busy()
    registry.note_session_turn_started(session_id)
    await tick()
    write_status("shell")
    await tick()
    assert statuses[-1] == "running"
    assert registry.session_turn_is_active(session_id)

    await end_turn_while_the_file_is_busy()
    await tick()
    read_session_status = status_file_module.read_session_status

    def read_as_a_prompt_arrives(path: Path) -> SessionStatus | None:
        registry.note_session_turn_started(session_id)
        return read_session_status(path)

    with monkeypatch.context() as patch:
        patch.setattr(status_file_module, "read_session_status", read_as_a_prompt_arrives)
        write_status("shell")
        await tick()
    assert statuses[-1] == "running"
    assert registry.session_turn_is_active(session_id)

    await end_turn_while_the_file_is_busy()
    await tick()
    write_status("shell")
    await tick()
    assert statuses[-1] == "idle"
    assert not registry.session_turn_is_active(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("claude_status", "waiting_for", "expected_reason"),
    [
        ("busy", None, "terminal prompt"),
        # Claude's own reason already tells the person where to look.
        ("waiting", "dialog open", "dialog open"),
    ],
)
async def test_running_turn_with_hidden_input_box_points_chat_at_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    claude_status: str,
    waiting_for: str | None,
    expected_reason: str,
) -> None:
    """A surface Claude does not report must not leave chat on a bare spinner."""
    session = await _hidden_input_box_session(tmp_path, monkeypatch, "conv_hidden_input_box")
    published = session.published
    session.write_claude_status(claude_status, waiting_for)

    await session.tick_at(100.0, _CLAUDE_WORKING_PANE)
    await session.tick_at(130.0, _CLAUDE_WORKING_PANE)
    assert published == [("running", waiting_for)]

    # A shorter hidden spell restarts the delay once the box returns.
    await session.tick_at(131.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(140.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(141.0, _CLAUDE_WORKING_PANE)
    await session.tick_at(142.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(156.0, _CLAUDE_NOTICE_PANE)
    assert published == [("running", waiting_for)]

    await session.tick_at(157.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(160.0, _CLAUDE_NOTICE_PANE)
    assert published[-1] == ("running", expected_reason)
    assert len(published) == (2 if expected_reason == "terminal prompt" else 1)

    # Answering the prompt restores the input box, and chat drops the alert.
    await session.tick_at(161.0, _CLAUDE_WORKING_PANE)
    assert published[-1] == ("running", waiting_for)
    assert session.registry.session_turn_is_active("conv_hidden_input_box")
    # Only pane-inferred edges are marked, so the server never lets them reopen a turn.
    assert session.inferred_edges == (
        [("running", "terminal prompt"), ("running", None)] if waiting_for is None else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pane",
    [_CLAUDE_SHELL_MODE_PANE, _CLAUDE_HISTORY_SEARCH_PANE, _CLAUDE_NARROW_DRAFT_PANE],
    ids=["shell-mode", "history-search", "narrow-wrapped"],
)
async def test_input_box_in_another_mode_raises_no_terminal_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pane: str
) -> None:
    """A person typing in shell mode, the history search or a narrow pane is not blocked."""
    session_id = "conv_hidden_input_mode"
    session = await _hidden_input_box_session(tmp_path, monkeypatch, session_id)
    session.write_claude_status("busy")
    for now in (100.0, 116.0, 140.0):
        await session.tick_at(now, pane)
    assert session.published == [("running", None)]

    # A real hidden prompt still alerts, and switching to this mode clears it.
    await session.tick_at(141.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(156.0, _CLAUDE_NOTICE_PANE)
    assert session.published[-1] == ("running", "terminal prompt")
    await session.tick_at(157.0, pane)
    assert session.published[1:] == [("running", "terminal prompt"), ("running", None)]
    assert session.registry.session_turn_is_active(session_id)


@pytest.mark.asyncio
async def test_hidden_input_box_without_structured_status_publishes_no_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pane inference owns status when Claude reports none, so no alert is inferred."""
    session = await _hidden_input_box_session(tmp_path, monkeypatch, "conv_hidden_fallback")
    session.registry.note_external_session_status("conv_hidden_fallback", "running")
    for now in (100.0, 116.0, 140.0):
        await session.tick_at(now, _CLAUDE_NOTICE_PANE)
    assert ("running", "terminal prompt") not in session.published
    assert session.registry.session_turn_is_active("conv_hidden_fallback")


@pytest.mark.asyncio
async def test_blank_pane_capture_raises_no_hidden_input_box_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A blank or missing capture says nothing about the input box."""
    session = await _hidden_input_box_session(tmp_path, monkeypatch, "conv_hidden_blank_capture")
    session.write_claude_status("busy")
    for now in (100.0, 116.0, 140.0):
        await session.tick_at(now, "")
    assert session.published == [("running", None)]


@pytest.mark.asyncio
async def test_server_without_inferred_status_support_gets_no_terminal_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older server could let an inferred edge reopen a finished turn, so none is sent."""
    session = await _hidden_input_box_session(
        tmp_path, monkeypatch, "conv_hidden_old_server", accepts_inferred_status=False
    )
    session.write_claude_status("busy")
    for now in (100.0, 116.0, 140.0):
        await session.tick_at(now, _CLAUDE_NOTICE_PANE)
    await session.tick_at(141.0, _CLAUDE_WORKING_PANE)
    assert session.published == [("running", None)]


@pytest.mark.asyncio
async def test_failed_input_box_probe_skips_only_that_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A probe that raises leaves the watcher running, so later reads raise and clear the alert."""
    session_id = "conv_hidden_probe_failure"
    failing = {"value": False}

    def fail_once() -> None:
        if failing["value"]:
            failing["value"] = False
            raise RuntimeError("pane probe failed")

    session = await _hidden_input_box_session(
        tmp_path, monkeypatch, session_id, during_probe=fail_once
    )
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    failing["value"] = True
    await session.tick_at(116.0, _CLAUDE_NOTICE_PANE)
    assert session.published == [("running", None)]
    await session.tick_at(117.0, _CLAUDE_NOTICE_PANE)
    assert session.published[-1] == ("running", "terminal prompt")

    failing["value"] = True
    await session.tick_at(118.0, _CLAUDE_WORKING_PANE)
    assert session.published[-1] == ("running", "terminal prompt")
    await session.tick_at(119.0, _CLAUDE_WORKING_PANE)
    assert session.published[1:] == [("running", "terminal prompt"), ("running", None)]
    assert session.registry.session_turn_is_active(session_id)


@pytest.mark.asyncio
async def test_reported_reason_replaces_hidden_input_box_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once Claude names what it waits on, that reason wins over the inferred one."""
    session = await _hidden_input_box_session(tmp_path, monkeypatch, "conv_hidden_reason")
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(116.0, _CLAUDE_NOTICE_PANE)
    assert session.published == [("running", None), ("running", "terminal prompt")]

    session.write_claude_status("waiting", "dialog open")
    for now in (117.0, 140.0, 170.0):
        await session.tick_at(now, _CLAUDE_NOTICE_PANE)
    assert session.published[2:] == [("running", "dialog open")]


@pytest.mark.asyncio
async def test_turn_ending_behind_hidden_input_box_alert_stays_idle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A finished turn has nothing to wait on, even while a notice hides the box."""
    session = await _hidden_input_box_session(tmp_path, monkeypatch, "conv_hidden_idle")
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(116.0, _CLAUDE_NOTICE_PANE)
    assert session.published[-1] == ("running", "terminal prompt")

    session.write_claude_status("idle")
    for now in (117.0, 140.0, 170.0):
        await session.tick_at(now, _CLAUDE_NOTICE_PANE)
    await session.tick_at(171.0, _CLAUDE_WORKING_PANE)
    assert session.published[2:] == [("idle", None)]
    assert not session.registry.session_turn_is_active("conv_hidden_idle")


@pytest.mark.asyncio
async def test_next_turn_gets_its_own_hidden_input_box_delay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn that starts between pane reads does not inherit the last turn's timer."""
    session_id = "conv_hidden_next_turn"
    session = await _hidden_input_box_session(tmp_path, monkeypatch, session_id)
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(114.0, _CLAUDE_NOTICE_PANE)
    assert session.published == [("running", None)]

    session.registry.note_external_session_status(session_id, "idle")
    session.registry.note_external_session_status(session_id, "running")
    await session.tick_at(115.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(129.0, _CLAUDE_NOTICE_PANE)
    assert ("running", "terminal prompt") not in session.published

    await session.tick_at(130.0, _CLAUDE_NOTICE_PANE)
    assert session.published[-1] == ("running", "terminal prompt")


# Status changes that can land between an inference and its delivery, with the edge each leaves.
_INTERVENING_STATUS_EDGES: dict[str, tuple[str, str | None]] = {
    "idle": ("idle", None),
    "failed": ("failed", None),
    "dialog-open": ("running", "dialog open"),
    "new-turn": ("running", None),
}


def _change_session_status(
    registry: SessionResourceRegistry, session_id: str, intervening: str
) -> None:
    if intervening == "dialog-open":
        registry._claim_status_edge(session_id, "running", "dialog open", explicit_activity=True)
    elif intervening == "new-turn":
        registry.note_external_session_status(session_id, "idle")
        registry.note_external_session_status(session_id, "running")
    else:
        registry.note_external_session_status(session_id, intervening)


@pytest.mark.asyncio
@pytest.mark.parametrize("intervening", list(_INTERVENING_STATUS_EDGES))
@pytest.mark.parametrize("alerting", [False, True], ids=["raise", "clear"])
async def test_status_change_during_input_box_probe_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intervening: str, alerting: bool
) -> None:
    """A status change that lands while the pane is probed is kept."""
    session_id = "conv_hidden_probe_race"
    armed = {"value": False}

    def change_status_mid_probe() -> None:
        if armed["value"]:
            armed["value"] = False
            _change_session_status(session.registry, session_id, intervening)

    session = await _hidden_input_box_session(
        tmp_path, monkeypatch, session_id, during_probe=change_status_mid_probe
    )
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    if alerting:
        await session.tick_at(116.0, _CLAUDE_NOTICE_PANE)
        assert session.published[-1] == ("running", "terminal prompt")
    published_before = len(session.published)

    armed["value"] = True
    await session.tick_at(117.0, _CLAUDE_WORKING_PANE if alerting else _CLAUDE_NOTICE_PANE)
    assert session.published[published_before:] == []
    expected_edge = _INTERVENING_STATUS_EDGES[intervening]
    assert session.registry._published_status_edge(session_id) == expected_edge


@pytest.mark.asyncio
@pytest.mark.parametrize("intervening", list(_INTERVENING_STATUS_EDGES))
@pytest.mark.parametrize("alerting", [False, True], ids=["raise", "clear"])
async def test_status_change_before_queued_alert_delivery_is_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, intervening: str, alerting: bool
) -> None:
    """A queued alert change is dropped when the status changes before it is delivered."""
    session_id = "conv_hidden_delivery_race"
    session = await _hidden_input_box_session(tmp_path, monkeypatch, session_id)
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    if alerting:
        await session.tick_at(116.0, _CLAUDE_NOTICE_PANE)
        assert session.published[-1] == ("running", "terminal prompt")
    published_before = len(session.published)

    await session.tick_at(
        117.0, _CLAUDE_WORKING_PANE if alerting else _CLAUDE_NOTICE_PANE, drain=False
    )
    _change_session_status(session.registry, session_id, intervening)
    await asyncio.sleep(0)
    assert session.published[published_before:] == []
    expected_edge = _INTERVENING_STATUS_EDGES[intervening]
    assert session.registry._published_status_edge(session_id) == expected_edge


@pytest.mark.asyncio
async def test_next_turn_clears_a_hidden_input_box_alert_applied_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An alert sent as a turn ends can reach chat in the next turn, which clears it at once."""
    session_id = "conv_hidden_late_alert"
    session = await _hidden_input_box_session(tmp_path, monkeypatch, session_id)
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(116.0, _CLAUDE_NOTICE_PANE)
    assert session.inferred_edges == [("running", "terminal prompt")]

    # A box still hidden in the new turn waits for that turn's own delay.
    _change_session_status(session.registry, session_id, "new-turn")
    for now in (117.0, 131.0):
        await session.tick_at(now, _CLAUDE_NOTICE_PANE)
    assert session.inferred_edges[1:] == [("running", None)]
    await session.tick_at(132.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(133.0, _CLAUDE_WORKING_PANE)
    assert session.inferred_edges[1:] == [
        ("running", None),
        ("running", "terminal prompt"),
        ("running", None),
    ]

    # Once a clear is sent, later turns have nothing left to clear.
    _change_session_status(session.registry, session_id, "new-turn")
    await session.tick_at(134.0, _CLAUDE_NOTICE_PANE)
    assert len(session.inferred_edges) == 4
    assert session.registry.session_turn_is_active(session_id)


@pytest.mark.asyncio
async def test_hidden_input_box_delay_restarts_after_inferred_status_support_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads skipped while the server rejects alerts may have shown the box, so timing restarts."""
    session = await _hidden_input_box_session(tmp_path, monkeypatch, "conv_hidden_support_flip")
    supported = {"value": True}
    session.registry._accepts_inferred_status = lambda: supported["value"]
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    supported["value"] = False
    await session.tick_at(105.0, _CLAUDE_WORKING_PANE)

    supported["value"] = True
    for now in (116.0, 130.0):
        await session.tick_at(now, _CLAUDE_NOTICE_PANE)
    assert session.published == [("running", None)]
    await session.tick_at(131.0, _CLAUDE_NOTICE_PANE)
    assert session.published[-1] == ("running", "terminal prompt")


@pytest.mark.asyncio
@pytest.mark.parametrize("alert", ["delivered", "queued"])
async def test_hidden_input_box_alert_is_raised_again_after_a_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alert: str
) -> None:
    """A new server never sees an alert from before a reconnect, so the watcher raises it again."""
    session_id = "conv_hidden_reconnect"
    session = await _hidden_input_box_session(tmp_path, monkeypatch, session_id)
    supported = {"value": True}
    session.registry._accepts_inferred_status = lambda: supported["value"]
    session.write_claude_status("busy")
    await session.tick_at(100.0, _CLAUDE_NOTICE_PANE)
    await session.tick_at(116.0, _CLAUDE_NOTICE_PANE, drain=alert == "delivered")

    supported["value"] = False
    if alert == "delivered":
        session.registry.resync_session_statuses()
    await session.tick_at(117.0, _CLAUDE_NOTICE_PANE)
    # The new server holds plain running: the resync republished it, or the alert never left.
    assert session.published[-1] == ("running", None)
    assert session.registry._published_status_edge(session_id) == ("running", None)

    supported["value"] = True
    raised = len(session.inferred_edges)
    await session.tick_at(118.0, _CLAUDE_NOTICE_PANE)
    assert ("running", "terminal prompt") not in session.inferred_edges[raised:]
    await session.tick_at(133.0, _CLAUDE_NOTICE_PANE)
    assert session.inferred_edges[-1] == ("running", "terminal prompt")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["file", "osc"])
@pytest.mark.parametrize("forwarded", ["running", "waiting"])
@pytest.mark.parametrize(
    "intervening", ["none", "failed", "new-turn", "removed", "source-invalidated", "retired"]
)
async def test_native_idle_reasserts_a_lost_forwarded_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    forwarded: str,
    intervening: str,
) -> None:
    session_id = "conv_lost_idle"
    program_status_path = tmp_path / "program-status.json" if source == "osc" else None
    on_tick, statuses, registry, status_file = await _observe_native_with_real_poller(
        tmp_path, monkeypatch, session_id, program_status_path=program_status_path
    )
    if program_status_path is not None:
        program_status_path.write_text(
            json.dumps(
                {
                    "relay_pid": os.getpid(),
                    "pid": 123,
                    "status": {"state": "idle", "app": "claude-code"},
                }
            )
        )
    else:
        status_file.write_text(json.dumps({"kind": "interactive", "status": "idle"}))
    on_tick()
    await asyncio.sleep(0)
    assert statuses == ["idle"]

    registry.note_external_session_status(session_id, forwarded)
    assert registry.session_turn_is_active(session_id)
    on_tick()
    if intervening == "failed":
        registry.note_external_session_status(session_id, "failed")
    elif intervening == "new-turn":
        registry.note_session_turn_started(session_id)
    elif intervening == "removed":
        registry.terminal_registry._by_conversation[session_id].pop(("claude", "main"))
    elif intervening == "source-invalidated":
        if program_status_path is not None:
            program_status_path.write_text(
                json.dumps(
                    {
                        "relay_pid": os.getpid(),
                        "pid": 123,
                        "status": {"state": "error", "app": "claude-code"},
                    }
                )
            )
        else:
            modified = status_file.stat().st_mtime_ns + 1_000_000_000
            status_file.write_text(json.dumps({"kind": "interactive", "status": "unknown"}))
            os.utime(status_file, ns=(modified, modified))
        on_tick()
    elif intervening == "retired":
        registry._status_pollers[session_id].retire()
    epoch = registry.session_activity_epoch(session_id)
    await asyncio.sleep(0)
    assert statuses == (["idle", "idle"] if intervening == "none" else ["idle"])
    assert registry.session_activity_epoch(session_id) == epoch
    assert registry.session_turn_is_active(session_id) == (
        intervening in {"new-turn", "removed", "source-invalidated", "retired"}
    )
    if source == "osc" and intervening == "source-invalidated":
        poller = registry._status_pollers[session_id]
        after_grace = poller._clock() + 10
        monkeypatch.setattr(poller, "_clock", lambda: after_grace)
        on_tick()
        await asyncio.sleep(0)
        assert statuses == ["idle", "failed"]
        assert not registry.session_turn_is_active(session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["file", "osc"])
@pytest.mark.parametrize("pending_resync", [False, True])
async def test_failed_hook_does_not_republish_stale_running_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, pending_resync: bool
) -> None:
    """A replay cannot clear failure; a native error-to-work transition can."""
    session_id = "conv_failed_status"
    program_status_path = tmp_path / "program-status.json" if source == "osc" else None
    on_tick, statuses, registry, status_file = await _observe_native_with_real_poller(
        tmp_path, monkeypatch, session_id, program_status_path=program_status_path
    )

    def write_state(state: str) -> None:
        if program_status_path is not None:
            program_status_path.write_text(
                json.dumps(
                    {
                        "relay_pid": os.getpid(),
                        "pid": 123,
                        "status": {"state": state, "app": "claude-code"},
                    }
                )
            )
        else:
            previous_mtime_ns = status_file.stat().st_mtime_ns if status_file.exists() else 0
            status_file.write_text(
                json.dumps(
                    {
                        "kind": "interactive",
                        "sessionId": "claude-failed-status",
                        "status": "busy" if state == "working" else state,
                    }
                )
            )
            modified = max(previous_mtime_ns, status_file.stat().st_mtime_ns) + 1_000_000_000
            os.utime(status_file, ns=(modified, modified))

    write_state("working")
    on_tick()
    await asyncio.sleep(0)
    assert statuses == ["running"]

    if pending_resync:
        registry.note_external_session_status(session_id, "idle")
    registry.note_external_session_status(session_id, "failed")
    on_tick()
    await asyncio.sleep(0)
    assert statuses == ["running"]
    assert not registry.session_turn_is_active(session_id)
    epoch = registry.session_activity_epoch(session_id)

    write_state("error" if source == "osc" else "idle")
    on_tick()
    await asyncio.sleep(0)
    settled = ["running"] if source == "osc" else ["running", "idle"]
    assert statuses == settled
    write_state("working")
    on_tick()
    await asyncio.sleep(0)
    assert statuses == [*settled, "running"]
    assert registry.session_turn_is_active(session_id)
    assert registry.session_activity_epoch(session_id) > epoch


@pytest.mark.asyncio
async def test_reconnect_resync_republishes_a_running_session(tmp_path: Path) -> None:
    """A server restart mid-turn must not strand the session on a stale status.

    The tunnel reconnecting means the *listener* restarted and lost its status
    cache. This runner did not, so its dedup baseline still asserts ``running``
    was delivered — and Claude's file is written only when its value *changes*,
    so nothing re-asserts on its own. Without the resync the session would show
    no spinner and no stop button for the rest of the turn.
    """
    _callbacks, statuses, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path, "conv_restart"
    )
    poller = pollers[0]
    poller.active = True

    poller.emit("running")
    await asyncio.sleep(0)
    assert statuses == ["running"]

    # Mid-turn, the file's value is unchanged, so a re-read publishes nothing:
    # this is exactly what leaves the restarted server on a stale status.
    poller.emit("running")
    await asyncio.sleep(0)
    assert statuses == ["running"]

    registry.resync_session_statuses()
    assert poller.resyncs == 1

    # The same value now republishes, so the fresh server learns the truth.
    poller.emit("running")
    await asyncio.sleep(0)
    assert statuses == ["running", "running"]


@pytest.mark.asyncio
async def test_reconnect_resync_keeps_the_exit_classification_memo(tmp_path: Path) -> None:
    """The resync clears published edges, not the exit memo.

    ``_last_session_status`` decides whether a terminal exit reads as a clean
    shutdown or a mid-turn crash. It tracks what the PANE last did, not what the
    server has heard, so a reconnect must leave it alone — clearing it would make
    a crash right after a reconnect look like a tidy exit.
    """
    _callbacks, _statuses, pollers, registry = await _observe_native_with_fake_poller(
        tmp_path, "conv_memo"
    )
    pollers[0].active = True
    pollers[0].emit("running")
    await asyncio.sleep(0)

    registry.resync_session_statuses()

    assert registry._take_session_status_memo("conv_memo") == "running"


@pytest.mark.asyncio
async def test_pty_edges_drive_status_when_poller_inactive(tmp_path: Path) -> None:
    """With no file (poller inactive), the PTY pane edges remain the status
    source — the fallback path for old Claude versions."""
    callbacks, statuses, pollers, _registry = await _observe_native_with_fake_poller(
        tmp_path, "conv_fallback"
    )
    # Poller stays inactive (file never resolved).
    assert pollers[0].active is False

    callbacks["on_activity"]()  # → running
    callbacks["on_idle"]()  # → idle
    # Status edges publish via loop.call_soon_threadsafe; let them drain.
    await asyncio.sleep(0)
    assert statuses == ["running", "idle"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hold_edges", "status_before_exit", "was_waiting"),
    [
        ((), "idle", False),
        (("waiting",), "waiting", True),
        (("waiting", "idle"), "idle", False),
        (("waiting", "failed"), "failed", False),
    ],
    ids=["idle", "background_agent_hold", "hold_ended", "hold_failed"],
)
async def test_required_terminal_exit_while_idle_is_clean_shutdown(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    hold_edges: tuple[str, ...],
    status_before_exit: str,
    was_waiting: bool,
) -> None:
    """A required terminal that exits after going idle is not a failure.

    The native agent terminal is long-lived: it goes ``idle`` when its turn
    finishes. A pane exit observed while idle means the work was already
    delivered and the process simply shut down, so the exit event must carry
    ``session_was_idle=True`` — the runner uses that to avoid flipping the chat
    to ``failed`` (the spurious-"failed"-session bug). A finished turn that
    published a background-agent ``waiting`` instead is just as finished, and
    the exit also says the server still holds that wait, so the runner can end
    it; once a later edge replaced the wait, it doesn't.

    :param tmp_path: Temporary directory for fake terminal paths.
    :param hold_edges: Status edges published after the turn, instead of the
        pane's own idle edge; empty for a plain idle turn.
    :param status_before_exit: The status the exit should report.
    :param was_waiting: Whether the exit should report the server's wait.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    terminal_registry._by_conversation.setdefault("conv_idle", {})[("claude", "main")] = instance
    exits: list[TerminalExitEvent] = []
    exit_published = asyncio.Event()

    def _publish_exit(event: TerminalExitEvent) -> None:
        exits.append(event)
        exit_published.set()

    registry.set_terminal_exit_publisher(_publish_exit)
    callbacks = await _observe_native_agent_terminal_and_capture(
        registry, terminal_registry, instance, "conv_idle"
    )

    initial_activity = registry.session_activity_epoch("conv_idle")
    # The agent worked, then its turn completed (pane became quiet → idle).
    on_activity = callbacks["on_activity"]
    on_idle = callbacks["on_idle"]
    assert callable(on_activity) and callable(on_idle)
    on_activity()
    if hold_edges:
        # The status poller's edges for a turn that left a background agent running.
        for status in hold_edges:
            assert registry._claim_status_edge("conv_idle", status, None)
    else:
        on_idle()
    # Then the pane disappeared (e.g. Claude Code exited cleanly).
    on_exit = callbacks["on_exit"]
    assert callable(on_exit)
    on_exit()
    await asyncio.wait_for(exit_published.wait(), timeout=1.0)

    assert len(exits) == 1
    assert exits[0].lifecycle == TerminalLifecycle.REQUIRED
    assert exits[0].session_was_idle is (status_before_exit != "failed")
    assert exits[0].session_was_waiting is was_waiting
    assert registry.session_activity_epoch("conv_idle") == initial_activity
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "terminal_exit_observed"
    )
    assert record.session_id == "conv_idle"
    assert record.attributes["terminal_lifecycle"] == "required"
    assert record.attributes["session_status_before_exit"] == status_before_exit


@pytest.mark.asyncio
async def test_required_terminal_exit_after_omnigent_reap_is_expected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pane Omnigent killed to fail its turn exits as an expected close.

    The delivery-timeout reap ends the pane while its turn is still running,
    so the exit would otherwise look like a crash and fail the turn a second
    time. The reap leaves a marker in the pane's private dir before the kill;
    the exit event must carry it so the runner does not report the exit.

    :param tmp_path: Temporary directory for fake terminal paths.
    :param monkeypatch: Pytest fixture that stubs the tmux subprocess.
    """
    from omnigent.harnesses.claude_native import bridge as claude_bridge

    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path)
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    instance.private_dir.mkdir(parents=True)
    bridge_dir = tmp_path / "bridge"
    claude_bridge.write_tmux_target(
        bridge_dir, socket_path=instance.private_dir / "tmux.sock", tmux_target="main"
    )
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    terminal_registry._by_conversation.setdefault("conv_reap", {})[("claude", "main")] = instance
    exits: list[TerminalExitEvent] = []
    exit_published = asyncio.Event()

    def _publish_exit(event: TerminalExitEvent) -> None:
        exits.append(event)
        exit_published.set()

    registry.set_terminal_exit_publisher(_publish_exit)
    callbacks = await _observe_native_agent_terminal_and_capture(
        registry, terminal_registry, instance, "conv_reap"
    )
    on_activity = callbacks["on_activity"]
    on_exit = callbacks["on_exit"]
    assert callable(on_activity) and callable(on_exit)
    on_activity()
    claude_bridge.kill_session(bridge_dir, expected_close=True)
    on_exit()
    await asyncio.wait_for(exit_published.wait(), timeout=1.0)

    assert len(exits) == 1
    assert exits[0].lifecycle == TerminalLifecycle.REQUIRED
    assert exits[0].session_was_idle is False
    assert exits[0].expected_close is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("probe_error", "omnigent_killed", "closed_outside"),
    [
        # A live tmux whose only session was killed.
        ("no current target", False, True),
        ("no current target", True, False),
        # The tmux server itself was killed, e.g. by ``killall tmux``.
        ("no server running on /tmp/omnigent-terminal-x/tmux.sock", False, True),
        ("no server running on /tmp/omnigent-terminal-x/tmux.sock", True, False),
    ],
)
async def test_required_terminal_exit_names_a_session_killed_outside_omnigent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    probe_error: str,
    omnigent_killed: bool,
    closed_outside: bool,
) -> None:
    """A Claude session tmux reports killed is outside Omnigent unless Omnigent killed it.

    :param tmp_path: Temporary directory for fake terminal paths.
    :param monkeypatch: Pytest fixture that stubs the tmux subprocess.
    :param caplog: Captures the exit-observed telemetry row.
    :param probe_error: The has-session failure tmux gave once the session was gone.
    :param omnigent_killed: Whether the stop path's ``kill_session`` ended the pane.
    :param closed_outside: Expected ``closed_outside_omnigent`` on the exit.
    """
    from omnigent.harnesses.claude_native import bridge as claude_bridge

    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path)
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    instance.private_dir.mkdir(parents=True)
    instance.keep_alive_after_exit = True
    instance._last_session_probe_error = f"tmux command failed (rc=1): {probe_error}"
    bridge_dir = tmp_path / "bridge"
    claude_bridge.write_tmux_target(
        bridge_dir, socket_path=instance.private_dir / "tmux.sock", tmux_target="main"
    )
    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    terminal_registry._by_conversation.setdefault("conv_killed", {})[("claude", "main")] = instance
    exits: list[TerminalExitEvent] = []
    exit_published = asyncio.Event()

    def _publish_exit(event: TerminalExitEvent) -> None:
        exits.append(event)
        exit_published.set()

    registry.set_terminal_exit_publisher(_publish_exit)
    callbacks = await _observe_native_agent_terminal_and_capture(
        registry, terminal_registry, instance, "conv_killed"
    )
    on_activity = callbacks["on_activity"]
    on_exit = callbacks["on_exit"]
    assert callable(on_activity) and callable(on_exit)
    on_activity()
    if omnigent_killed:
        claude_bridge.kill_session(bridge_dir)
    # The host refused a process just before the exit.
    note_process_start_refusal(OSError(errno.EAGAIN, "resource temporarily unavailable"))
    with caplog.at_level(logging.INFO):
        on_exit()
        await asyncio.wait_for(exit_published.wait(), timeout=1.0)

    assert len(exits) == 1
    assert exits[0].expected_close is False
    assert exits[0].closed_outside_omnigent is closed_outside
    # An outside close keeps its own diagnosis; only an exit Omnigent did not cause is affected.
    assert exits[0].process_start_refused is (not closed_outside)
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "terminal_exit_observed"
    )
    assert record.attributes["terminal_closed_outside_omnigent"] == str(closed_outside).lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_before_exit", [False, True], ids=["current", "superseded"])
async def test_required_terminal_exit_while_running_is_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, replace_before_exit: bool
) -> None:
    """A required terminal that vanishes mid-turn is still a failure.

    When the last PTY-status edge was ``running``, the pane disappeared while
    a turn was in flight — a genuine crash — so the exit event reports
    ``session_was_idle=False`` and the runner keeps failing the session.

    :param tmp_path: Temporary directory for fake terminal paths.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    terminal_registry._by_conversation.setdefault("conv_run", {})[("claude", "main")] = instance
    exits: list[TerminalExitEvent] = []
    exit_published = asyncio.Event()

    def _publish_exit(event: TerminalExitEvent) -> None:
        exits.append(event)
        exit_published.set()

    registry.set_terminal_exit_publisher(_publish_exit)
    callbacks = await _observe_native_agent_terminal_and_capture(
        registry, terminal_registry, instance, "conv_run"
    )

    on_activity = callbacks["on_activity"]
    assert callable(on_activity)
    on_activity()
    on_exit = callbacks["on_exit"]
    assert callable(on_exit)
    if replace_before_exit:
        replacement = make_test_terminal_instance("claude", "main", tmp_path / "replacement")
        terminal_registry._by_conversation["conv_run"][("claude", "main")] = replacement
        replacement_callbacks = await _observe_native_agent_terminal_and_capture(
            registry, terminal_registry, replacement, "conv_run"
        )
        registry.note_session_turn_started("conv_run")
        on_exit()
        await registry.wait_for_terminal_exit_cleanup()
        assert exits == []
        assert terminal_registry.get("conv_run", "claude", "main") is replacement
        assert registry.terminal_resource_role("conv_run", "terminal_claude_main") == (
            CLAUDE_NATIVE_TERMINAL_ROLE
        )
        assert registry._terminal_lifecycles[("conv_run", "terminal_claude_main")] == (
            TerminalLifecycle.REQUIRED
        )
        assert registry.session_turn_is_active("conv_run")
        on_exit = replacement_callbacks["on_exit"]
        assert callable(on_exit)
    on_exit()
    await asyncio.wait_for(exit_published.wait(), timeout=1.0)

    assert len(exits) == 1
    assert exits[0].session_was_idle is False
    record = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "terminal_exit_observed"
        and record.attributes["superseded"] is False
    )
    assert record.attributes["session_status_before_exit"] == "running"


def test_trim_terminal_output_keeps_character_tail() -> None:
    # Over the char budget: keep the last N characters, marked as truncated.
    filler = "\n".join(f"line {i} " + "x" * 150 for i in range(30))
    text = filler + "\n--dangerously-skip-permissions cannot be run for security reasons"
    trimmed = trim_terminal_output(text)
    assert trimmed is not None
    marker, body = trimmed.split("\n", 1)
    assert marker.startswith("... omitted ") and marker.endswith(" earlier character(s) ...")
    assert len(body) == _TERMINAL_EXIT_OUTPUT_MAX_CHARS
    assert body.endswith("for security reasons")


def test_trim_terminal_output_keeps_long_line_before_final_line() -> None:
    # A long error line followed by tmux's short "pane is dead" line must not be
    # dropped wholesale, leaving only the pane-dead line.
    usage = "Usage: codex [OPTIONS] " + "z" * (_TERMINAL_EXIT_OUTPUT_MAX_CHARS + 1000)
    trimmed = trim_terminal_output(f"a\nb\n{usage}\npane is dead (status 2)")
    assert trimmed is not None
    assert trimmed.endswith("z\npane is dead (status 2)")
    assert len(trimmed.split("\n", 1)[1]) == _TERMINAL_EXIT_OUTPUT_MAX_CHARS


def test_trim_terminal_output_skips_blank_pane_rows() -> None:
    # A dead pane's capture has its output at the top, then blank rows down to
    # tmux's "Pane is dead" line; the blank rows must not use up the line budget.
    blank_rows = "\n" * (_TERMINAL_EXIT_OUTPUT_MAX_LINES + 10)
    text = f"Error: failed to get token\n{blank_rows}Pane is dead (status 1)"
    assert trim_terminal_output(text) == "Error: failed to get token\nPane is dead (status 1)"


def test_trim_terminal_output_hard_clips_single_overlong_line() -> None:
    line = "y" * (_TERMINAL_EXIT_OUTPUT_MAX_CHARS + 500)
    trimmed = trim_terminal_output(line)
    assert (
        trimmed
        == f"... omitted 500 earlier character(s) ...\n{'y' * _TERMINAL_EXIT_OUTPUT_MAX_CHARS}"
    )


def test_trim_terminal_output_leaves_short_output_untouched() -> None:
    assert trim_terminal_output("  boom\r\nexit 1\n") == "boom\nexit 1"


def test_terminal_exit_diagnostics_reads_exit_status(tmp_path: Path) -> None:
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    instance.command = "claude"
    instance.args = ["--dangerously-skip-permissions"]
    instance._remember_pane_snapshot("boom")
    # Simulate tmux having reported a dead pane with a captured status.
    instance._remember_exit_status("1 42")
    command, args_count, _cwd, last_output, exit_status = _terminal_exit_diagnostics(instance)
    assert command == "claude"
    assert args_count == 1
    assert last_output == "boom"
    assert exit_status == 42


def test_remember_exit_status_ignores_live_pane() -> None:
    instance = make_test_terminal_instance("claude", "main", tmp_path=Path("/tmp"))
    # Live pane: pane_dead=0, empty status → nothing recorded.
    instance._remember_exit_status("0 ")
    assert instance.last_exit_status() is None


@pytest.mark.asyncio
async def test_required_terminal_exit_without_observed_status_is_failure(tmp_path: Path) -> None:
    """A required terminal that never reported a PTY status fails on exit.

    A boot failure (the process dies before producing any pane activity) leaves
    no recorded status, so the exit defaults to ``session_was_idle=False`` and
    the session still fails — only a positively-observed ``idle`` suppresses the
    failure.

    :param tmp_path: Temporary directory for fake terminal paths.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("worker", "main", tmp_path)
    terminal_registry._by_conversation.setdefault("conv_boot", {})[("worker", "main")] = instance
    exits: list[TerminalExitEvent] = []
    exit_published = asyncio.Event()
    callbacks: dict[str, object] = {}

    def _publish_exit(event: TerminalExitEvent) -> None:
        exits.append(event)
        exit_published.set()

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        idle_poll_backoff_allowed: object | None = None,
        replace: bool = False,
    ) -> None:
        del on_idle, on_activity, on_tick, idle_threshold_s
        del poll_interval_s, idle_poll_backoff_allowed, replace
        callbacks["on_exit"] = on_exit

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    registry.set_terminal_exit_publisher(_publish_exit)

    await registry.observe_required_terminal("conv_boot", "worker", "main", instance)
    on_exit = callbacks["on_exit"]
    assert callable(on_exit)
    on_exit()
    await asyncio.wait_for(exit_published.wait(), timeout=1.0)

    assert len(exits) == 1
    assert exits[0].session_was_idle is False


@pytest.mark.asyncio
async def test_required_terminal_exit_after_new_turn_is_failure(tmp_path: Path) -> None:
    """A crash right after a new turn starts (before the watcher's first
    ``running`` edge) is a failure, not a stale clean shutdown.

    ``note_session_turn_started`` resets the prior turn's ``idle`` memo so the
    turn-boundary window can't silently swallow a real crash.

    :param tmp_path: Temporary directory for fake terminal paths.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    terminal_registry._by_conversation.setdefault("conv_turn", {})[("claude", "main")] = instance
    exits: list[TerminalExitEvent] = []
    exit_published = asyncio.Event()

    def _publish_exit(event: TerminalExitEvent) -> None:
        exits.append(event)
        exit_published.set()

    registry.set_terminal_exit_publisher(_publish_exit)
    callbacks = await _observe_native_agent_terminal_and_capture(
        registry, terminal_registry, instance, "conv_turn"
    )

    # The previous turn finished (idle), then a new message starts a turn and
    # the pane crashes before the watcher emits its next ``running`` edge.
    on_idle = callbacks["on_idle"]
    assert callable(on_idle)
    on_idle()
    registry.note_session_turn_started("conv_turn")
    on_exit = callbacks["on_exit"]
    assert callable(on_exit)
    on_exit()
    await asyncio.wait_for(exit_published.wait(), timeout=1.0)

    assert len(exits) == 1
    assert exits[0].session_was_idle is False
    assert not registry.session_turn_is_active("conv_turn")


@pytest.mark.asyncio
async def test_cleanup_session_clears_status_memo(tmp_path: Path) -> None:
    """``cleanup_session`` drops the session's PTY-status memo.

    :param tmp_path: Temporary directory (unused beyond registry construction).
    """
    del tmp_path
    registry = SessionResourceRegistry()
    registry.note_session_turn_started("conv_cleanup")
    assert "conv_cleanup" in registry._last_session_status
    assert registry.session_activity_epoch("conv_cleanup") > 0
    assert registry.session_turn_is_active("conv_cleanup")
    assert registry._active_turn_generation("conv_cleanup") == 1

    await registry.cleanup_session("conv_cleanup")

    assert "conv_cleanup" not in registry._last_session_status
    assert registry.session_activity_epoch("conv_cleanup") == 0
    assert "conv_cleanup" not in registry._session_turn_generation
    assert not registry.session_turn_is_active("conv_cleanup")


@pytest.mark.asyncio
async def test_transfer_terminal_moves_status_memo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transferring a terminal moves its PTY-status memo to the new owner.

    Fakes the launch (no real tmux/process) and the conversation-link update,
    mirroring ``test_terminal_resource_role_moves_on_transfer``.

    :param tmp_path: Temporary directory for fake terminal paths.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("codex", "main", tmp_path)

    async def _fake_launch(
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        **kwargs: object,
    ) -> TerminalInstance:
        del spec, kwargs
        terminal_registry._by_conversation.setdefault(conversation_id, {})[
            (terminal_name, session_key)
        ] = instance
        return instance

    async def _no_status_link(_link: str) -> None:
        """Avoid tmux calls while transfer updates the conversation link."""

    monkeypatch.setattr(terminal_registry, "launch", _fake_launch)
    monkeypatch.setattr(instance, "set_conversation_link", _no_status_link)

    view = await registry.launch_auxiliary_terminal(
        "conv_src",
        "codex",
        "main",
        TerminalEnvSpec(command="codex", args=["--remote", "ws://127.0.0.1:1234"]),
        resource_role=CODEX_NATIVE_TERMINAL_ROLE,
    )
    registry.note_session_turn_started("conv_src")

    moved = await registry.transfer_terminal("conv_src", "conv_dst", view.id)

    assert moved is not None
    assert "conv_src" not in registry._last_session_status
    assert registry._last_session_status.get("conv_dst") == "running"
    assert not registry.session_turn_is_active("conv_src")
    assert registry.session_turn_is_active("conv_dst")
    assert registry.session_activity_epoch("conv_dst") > 0
    assert "conv_src" not in registry._session_turn_generation


def test_get_resource_finds_default() -> None:
    """get_resource finds the default environment."""
    reg = SessionResourceRegistry()
    resource = reg.get_resource("conv_1", DEFAULT_ENVIRONMENT_ID)
    assert resource is not None
    assert resource.type == "environment"


def test_get_resource_returns_none_for_unknown() -> None:
    """get_resource returns None for unknown ids."""
    reg = SessionResourceRegistry()
    assert reg.get_resource("conv_1", "nonexistent") is None


def test_resolve_environment_creates_primary_lazily(
    tmp_path: Path,
) -> None:
    """resolve_environment lazily creates the primary OSEnvironment."""
    os.environ["OMNIGENT_RUNNER_OS_ENV_ROOT"] = str(tmp_path)
    try:
        reg = SessionResourceRegistry()
        assert not reg.has_primary_env("conv_1")

        agent_spec = _agent_spec_with_sandbox_none(tmp_path / "conv_1" / "workspace")
        env = reg.resolve_environment("conv_1", DEFAULT_ENVIRONMENT_ID, agent_spec)
        assert env is not None
        assert reg.has_primary_env("conv_1")

        env2 = reg.resolve_environment("conv_1", DEFAULT_ENVIRONMENT_ID, agent_spec)
        assert env2 is env
    finally:
        os.environ.pop("OMNIGENT_RUNNER_OS_ENV_ROOT", None)


def test_resolve_environment_default_pins_none_sandbox_when_no_agent_spec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default env (no agent_spec) must pin ``sandbox.type="none"``.

    Regression test for the resource-endpoint default: the default
    env must work on hosts without a usable sandbox backend. The
    pre-fix code left the default ``OSEnvSpec`` with
    ``sandbox=None``, so it routed through the Linux platform
    default (which would raise when no backend was available). We
    stub ``shutil.which`` to report ``bwrap`` IS present so that, if
    the default env wrongly routed through the platform default, it
    would resolve to an active ``linux_bwrap`` policy — the assertion
    below proves it pins ``none`` instead.

    :param tmp_path: Per-test workspace dir.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(
        "omnigent.inner.sandbox.shutil.which",
        lambda name: "/usr/bin/bwrap",
    )
    monkeypatch.setenv("OMNIGENT_RUNNER_OS_ENV_ROOT", str(tmp_path))

    reg = SessionResourceRegistry()

    env = reg.resolve_environment("conv_no_spec", DEFAULT_ENVIRONMENT_ID)

    # backend_type="none" + active=False prove sandbox=none was
    # pinned, not picked by the platform-default fallback.
    assert env.sandbox.backend_type == "none"
    assert env.sandbox.active is False


def test_resolve_environment_uses_agent_spec_os_env(
    tmp_path: Path,
) -> None:
    """resolve_environment uses agent_spec.os_env when available."""
    os.environ["OMNIGENT_RUNNER_OS_ENV_ROOT"] = str(tmp_path)
    try:
        reg = SessionResourceRegistry()

        class _FakeSpec:
            os_env = OSEnvSpec(
                type="caller_process",
                cwd=str(tmp_path / "custom-cwd"),
                sandbox=OSEnvSandboxSpec(type="none"),
            )

        (tmp_path / "custom-cwd").mkdir()
        env = reg.resolve_environment(
            "conv_spec",
            DEFAULT_ENVIRONMENT_ID,
            _FakeSpec(),
        )
        assert env is not None
        assert str(env.cwd).endswith("custom-cwd")
    finally:
        os.environ.pop("OMNIGENT_RUNNER_OS_ENV_ROOT", None)


def test_resolve_environment_raises_for_unknown_env_id() -> None:
    """resolve_environment raises ValueError for unknown ids."""
    reg = SessionResourceRegistry()
    with pytest.raises(ValueError, match="not found"):
        reg.resolve_environment("conv_1", "env_nonexistent_foo")


def test_resolve_terminal_environment(tmp_path: Path) -> None:
    """resolve_environment resolves terminal environment ids."""
    tr = TerminalRegistry()
    terminal_env = _FakeOSEnvironment(
        spec=OSEnvSpec(
            type="caller_process",
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(type="none"),
        ),
        cwd=tmp_path,
    )
    _seed_terminal(
        tr,
        "conv_1",
        "bash",
        "s1",
        tmp_path,
        os_env=terminal_env,
    )
    reg = SessionResourceRegistry(terminal_registry=tr)

    env = reg.resolve_environment("conv_1", "env_terminal_bash_s1")
    assert env is terminal_env


@pytest.mark.asyncio
async def test_cleanup_session_closes_primary_env(
    tmp_path: Path,
) -> None:
    """cleanup_session closes the primary env and cleans terminals."""
    os.environ["OMNIGENT_RUNNER_OS_ENV_ROOT"] = str(tmp_path)
    try:
        reg = SessionResourceRegistry()
        reg.resolve_environment(
            "conv_1",
            DEFAULT_ENVIRONMENT_ID,
            _agent_spec_with_sandbox_none(tmp_path / "conv_1" / "workspace"),
        )
        assert reg.has_primary_env("conv_1")

        await reg.cleanup_session("conv_1")
        assert not reg.has_primary_env("conv_1")
    finally:
        os.environ.pop("OMNIGENT_RUNNER_OS_ENV_ROOT", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_stage", ["primary_close", "terminal_cleanup"])
async def test_cleanup_session_primary_close_is_off_loop_and_cancellation_safe(
    monkeypatch: pytest.MonkeyPatch,
    cancel_stage: str,
) -> None:
    """Every detached environment closes off-loop before repeated cancellation escapes."""
    import omnigent.inner.os_env as os_env_module

    reg = SessionResourceRegistry()
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    heartbeat_ran_while_blocked = asyncio.Event()
    loop_thread = threading.get_ident()
    closed_on: list[int] = []
    if cancel_stage == "terminal_cleanup":
        terminals = TerminalRegistry()

        async def blocked_terminal_cleanup(session_id: str) -> None:
            del session_id
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(terminals, "cleanup_conversation", blocked_terminal_cleanup)
        reg._terminal_registry = terminals

    class _TrackedEnvironment(_FakeOSEnvironment):
        def close(self) -> None:
            closed_on.append(threading.get_ident())
            super().close()

    class _BlockingEnvironment(_TrackedEnvironment):
        def close(self) -> None:
            started.set()
            assert release.wait(timeout=2.0)
            super().close()
            finished.set()

    environment = _BlockingEnvironment(
        spec=OSEnvSpec(type="caller_process", cwd="/tmp", sandbox=OSEnvSandboxSpec(type="none")),
        cwd=Path("/tmp"),
    )
    reg._primary_envs["conv_blocked_cleanup"] = environment
    tool_environment = _TrackedEnvironment(spec=environment.spec, cwd=environment.cwd)
    monkeypatch.setattr(
        os_env_module, "create_os_environment", lambda *args, **kwargs: tool_environment
    )
    lease = await reg.lease_tool_environment("conv_blocked_cleanup", environment.spec)
    assert lease is not None
    await lease.release(reusable=True)
    skills_dir = reg.codex_skills_dir("conv_blocked_cleanup")

    async def heartbeat() -> None:
        while not finished.is_set():
            if started.is_set():
                heartbeat_ran_while_blocked.set()
                return
            await asyncio.sleep(0.01)

    heartbeat_task: asyncio.Task[None] | None = None
    cleanup_task: asyncio.Task[None] | None = None
    watchdog = threading.Thread(
        target=lambda: (release.wait(timeout=2.0), release.set()),
        name="test-resource-cleanup-watchdog",
        daemon=True,
    )
    watchdog.start()
    try:
        heartbeat_task = asyncio.create_task(heartbeat())
        cleanup_task = asyncio.create_task(reg.cleanup_session("conv_blocked_cleanup"))
        await asyncio.wait_for(heartbeat_ran_while_blocked.wait(), timeout=1.0)
        cleanup_task.cancel()
        await asyncio.sleep(0)
        cleanup_task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError) as cancelled:
            await cleanup_task
    finally:
        release.set()
        if cleanup_task is not None and not cleanup_task.done():
            cleanup_task.cancel()
        if heartbeat_task is not None and not heartbeat_task.done():
            heartbeat_task.cancel()
        await asyncio.gather(cleanup_task, heartbeat_task, return_exceptions=True)
        watchdog.join(timeout=1.0)

    assert finished.is_set()
    assert environment._closed
    assert tool_environment._closed
    assert len(closed_on) == 2 and all(thread != loop_thread for thread in closed_on)
    assert cancelled.value is not None
    assert not skills_dir.exists()
    assert not reg.has_primary_env("conv_blocked_cleanup")
    assert heartbeat_ran_while_blocked.is_set()


# ── Phase 4: cleanup endpoint tests ─────────────────────────────


@pytest.mark.asyncio
async def test_cleanup_endpoint_returns_confirmation(
    tmp_path: Path,
) -> None:
    """DELETE /v1/sessions/{id}/resources returns cleanup confirmation."""
    import httpx

    from omnigent.runner import create_runner_app

    os.environ["OMNIGENT_RUNNER_OS_ENV_ROOT"] = str(tmp_path)
    try:
        reg = SessionResourceRegistry()
        reg.resolve_environment(
            "conv_cleanup",
            DEFAULT_ENVIRONMENT_ID,
            _agent_spec_with_sandbox_none(tmp_path / "conv_cleanup" / "workspace"),
        )
        from tests.runner.helpers import NullServerClient

        app = create_runner_app(
            resource_registry=reg,
            server_client=NullServerClient(),  # type: ignore[arg-type]
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://runner",
        ) as client:
            resp = await client.delete(
                "/v1/sessions/conv_cleanup/resources",
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["session_id"] == "conv_cleanup"
        assert body["cleaned"] is True
        assert not reg.has_primary_env("conv_cleanup")
    finally:
        os.environ.pop("OMNIGENT_RUNNER_OS_ENV_ROOT", None)


@pytest.mark.asyncio
async def test_cleanup_idempotent_for_unknown_session() -> None:
    """DELETE /v1/sessions/{id}/resources is safe for unknown sessions."""
    import httpx

    from omnigent.runner import create_runner_app
    from tests.runner.helpers import NullServerClient

    reg = SessionResourceRegistry()
    app = create_runner_app(
        resource_registry=reg,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://runner",
    ) as client:
        resp = await client.delete(
            "/v1/sessions/conv_unknown/resources",
        )
    assert resp.status_code == 200
    assert resp.json()["cleaned"] is True


# ── os_env gate: list_resources ──────────────────────────────────────────────


def test_list_resources_suppresses_default_env_when_spec_has_no_os_env() -> None:
    """list_resources omits the default environment when agent_spec.os_env is None.

    Agents without an os_env block have no primary filesystem environment,
    so the resource listing must not advertise one.
    """

    reg = SessionResourceRegistry()
    spec = SimpleNamespace(os_env=None)

    page = reg.list_resources("conv_no_env", agent_spec=spec)

    ids = [r.id for r in page.data]
    # Default environment must be absent — the spec has no os_env so there
    # is no primary filesystem environment to expose.  If this assertion
    # fails, the gate was not applied and the UI would show a "Working
    # folder" panel that can never return any files.
    assert DEFAULT_ENVIRONMENT_ID not in ids, (
        f"Default environment should be suppressed when os_env is None, but found ids: {ids}"
    )


def test_list_resources_includes_default_env_when_spec_has_os_env(
    tmp_path: Path,
) -> None:
    """list_resources keeps the default environment when agent_spec.os_env is set."""
    reg = SessionResourceRegistry()
    spec = _agent_spec_with_sandbox_none(tmp_path / "workspace")

    page = reg.list_resources("conv_with_env", agent_spec=spec)

    ids = [r.id for r in page.data]
    # Default environment must be present — the spec has an os_env configured
    # so a primary filesystem environment exists and must be advertised.
    assert DEFAULT_ENVIRONMENT_ID in ids, (
        f"Default environment should be present when os_env is set, but found ids: {ids}"
    )


# ── os_env gate: resolve_environment ────────────────────────────────────────


def test_resolve_environment_raises_when_spec_has_no_os_env() -> None:
    """resolve_environment raises ValueError when agent_spec.os_env is None.

    The registry must not silently fall back to a synthetic default
    environment when the spec explicitly has no os_env configured —
    that would create an environment the agent cannot use.
    """
    reg = SessionResourceRegistry()
    spec = SimpleNamespace(os_env=None)

    with pytest.raises(ValueError, match="no os_env"):
        reg.resolve_environment("conv_no_env", DEFAULT_ENVIRONMENT_ID, spec)


# ── Runner workspace overrides agent spec cwd ────────────────────────────


def test_compute_default_env_root_runner_workspace_overrides_relative_cwd(
    tmp_path: Path,
) -> None:
    """
    When runner_workspace is set and the agent spec has a relative
    cwd (``"."``), the runner workspace wins.

    This is the common case for CLI-launched sessions: the user's
    terminal cwd flows through ``OMNIGENT_RUNNER_WORKSPACE`` and
    the agent's relative cwd resolves against it.
    """
    workspace = tmp_path / "user-project"
    workspace.mkdir()
    reg = SessionResourceRegistry(
        runner_workspace=workspace,
        per_session_workspace=False,
    )
    spec = SimpleNamespace(
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=".",
            sandbox=OSEnvSandboxSpec(type="none"),
        )
    )

    root = reg.compute_default_env_root("conv_rel", spec)

    assert root == str(workspace.resolve())


def test_compute_default_env_root_runner_workspace_overrides_absolute_cwd(
    tmp_path: Path,
) -> None:
    """
    When runner_workspace is set and the agent spec has an absolute
    cwd, the runner workspace STILL wins.

    This is the new contract under
    designs/SESSION_WORKSPACE_SELECTION.md: an absolute cwd in the
    spec is a session-create-time *boundary*, not a runtime
    override. Host-launched sessions pick a workspace inside the
    boundary and that pick — not the boundary itself — drives the
    runtime cwd. Without this rule, a user picking
    ``~/universe/src/foo`` for an agent declaring ``cwd: ~/universe``
    would be silently relocated up to ``~/universe``.
    """
    workspace = tmp_path / "picked-subdir"
    workspace.mkdir()
    spec_cwd = tmp_path / "agent-spec-cwd"
    spec_cwd.mkdir()
    reg = SessionResourceRegistry(
        runner_workspace=workspace,
        per_session_workspace=False,
    )
    spec = SimpleNamespace(
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(spec_cwd),
            sandbox=OSEnvSandboxSpec(type="none"),
        )
    )

    root = reg.compute_default_env_root("conv_abs", spec)

    # Workspace wins, NOT spec_cwd.
    assert root == str(workspace.resolve())
    assert root != str(spec_cwd.resolve())


def test_compute_default_env_root_no_runner_workspace_uses_absolute_spec_cwd(
    tmp_path: Path,
) -> None:
    """
    When runner_workspace is NOT set, an absolute spec cwd is used.

    This pins the fallback path so unit tests / pure local runs
    that construct a spec directly without the env var keep
    working as before.
    """
    spec_cwd = tmp_path / "agent-spec-cwd"
    spec_cwd.mkdir()
    reg = SessionResourceRegistry(runner_workspace=None)
    spec = SimpleNamespace(
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(spec_cwd),
            sandbox=OSEnvSandboxSpec(type="none"),
        )
    )

    root = reg.compute_default_env_root("conv_no_workspace", spec)

    assert root == str(spec_cwd.resolve())


def test_compute_default_env_root_no_os_env_returns_none(tmp_path: Path) -> None:
    """
    When the agent spec has no os_env, return None regardless of
    whether runner_workspace is set.

    Headless agents (no ``os_env``) intentionally don't expose the
    filesystem; the runner_workspace override must not bypass that
    gate. Without this check, host-launched headless agents would
    suddenly grow filesystem access.
    """
    reg = SessionResourceRegistry(
        runner_workspace=tmp_path,
        per_session_workspace=False,
    )
    spec = SimpleNamespace(os_env=None)

    assert reg.compute_default_env_root("conv_headless", spec) is None


def test_resolve_environment_runner_workspace_overrides_absolute_spec_cwd(
    tmp_path: Path,
) -> None:
    """
    Materializing the primary OS environment uses runner_workspace
    over an absolute spec cwd.

    Pairs with the compute_default_env_root tests above to cover
    the eager creation path. _create_primary_env and
    compute_default_env_root must agree on cwd, otherwise the
    filesystem-list endpoint and the agent's actual cwd would
    drift apart.
    """
    workspace = tmp_path / "picked-subdir"
    workspace.mkdir()
    spec_cwd = tmp_path / "agent-spec-cwd"
    spec_cwd.mkdir()
    reg = SessionResourceRegistry(
        runner_workspace=workspace,
        per_session_workspace=False,
    )
    spec = SimpleNamespace(
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=str(spec_cwd),
            sandbox=OSEnvSandboxSpec(type="none"),
        )
    )

    env = reg.resolve_environment("conv_abs_eager", DEFAULT_ENVIRONMENT_ID, spec)

    assert env is not None
    # Compare via realpath because tmp_path on macOS goes through
    # /var → /private/var symlinks.
    assert os.path.realpath(env.cwd) == os.path.realpath(workspace)


@pytest.mark.asyncio
async def test_blocked_reason_survives_pane_redraws(tmp_path: Path) -> None:
    """The parked reason survives the pane redrawing underneath the dialog.

    Claude reports ``waitingFor`` once, when the dialog opens, and the pane
    keeps redrawing while it is up. Because the file owns status outright the
    pane publishes nothing, so there is no bare ``running`` to erase the reason
    — it stands until the file itself drops it.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("claude", "main", tmp_path)
    terminal_registry._by_conversation.setdefault("conv_reason", {})[("claude", "main")] = instance
    edges: list[tuple[str, str | None]] = []
    pollers: list[_FakeStatusPoller] = []
    registry.set_session_status_publisher(
        lambda _sid, status, reason=None: edges.append((status, reason))
    )

    def _fake_build(
        *,
        session_id: str,
        instance: object,
        on_status: object,
        on_failure: Callable[[str], None],
        on_replay: Callable[[str, str | None], None],
        on_background: object = None,
    ) -> _FakeStatusPoller:
        del session_id, instance, on_background
        poller = _FakeStatusPoller(on_status, on_failure)
        pollers.append(poller)
        return poller

    registry._build_claude_native_status_poller = _fake_build  # type: ignore[method-assign]

    callbacks: dict[str, object] = {}

    def _capture_watcher(
        on_idle: object | None = None,
        *,
        on_activity: object | None = None,
        on_exit: object | None = None,
        on_tick: object | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        idle_poll_backoff_allowed: object | None = None,
        replace: bool = False,
    ) -> None:
        del idle_threshold_s, poll_interval_s, idle_poll_backoff_allowed, replace
        callbacks["on_idle"] = on_idle
        callbacks["on_activity"] = on_activity
        callbacks["on_exit"] = on_exit
        callbacks["on_tick"] = on_tick

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[attr-defined]
    await registry.observe_required_terminal(
        "conv_reason", "claude", "main", instance, resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
    )

    poller = pollers[0]
    poller.active = True
    poller.blocked_on = "permission prompt"

    poller.emit("running", "permission prompt")
    callbacks["on_activity"]()  # pane redraw under the dialog
    callbacks["on_idle"]()  # and the quiet spells between redraws
    await asyncio.sleep(0)
    assert edges == [("running", "permission prompt")]

    # Dialog answered: the file drops the reason on its own edge.
    poller.blocked_on = None
    poller.emit("running", None)
    await asyncio.sleep(0)
    assert edges == [("running", "permission prompt"), ("running", None)]


@pytest.mark.parametrize(
    "raw,expected,why",
    [
        ("conv_abc123", "conv_abc123", "an ordinary id is untouched"),
        ("a" * 32, "a" * 32, "a uuid4().hex id is untouched"),
        ("a/b", "a_b", "a POSIX separator cannot survive"),
        ("a\\b", "a_b", "a Windows separator cannot survive either"),
        ("../..", ".._..", "separators go, leaving no traversal component"),
        ("..", "__", "a bare parent reference never survives"),
        (".", "_", "a bare self reference never survives"),
        ("", "_", "an empty id still yields a usable component"),
        ("a\x00b", "a_b", "a NUL cannot reach os.path.join"),
        ("a b", "a_b", "whitespace is normalized rather than quoted downstream"),
    ],
)
def test_sanitize_session_id_yields_one_safe_component(raw: str, expected: str, why: str) -> None:
    """``_sanitize_session_id`` must return a single, non-traversing path component.

    The id reaches the filesystem as a directory name under the runner
    workspace, so anything that could act as a separator or a parent reference
    has to be neutralized here. Uses an allowlist: the previous denylist
    stopped ``/`` and ``..`` but let a backslash through.
    """
    got = _sanitize_session_id(raw)

    assert got == expected, why
    # The invariants that actually matter, restated independently of the
    # table above so a wrong `expected` cannot make this vacuous.
    assert got, "must never be empty — it becomes a path component"
    assert "/" not in got and "\\" not in got, "must be a single component"
    assert set(got) != {"."}, "must not be '.' or '..'"


@pytest.mark.parametrize("windows", [False, True], ids=["posix", "windows"])
@pytest.mark.parametrize(
    "root_source",
    ["default", "tmpdir", "empty-tmpdir", "explicit", "explicit-only", "empty-explicit"],
)
def test_session_workspace_uses_platform_temp_default(
    tmp_path: Path, windows: bool, root_source: str
) -> None:
    native_temp = tmp_path / "native temp"
    native_temp.mkdir()
    tmpdir = tmp_path / "tmpdir"
    tmpdir.mkdir()
    explicit_root = tmp_path / "explicit-root"
    repo_root = Path(__file__).resolve().parents[2]
    env = {**os.environ, "TEMP": str(native_temp), "TMP": str(native_temp)}
    env.pop("TMPDIR", None)
    env.pop("OMNIGENT_RUNNER_OS_ENV_ROOT", None)
    if root_source in ("tmpdir", "explicit"):
        env["TMPDIR"] = str(tmpdir)
    elif root_source == "empty-tmpdir":
        env["TMPDIR"] = ""
    if root_source in ("explicit", "explicit-only"):
        env["OMNIGENT_RUNNER_OS_ENV_ROOT"] = str(explicit_root)
    elif root_source == "empty-explicit":
        env["OMNIGENT_RUNNER_OS_ENV_ROOT"] = ""

    # Reload only the registry in a child so platform branches cannot affect pytest.
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import importlib, json, os, sys, tempfile\n"
            "from omnigent import _platform\n"
            "from omnigent.runner import resource_registry\n"
            "_platform.IS_WINDOWS = sys.argv[1] == 'True'\n"
            "tempfile.tempdir = None\n"
            "def unavailable_tempdir():\n"
            "    raise OSError('no usable temporary directory')\n"
            "if sys.argv[2] != 'default':\n"
            "    tempfile.gettempdir = unavailable_tempdir\n"
            "importlib.reload(resource_registry)\n"
            "if sys.argv[2] in ('tmpdir', 'empty-tmpdir'):\n"
            "    imported_workspace = resource_registry._session_workspace('conv_temp')\n"
            "    os.environ['TMPDIR'] += '-changed'\n"
            "    assert resource_registry._session_workspace('conv_temp') == imported_workspace\n"
            "    del os.environ['TMPDIR']\n"
            "    assert resource_registry._session_workspace('conv_temp') == imported_workspace\n"
            "if sys.argv[2] == 'default' and _platform.IS_WINDOWS:\n"
            "    os.environ['TMPDIR'] = sys.argv[3]\n"
            "    expected = os.path.join(os.path.realpath(sys.argv[3]),\n"
            "                            'omnigent-sessions', 'conv_temp', 'workspace')\n"
            "    assert resource_registry._session_workspace('conv_temp') == expected\n"
            "    del os.environ['TMPDIR']\n"
            "    assert resource_registry._session_workspace('conv_temp') == expected\n"
            "    tempfile.tempdir = None\n"
            "print(json.dumps(resource_registry._session_workspace('conv_temp')))\n",
            str(windows),
            root_source,
            str(tmpdir),
        ],
        cwd=repo_root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    root = (native_temp if windows else Path("/tmp")) / "omnigent-sessions"
    if root_source == "tmpdir":
        root = tmpdir / "omnigent-sessions"
    elif root_source == "empty-tmpdir":
        root = Path("omnigent-sessions")
    elif root_source in ("explicit", "explicit-only"):
        root = explicit_root
    elif root_source == "empty-explicit":
        root = Path()
    assert (
        Path(json.loads(result.stdout)) == (repo_root / root / "conv_temp" / "workspace").resolve()
    )


def test_sanitize_session_id_keeps_traversal_out_of_the_workspace_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A hostile id cannot walk the session workspace out of the runner root.

    The unit test above pins the component; this pins the property callers
    actually depend on — that the joined path stays under the root.
    """
    monkeypatch.setenv("OMNIGENT_RUNNER_OS_ENV_ROOT", str(tmp_path))

    resolved = Path(_session_workspace("../../../../etc")).resolve()

    assert resolved.is_relative_to(tmp_path.resolve()), f"escaped the root: {resolved}"


# ── native bridge-dir reaping: live-session regression ──────────────────────


@pytest.mark.asyncio
async def test_cleanup_session_preserves_live_native_bridge_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cleanup_session must NOT delete a live session's native bridge dir.

    Bridge-dir deletion is deliberately kept OUT of cleanup_session because
    the in-place agent-switch reset (reset_session_state) reuses
    cleanup_session while the session — and its bridge — lives on. Wiring a
    reap in here would rmtree a live session's ``bridge.json`` +
    ``permission_hook.json`` and break approval routing until cold launch.
    This guard fails if any such deletion is ever wired back in.

    :param tmp_path: Pytest temp dir.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.harnesses.claude_native.bridge as claude_bridge

    monkeypatch.setattr(claude_bridge, "_BRIDGE_ROOT", tmp_path / "claude-native")
    monkeypatch.setattr(claude_bridge, "_TRUSTED_PARENT", tmp_path)

    # A live session's bridge dir: current-process owner.pid + the token and
    # permission-hook files that must survive an agent-switch reset.
    bridge_dir = claude_bridge.prepare_bridge_dir("conv_live", workspace=tmp_path)
    permission_hook = bridge_dir / "permission_hook.json"
    permission_hook.write_text("{}", encoding="utf-8")
    assert (bridge_dir / "bridge.json").exists()
    assert (bridge_dir / "owner.pid").exists()

    registry = SessionResourceRegistry()
    await registry.cleanup_session("conv_live")

    assert bridge_dir.exists()
    assert (bridge_dir / "bridge.json").exists()
    assert permission_hook.exists()


@pytest.mark.asyncio
async def test_claude_native_logs_input_ready_once_from_existing_snapshot(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_RUNNER_PRIMARY_SESSION_ID", "parent")
    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    callbacks, _, pollers, registry = await _observe_native_with_fake_poller(tmp_path, "child")
    instance = registry.terminal_registry.get("child", "claude", "main")
    assert instance is not None
    on_tick = callbacks["on_tick"]
    assert callable(on_tick)
    with monkeypatch.context() as patch:
        patch.setattr(
            "omnigent.harnesses.claude_native.bridge.claude_pane_text_ready",
            Mock(side_effect=RuntimeError("readiness observation failed")),
        )
        watcher_continues = instance._fire_watch_callback(on_tick, "tick")
        assert watcher_continues
        assert pollers[0].ticks == 1
    instance._remember_pane_snapshot("Sign in to Claude")
    on_tick()
    assert not any(getattr(r, "event_name", None) == "native_input_ready" for r in caplog.records)
    instance._remember_pane_snapshot("────────────────────\n❯ \n────────────────────")
    on_tick()
    on_tick()
    events = [r for r in caplog.records if getattr(r, "event_name", None) == "native_input_ready"]
    assert len(events) == 1
    assert events[0].session_id == "child"
    assert events[0].attributes["harness"] == "claude-native"
    assert events[0].attributes["terminal_instance_id"] == instance.diagnostic_id
    assert events[0].attributes["terminal_launch_id"] == instance.lifecycle_trace.launch_id


_AUTO_MODE_BILLING_NOTICE_PANE = """────────────────────────────────────────
  We're changing auto mode to no longer charge for classifier requests in Claude Code.
  However, this session isn't eligible because your requests go through
  gateway.example.com, which isn't compatible with this update.
  Nothing breaks: auto mode keeps working, and its classifier requests are billed as before.
  To fix it and access the new version of auto mode, ask your gateway to implement:
  https://code.claude.com/docs/en/auto-mode-classifier-billing
  Enter to continue · Esc to cancel
"""


async def _observe_native_capturing_tick(
    tmp_path: Path,
    session_id: str,
    terminal_name: str,
    resource_role: str,
    env: dict[str, str],
) -> tuple[object, TerminalInstance]:
    """Observe a native terminal and return its watcher ``on_tick`` callback.

    :returns: ``(on_tick, instance)`` for driving the input-ready probe.
    """
    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    registry.set_session_status_publisher(lambda *_args: None)
    registry.set_terminal_exit_publisher(lambda *_args: None)
    instance = make_test_terminal_instance(terminal_name, "main", tmp_path)
    instance.env = env
    terminal_registry._by_conversation.setdefault(session_id, {})[(terminal_name, "main")] = (
        instance
    )
    callbacks: dict[str, object] = {}

    def _capture_watcher(*_args: object, on_tick: object | None = None, **_kwargs: object) -> None:
        callbacks["on_tick"] = on_tick

    instance.start_idle_watcher_thread = _capture_watcher  # type: ignore[method-assign]
    await registry.observe_required_terminal(
        session_id, terminal_name, "main", instance, resource_role=resource_role
    )
    assert callable(callbacks["on_tick"])
    return callbacks["on_tick"], instance


def _input_ready_events(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event_name", None) == "native_input_ready"]


@pytest.mark.asyncio
async def test_pi_native_logs_input_ready_once_extension_marks_it(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.harnesses.pi_native import bridge as pi_bridge

    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    bridge_dir = tmp_path / "pi-bridge"
    bridge_dir.mkdir()
    # A marker from the previous Pi process must not survive the relaunch.
    (bridge_dir / "input_ready").write_text("", encoding="utf-8")
    _extension, config = pi_bridge.write_extension_files(
        bridge_dir,
        session_id="conv_pi",
        server_url="http://ap.example",
        conversation_url="http://ap.example/c/conv_pi",
    )
    on_tick, instance = await _observe_native_capturing_tick(
        tmp_path,
        "conv_pi",
        "pi",
        PI_NATIVE_TERMINAL_ROLE,
        {pi_bridge.PI_NATIVE_CONFIG_ENV_VAR: str(config)},
    )

    on_tick()  # type: ignore[operator]
    assert _input_ready_events(caplog) == []

    # What the extension's session_start writes once its inbox poller is armed.
    (bridge_dir / "input_ready").write_text("", encoding="utf-8")
    on_tick()  # type: ignore[operator]
    on_tick()  # type: ignore[operator]

    events = _input_ready_events(caplog)
    assert len(events) == 1
    assert events[0].session_id == "conv_pi"
    assert events[0].attributes["harness"] == "pi-native"
    assert events[0].attributes["terminal_instance_id"] == instance.diagnostic_id


@pytest.mark.asyncio
async def test_codex_native_logs_input_ready_once_thread_is_bound_to_session(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from omnigent.harnesses.codex_native import bridge as codex_bridge

    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    bridge_dir = tmp_path / "codex-bridge"
    bridge_dir.mkdir()
    codex_home = codex_bridge.codex_home_for_bridge_dir(bridge_dir)

    def _bind(session_id: str) -> None:
        codex_bridge.write_bridge_state(
            bridge_dir,
            codex_bridge.CodexNativeBridgeState(
                session_id=session_id,
                socket_path="ws://127.0.0.1:1",
                thread_id=f"thread_{session_id}",
                codex_home=str(codex_home),
            ),
        )

    # Thread-switch shape: the terminal moved to conv_new before the forwarder
    # rebinds bridge state, so conv_old's thread must not count as ready.
    _bind("conv_old")
    on_tick, _instance = await _observe_native_capturing_tick(
        tmp_path,
        "conv_new",
        "codex",
        CODEX_NATIVE_TERMINAL_ROLE,
        {"CODEX_HOME": str(codex_home)},
    )
    on_tick()  # type: ignore[operator]
    assert _input_ready_events(caplog) == []

    _bind("conv_new")
    on_tick()  # type: ignore[operator]
    on_tick()  # type: ignore[operator]

    events = _input_ready_events(caplog)
    assert len(events) == 1
    assert events[0].session_id == "conv_new"
    assert events[0].attributes["harness"] == "codex-native"


_CLAUDE_READY_PANE = "────────────────────\n❯ \n────────────────────"


@pytest.mark.asyncio
async def test_claude_native_acknowledges_billing_notice_after_input_was_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.harnesses.claude_native.bridge as claude_bridge

    callbacks, _, pollers, registry = await _observe_native_with_fake_poller(tmp_path, "child")
    instance = registry.terminal_registry.get("child", "claude", "main")
    assert instance is not None
    on_tick = callbacks["on_tick"]
    assert callable(on_tick)
    bridge_dir = tmp_path / "child-bridge"
    resolve_bridge = Mock(return_value=bridge_dir)
    acknowledge = Mock(return_value=False)
    monkeypatch.setattr(claude_bridge, "bridge_dir_for_conversation_id", resolve_bridge)
    monkeypatch.setattr(claude_bridge, "acknowledge_auto_mode_billing_notice", acknowledge)
    send_keys = Mock(side_effect=AssertionError("watcher must delegate guarded input"))
    monkeypatch.setattr(claude_bridge, "_run_tmux", send_keys)

    instance._remember_pane_snapshot(_CLAUDE_READY_PANE)
    on_tick()
    resolve_bridge.assert_not_called()
    acknowledge.assert_not_called()

    # A mid-turn notice still gets checked after the one-time readiness edge.
    # Repeated cached matches may already be stale; the bridge rechecks them.
    instance._remember_pane_snapshot(_AUTO_MODE_BILLING_NOTICE_PANE)
    on_tick()
    on_tick()

    assert acknowledge.call_count == 2
    acknowledge.assert_called_with(
        bridge_dir,
        expected_socket_path=str(instance.socket_path),
        expected_tmux_target=instance.tmux_target,
    )
    resolve_bridge.assert_called_with("child")
    send_keys.assert_not_called()
    assert pollers[0].ticks == 3


_CLAUDE_RM_PERMISSION_PANE = """────────────────────────────────────────
 Bash command
   rm -rf $STALE_DIR/*stale*
 Do you want to proceed?
 ❯ 1. Yes
   2. No
 Esc to cancel · Tab to amend
"""
_AUTO_DENY_COUNTDOWN_PANE = _CLAUDE_RM_PERMISSION_PANE.replace(
    " Do you want to proceed?",
    " ⚠ Claude Code will automatically deny this request in 1:55, to avoid blocking\n"
    " progress on an unattended session\n"
    " Do you want to proceed?",
)


@pytest.mark.asyncio
async def test_claude_native_cancels_auto_deny_countdown_while_a_hook_waits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.harnesses.claude_native.bridge as claude_bridge

    callbacks, _, _, registry = await _observe_native_with_fake_poller(tmp_path, "child")
    instance = registry.terminal_registry.get("child", "claude", "main")
    assert instance is not None
    on_tick = callbacks["on_tick"]
    assert callable(on_tick)
    launch_bridge = tmp_path / "launch-bridge"
    launch_bridge.mkdir()
    instance.args = ["--settings", str(launch_bridge / "claude-settings.json")]
    (launch_bridge / "bridge.json").write_text(json.dumps({"active_session_id": "child"}))
    (launch_bridge / "tmux.json").write_text(
        json.dumps({"socket_path": str(instance.socket_path), "tmux_target": instance.tmux_target})
    )
    marker = claude_bridge.approval_wait_marker_path("child", bridge_dir=launch_bridge)
    marker.parent.mkdir()
    claude_bridge.touch_approval_wait_marker(marker)
    sends: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        claude_bridge,
        "_capture_pane",
        lambda *_args: _CLAUDE_RM_PERMISSION_PANE if sends else _AUTO_DENY_COUNTDOWN_PANE,
    )
    monkeypatch.setattr(claude_bridge, "_run_tmux", lambda *args: sends.append(args))
    monkeypatch.setattr(claude_bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.0)

    instance._remember_pane_snapshot(_AUTO_DENY_COUNTDOWN_PANE)
    on_tick()

    assert sends == [(str(instance.socket_path), "send-keys", "-t", instance.tmux_target, "F12")]


@pytest.mark.asyncio
@pytest.mark.parametrize("transfer", [False, True])
@pytest.mark.parametrize("replace_during_tick", [False, True])
async def test_claude_native_billing_acknowledgement_uses_original_launch_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    transfer: bool,
    replace_during_tick: bool,
) -> None:
    import omnigent.harnesses.claude_native.bridge as claude_bridge

    callbacks, _, pollers, registry = await _observe_native_with_fake_poller(tmp_path, "source")
    instance = registry.terminal_registry.get("source", "claude", "main")
    assert instance is not None
    original_bridge = tmp_path / "cli-direct-bridge"
    instance.args = ["--settings", str(original_bridge / "claude-settings.json")]
    resolve_conversation_bridge = Mock(side_effect=AssertionError("wrong bridge identity"))
    acknowledge = Mock(return_value=True)
    monkeypatch.setattr(
        claude_bridge, "bridge_dir_for_conversation_id", resolve_conversation_bridge
    )
    monkeypatch.setattr(claude_bridge, "acknowledge_auto_mode_billing_notice", acknowledge)

    if transfer:
        moved = await registry.transfer_terminal("source", "target", "terminal_claude_main")
        assert moved is not None
        assert registry.terminal_registry.get("target", "claude", "main") is instance
    on_tick = callbacks["on_tick"]
    assert callable(on_tick)
    if replace_during_tick:
        poller = pollers[-1]
        original_tick = poller.tick

        def replace_after_read() -> None:
            original_tick()
            registry.terminal_registry._by_conversation["target" if transfer else "source"][
                ("claude", "main")
            ] = make_test_terminal_instance("claude", "main", tmp_path / "replacement")

        monkeypatch.setattr(poller, "tick", replace_after_read)
    instance._remember_pane_snapshot(_AUTO_MODE_BILLING_NOTICE_PANE)
    on_tick()

    if replace_during_tick:
        acknowledge.assert_not_called()
        resolve_conversation_bridge.assert_not_called()
        assert poller.ticks == 1
        return
    acknowledge.assert_called_once_with(
        original_bridge,
        expected_socket_path=str(instance.socket_path),
        expected_tmux_target=instance.tmux_target,
    )
    resolve_conversation_bridge.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pane",
    [
        "",
        _CLAUDE_READY_PANE,
        "────────────────────\nDo you want to run this command?\nEnter to select · Esc to cancel",
        _AUTO_MODE_BILLING_NOTICE_PANE + _CLAUDE_READY_PANE,
    ],
)
async def test_claude_native_ignores_other_panes_without_attempting_acknowledgement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pane: str,
) -> None:
    import omnigent.harnesses.claude_native.bridge as claude_bridge

    callbacks, _, _, registry = await _observe_native_with_fake_poller(tmp_path, "child")
    instance = registry.terminal_registry.get("child", "claude", "main")
    assert instance is not None
    on_tick = callbacks["on_tick"]
    assert callable(on_tick)
    resolve_bridge = Mock()
    acknowledge = Mock()
    monkeypatch.setattr(claude_bridge, "bridge_dir_for_conversation_id", resolve_bridge)
    monkeypatch.setattr(claude_bridge, "acknowledge_auto_mode_billing_notice", acknowledge)

    instance._remember_pane_snapshot(pane)
    on_tick()

    resolve_bridge.assert_not_called()
    acknowledge.assert_not_called()


@pytest.mark.asyncio
async def test_claude_native_billing_acknowledgement_error_preserves_watcher(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import omnigent.harnesses.claude_native.bridge as claude_bridge

    callbacks, _, pollers, registry = await _observe_native_with_fake_poller(tmp_path, "child")
    instance = registry.terminal_registry.get("child", "claude", "main")
    assert instance is not None
    on_tick = callbacks["on_tick"]
    assert callable(on_tick)
    acknowledge = Mock(side_effect=RuntimeError("capture unavailable"))
    monkeypatch.setattr(claude_bridge, "acknowledge_auto_mode_billing_notice", acknowledge)
    caplog.set_level(logging.DEBUG, logger="omnigent.runner.resource_registry")

    instance._remember_pane_snapshot(_AUTO_MODE_BILLING_NOTICE_PANE)
    assert instance._fire_watch_callback(on_tick, "tick")
    instance._remember_pane_snapshot(_CLAUDE_READY_PANE)
    assert instance._fire_watch_callback(on_tick, "tick")

    assert pollers[0].ticks == 2
    acknowledge.assert_called_once()
    failure = next(
        r for r in caplog.records if "Claude terminal dialog keypress failed" in r.message
    )
    assert failure.session_id == "child"
    assert any(getattr(r, "event_name", None) == "native_input_ready" for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [None, PI_NATIVE_TERMINAL_ROLE])
async def test_non_claude_terminal_never_acknowledges_billing_notice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str | None,
) -> None:
    import omnigent.harnesses.claude_native.bridge as claude_bridge

    terminal_registry = TerminalRegistry()
    registry = SessionResourceRegistry(terminal_registry=terminal_registry)
    instance = make_test_terminal_instance("shell", "main", tmp_path)
    instance._remember_pane_snapshot(_AUTO_MODE_BILLING_NOTICE_PANE)
    start_watcher = Mock()
    monkeypatch.setattr(instance, "start_idle_watcher_thread", start_watcher)
    acknowledge = Mock()
    monkeypatch.setattr(claude_bridge, "acknowledge_auto_mode_billing_notice", acknowledge)
    registry.set_session_status_publisher(lambda _sid, _status, _reason=None: None)
    registry.set_terminal_activity_publisher(lambda _sid, _rid: None)

    await registry.observe_required_terminal(
        "child", "shell", "main", instance, resource_role=role
    )
    start_watcher.assert_called_once()
    on_tick = start_watcher.call_args.kwargs.get("on_tick")
    if on_tick is not None:
        on_tick()

    acknowledge.assert_not_called()


@pytest.mark.parametrize("retire_during_replacement", [False, True])
async def test_cancelled_tool_environment_replacement_closes_the_unused_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retire_during_replacement: bool
) -> None:
    """Cancellation closes an undelivered lease even if session cleanup already retired it."""
    import omnigent.inner.os_env as os_env_module

    close_started = threading.Event()
    release_close = threading.Event()

    class _SlowCloseEnvironment(_FakeOSEnvironment):
        def close(self) -> None:
            close_started.set()
            assert release_close.wait(timeout=5)
            super().close()

    created: list[_SlowCloseEnvironment] = []

    def _create(spec: OSEnvSpec, **kwargs: object) -> _SlowCloseEnvironment:
        del kwargs
        created.append(_SlowCloseEnvironment(spec=spec, cwd=Path(spec.cwd or ".")))
        return created[-1]

    monkeypatch.setattr(os_env_module, "create_os_environment", _create)
    registry = SessionResourceRegistry()
    old_spec = _agent_spec_with_sandbox_none(tmp_path / "old").os_env
    new_spec = _agent_spec_with_sandbox_none(tmp_path / "new").os_env

    first = await registry.lease_tool_environment("conv", old_spec)
    assert first is not None
    await first.release(reusable=True)

    replacing = asyncio.create_task(registry.lease_tool_environment("conv", new_spec))
    assert await asyncio.to_thread(close_started.wait, 5)
    if retire_during_replacement:
        await registry.cleanup_session("conv")
    replacing.cancel()
    release_close.set()
    with pytest.raises(asyncio.CancelledError):
        await replacing

    lease = await registry.lease_tool_environment("conv", new_spec)
    assert lease is not None
    assert created[0]._closed and created[1]._closed
    assert lease.environment is created[2]
    await lease.release(reusable=True)
    await registry.cleanup_session("conv")
    assert created[2]._closed


async def test_failed_tool_environment_replacement_keeps_the_old_one_owned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spec change whose environment cannot be built leaves the old one for cleanup."""
    import omnigent.inner.os_env as os_env_module

    def _create(spec: OSEnvSpec, **kwargs: object) -> _FakeOSEnvironment:
        del kwargs
        if spec.start_in_scratch:
            raise ValueError("os_env.start_in_scratch requires an active sandbox")
        return _FakeOSEnvironment(spec=spec, cwd=Path(spec.cwd or "."))

    monkeypatch.setattr(os_env_module, "create_os_environment", _create)
    registry = SessionResourceRegistry()
    spec = _agent_spec_with_sandbox_none(tmp_path).os_env
    first = await registry.lease_tool_environment("conv", spec)
    assert first is not None
    await first.release(reusable=True)

    with pytest.raises(ValueError, match="start_in_scratch"):
        await registry.lease_tool_environment("conv", replace(spec, start_in_scratch=True))

    environment = first.environment
    assert isinstance(environment, _FakeOSEnvironment)
    assert not environment._closed
    await registry.cleanup_session("conv")
    assert environment._closed


@pytest.mark.parametrize(
    "changed_key,hold_first",
    [
        pytest.param("sandbox", False, id="sandbox"),
        pytest.param("session", False, id="session"),
        pytest.param("environment", False, id="environment"),
        pytest.param("environment", True, id="held-environment"),
        pytest.param("cwd-symlink", False, marks=pytest.mark.posix_only, id="cwd-symlink"),
    ],
)
async def test_tool_environment_reuse_checks_session_spec_and_resolved_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_key: str, hold_first: bool
) -> None:
    """Only an unchanged session, spec and resolved workspace/policy reuse the lease."""
    import omnigent.inner.os_env as os_env_module
    import omnigent.runner.resource_registry as registry_module
    from omnigent.inner.sandbox import resolve_sandbox

    monkeypatch.setattr(
        os_env_module,
        "create_os_environment",
        lambda spec, **kwargs: _FakeOSEnvironment(spec=spec, cwd=Path(spec.cwd or ".").resolve()),
    )
    masked = [tmp_path / "first"]
    monkeypatch.setattr(
        registry_module,
        "resolve_sandbox",
        lambda spec, cwd: replace(resolve_sandbox(spec, cwd), mask_paths=list(masked)),
    )
    registry = SessionResourceRegistry()
    spec = _agent_spec_with_sandbox_none(tmp_path / "workspace").os_env
    if changed_key == "cwd-symlink":
        link = tmp_path / "link"
        link.symlink_to(spec.cwd, target_is_directory=True)
        spec = replace(spec, cwd=str(link))

    first = await registry.lease_tool_environment("conv", spec)
    assert first is not None
    if not hold_first:
        await first.release(reusable=True)
        again = await registry.lease_tool_environment("conv", spec)
        assert again is first
        await again.release(reusable=True)

    changed_spec = spec
    session_id = "conv"
    if changed_key == "sandbox":
        masked[0] = tmp_path / "retargeted"
    elif changed_key == "session":
        session_id = "other"
    elif changed_key == "environment":
        changed_spec = replace(
            spec,
            sandbox=replace(spec.sandbox, env_passthrough=["TEST_HARMLESS_PASSTHROUGH"]),
        )
    elif changed_key == "cwd-symlink":
        target = tmp_path / "retargeted-workspace"
        target.mkdir()
        link.unlink()
        link.symlink_to(target, target_is_directory=True)

    rebuilt = await registry.lease_tool_environment(session_id, changed_spec)
    assert rebuilt is not None and rebuilt is not first
    assert isinstance(first.environment, _FakeOSEnvironment)
    assert first.environment._closed is (changed_key != "session" and not hold_first)
    if hold_first:
        await first.release(reusable=True)
        assert first.environment._closed
        assert isinstance(rebuilt.environment, _FakeOSEnvironment)
        assert not rebuilt.environment._closed
    await rebuilt.release(reusable=True)
    again = await registry.lease_tool_environment(session_id, changed_spec)
    assert again is rebuilt
    await again.release(reusable=True)

    if changed_key in {"session", "environment"}:
        restored = await registry.lease_tool_environment("conv", spec)
        assert restored is not None
        if changed_key == "session":
            assert restored is first
        else:
            assert restored is not first and restored is not rebuilt
            assert isinstance(rebuilt.environment, _FakeOSEnvironment)
            assert rebuilt.environment._closed
        await restored.release(reusable=True)

    await registry.cleanup_session("conv")
    await registry.cleanup_session("other")
    assert first.environment._closed
    assert isinstance(rebuilt.environment, _FakeOSEnvironment) and rebuilt.environment._closed


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["status_file", "osc"])
@pytest.mark.parametrize("logging_fails", [False, True])
async def test_status_publication_logs_cached_report_once_per_edge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    source: str,
    logging_fails: bool,
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.runner.resource_registry")
    report = tmp_path / "osc.json" if source == "osc" else None
    on_tick, statuses, registry, status_file = await _observe_native_with_real_poller(
        tmp_path, monkeypatch, "conv_logs", program_status_path=report
    )
    status_file.write_text(
        json.dumps(
            {
                "kind": "interactive",
                "status": "busy",
                "statusUpdatedAt": 123,
                "updatedAt": 456,
            }
        )
    )
    if report is not None:
        report.write_text(
            json.dumps(
                {
                    "relay_pid": os.getpid(),
                    "pid": 123,
                    "status": {
                        "state": "working",
                        "app": "claude-code",
                        "message": "private text",
                    },
                }
            )
        )
    from omnigent.runner import resource_registry

    original = resource_registry._logger.info

    def info(message: str, *args: object, **kwargs: object) -> None:
        if logging_fails and message.startswith("Claude native status published"):
            raise OSError("log destination unavailable")
        original(message, *args, **kwargs)

    monkeypatch.setattr(resource_registry._logger, "info", info)
    on_tick()
    await asyncio.sleep(0)
    on_tick()  # Neither an unchanged poll nor a same-status resync publishes.
    registry._status_pollers["conv_logs"].resync()
    on_tick()
    await asyncio.sleep(0)
    assert statuses == ["running"]
    registry.note_external_session_status("conv_logs", "idle")
    on_tick()  # Claude is still busy inside its Stop hooks.
    if report is None:
        # Metadata can change without invalidating this already-queued status replay.
        modified = status_file.stat().st_mtime_ns + 1_000_000_000
        record = json.loads(status_file.read_text())
        record["updatedAt"] = 789
        status_file.write_text(json.dumps(record))
        os.utime(status_file, ns=(modified, modified))
        on_tick()
    await asyncio.sleep(0)
    assert statuses == ["running", "running"]
    rows = [
        r.getMessage()
        for r in caplog.records
        if r.msg.startswith("Claude native status published")
    ]
    assert "private text" not in " ".join(rows)
    if logging_fails:
        assert rows == []
    else:
        assert len(rows) == 2
        for row, replay in zip(rows, [False, True], strict=True):
            assert "session=conv_logs status=running" in row
            assert f"source={source} replay={replay}" in row
            assert (
                "raw=working statusUpdatedAt=None updatedAt=None"
                if report
                else "raw=busy statusUpdatedAt=123 updatedAt=456"
            ) in row
