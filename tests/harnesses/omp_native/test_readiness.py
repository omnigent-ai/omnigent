"""Readiness tests for the native omp harness executable resolution.

Mirrors the codex-native readiness pattern (``_find_codex_cli`` +
``HARNESS_NOT_CONFIGURED``): the omp launch resolver must honor
``OMNIGENT_OMP_PATH``, fall back to ``omp`` on ``PATH``, and raise an
actionable ``HARNESS_NOT_CONFIGURED`` error when no omp CLI exists — never
a generic launch failure.

The resolver's ``which`` seam is injected in every test so results stay
deterministic regardless of whether a real ``omp`` happens to be installed
on the test machine (the shared ``resolve_cli_binary`` ladder also probes
common global-install dirs).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.omp_native.main import (
    _find_omp_cli,
    resolve_omp_executable,
)


@pytest.fixture(autouse=True)
def _clear_auto_approve_cache() -> None:
    """Reset the feature-probe cache between tests.

    The cache is keyed by executable path + mtime; without this, a probe
    result cached by one test (same fake path, same real binary mtime)
    would leak into the next.
    """
    import omnigent.harnesses.omp_native.main as omp_main

    omp_main._AUTO_APPROVE_PROBE_CACHE.clear()


def test_find_omp_cli_honors_omp_path_override() -> None:
    """``OMNIGENT_OMP_PATH`` pointing at an executable wins over PATH."""
    env = {"OMNIGENT_OMP_PATH": "/custom/bin/omp"}
    seen: list[str] = []

    def fake_which(name: str) -> str | None:
        seen.append(name)
        return f"/resolved/{Path(name).name}" if name == "/custom/bin/omp" else None

    assert _find_omp_cli(env=env, which=fake_which) == "/resolved/omp"
    assert seen == ["/custom/bin/omp"]


def test_find_omp_cli_falls_back_to_path_omp() -> None:
    """Without the override, the resolver looks up plain ``omp`` on PATH."""
    env: dict[str, str] = {}
    seen: list[str] = []

    def fake_which(name: str) -> str | None:
        seen.append(name)
        return "/opt/omp/bin/omp" if name == "omp" else None

    assert _find_omp_cli(env=env, which=fake_which) == "/opt/omp/bin/omp"
    assert seen == ["omp"]


def test_find_omp_cli_returns_none_when_unresolvable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No override and no PATH entry resolves to ``None``.

    The shared resolver's global-install ladder always probes the real
    filesystem, so it is stubbed empty here to stay deterministic on
    machines that happen to have omp installed.
    """
    monkeypatch.setattr("omnigent._platform._cli_fallback_dirs", lambda: ())
    env: dict[str, str] = {}
    assert _find_omp_cli(env=env, which=lambda _name: None) is None


def test_resolve_omp_executable_raises_harness_not_configured_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing omp CLI raises ``HARNESS_NOT_CONFIGURED`` with the remedy hint.

    Mirrors the codex-native missing-CLI contract: the runner maps this code
    to an actionable 412 instead of a generic 500.
    """
    monkeypatch.setattr("omnigent.harnesses.omp_native.main._find_omp_cli", lambda **_kw: None)

    with pytest.raises(OmnigentError) as exc_info:
        resolve_omp_executable(which=lambda _name: None)

    assert exc_info.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert "OMNIGENT_OMP_PATH" in exc_info.value.message
    assert "omp" in exc_info.value.message.lower()


def test_resolve_omp_executable_returns_resolved_path() -> None:
    """When omp resolves, the executable path is returned unchanged."""
    resolved = resolve_omp_executable(
        env={"OMNIGENT_OMP_PATH": "/custom/omp"},
        which=lambda name: "/custom/omp" if name == "/custom/omp" else None,
    )
    assert resolved == "/custom/omp"


def test_omp_supports_auto_approve_detects_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe returns True when ``omp --help`` lists ``--auto-approve``."""
    import omnigent.harnesses.omp_native.main as omp_main

    class _Proc:
        returncode = 0
        stdout = "--auto-approve                    Auto-approve all tool calls\n"

    monkeypatch.setattr(omp_main.subprocess, "run", lambda *_a, **_k: _Proc())
    assert omp_main.omp_supports_auto_approve("/usr/bin/omp") is True


def test_omp_supports_auto_approve_fails_open_on_probe_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe error (missing binary, timeout) returns False, never raises.

    omp errors hard on unknown flags, so a false True is a hard spawn error;
    the probe must fail open so an older omp keeps working without the flag.
    """
    import omnigent.harnesses.omp_native.main as omp_main

    def _boom(*_a, **_k):
        raise OSError("no such executable")

    monkeypatch.setattr(omp_main.subprocess, "run", _boom)
    assert omp_main.omp_supports_auto_approve("/no/such/omp") is False


def test_omp_supports_auto_approve_requires_token_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prose mentions of 'auto-approve' do not trigger a false positive.

    The ``--plan-yolo`` help line says "auto-approve the plan" without the
    flag existing; a bare substring match would wrongly inject ``--auto-
    approve`` and hard-fail the spawn on an older omp.
    """
    import omnigent.harnesses.omp_native.main as omp_main

    class _Proc:
        returncode = 0
        stdout = "  --plan-yolo   ... auto-approve the plan on the model's first resolve call\n"

    monkeypatch.setattr(omp_main.subprocess, "run", lambda *_a, **_k: _Proc())
    assert omp_main.omp_supports_auto_approve("/usr/bin/omp") is False


def test_omp_supports_auto_approve_caches_per_binary_generation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The ``--help`` probe runs at most once per executable path + mtime.

    Repeated launches of the same binary must not re-spawn ``omp --help``
    (a ~15s subprocess on the launch path); an mtime change (an omp upgrade)
    must re-probe so a new binary's flag support is picked up.
    """
    import omnigent.harnesses.omp_native.main as omp_main

    exe = tmp_path / "omp"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)

    calls: list[str] = []

    class _Proc:
        returncode = 0
        stdout = "--auto-approve   Auto-approve all tool calls\n"

    def _run(argv: list[str], **_kwargs: object) -> _Proc:
        calls.append(argv[0])
        return _Proc()

    monkeypatch.setattr(omp_main.subprocess, "run", _run)

    # First probe: runs the subprocess and caches the result.
    assert omp_main.omp_supports_auto_approve(str(exe)) is True
    assert len(calls) == 1
    # Second probe, same path + mtime: served from the cache, no subprocess.
    assert omp_main.omp_supports_auto_approve(str(exe)) is True
    assert len(calls) == 1

    # Bump the mtime (simulates an omp upgrade): the cache must re-probe.
    import os

    st = exe.stat()
    os.utime(exe, (st.st_atime + 10, st.st_mtime + 10))
    assert omp_main.omp_supports_auto_approve(str(exe)) is True
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_readiness_gate_raises_when_extension_never_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The omp readiness gate fails the launch when the marker never appears.

    Without the gate, an omp whose bridge extension fails to load keeps
    running in ``--auto-approve`` yolo mode with no Omnigent policy gate. The
    gate must raise ``HARNESS_NOT_CONFIGURED`` (a client-safe 412) rather than
    let an ungated session run.
    """
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.runner.native.orchestration import _await_native_extension_ready

    class _Instance:
        running = True

        async def is_alive(self) -> bool:
            return True

        env: dict[str, str] = {}

    class _TerminalRegistry:
        def get(self, _sid: str, _name: str, _key: str) -> _Instance:
            return _Instance()

    class _Registry:
        # The gate probes resource_registry.terminal_registry.get(...); a None
        # registry would skip the gate, so this test supplies a live one.
        terminal_registry = _TerminalRegistry()

    # native_input_ready reads the marker via instance.env; an empty env never
    # finds it, so the gate must time out and raise.
    monkeypatch.setattr(
        "omnigent.harnesses.pi_native.bridge.native_input_ready", lambda *_a: False
    )
    with pytest.raises(OmnigentError) as exc_info:
        await _await_native_extension_ready(
            session_id="conv_1",
            resource_registry=_Registry(),  # type: ignore[arg-type]
            terminal_name="omp",
            timeout_s=0.3,
        )
    assert exc_info.value.code == ErrorCode.HARNESS_NOT_CONFIGURED


@pytest.mark.asyncio
async def test_readiness_gate_passes_when_marker_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate returns as soon as the extension reports ready."""
    from omnigent.runner.native.orchestration import _await_native_extension_ready

    class _Instance:
        running = True

        async def is_alive(self) -> bool:
            return True

        env: dict[str, str] = {}

    class _TerminalRegistry:
        def get(self, _sid: str, _name: str, _key: str) -> _Instance:
            return _Instance()

    class _Registry:
        terminal_registry = _TerminalRegistry()

    monkeypatch.setattr("omnigent.harnesses.pi_native.bridge.native_input_ready", lambda *_a: True)
    # Returns without raising once the marker is present.
    await _await_native_extension_ready(
        session_id="conv_1",
        resource_registry=_Registry(),  # type: ignore[arg-type]
        terminal_name="omp",
        timeout_s=0.3,
    )


@pytest.mark.asyncio
async def test_readiness_gate_skips_when_no_terminal_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registry without a live terminal (test doubles) is not blocked on.

    Fake registries in the unit/e2e suite expose ``terminal_registry = None``;
    the gate must return immediately so those launches stay fast and green.
    """
    from omnigent.runner.native.orchestration import _await_native_extension_ready

    class _Registry:
        terminal_registry = None

    # No terminal registry: the gate returns without probing or raising.
    await _await_native_extension_ready(
        session_id="conv_1",
        resource_registry=_Registry(),  # type: ignore[arg-type]
        terminal_name="omp",
        timeout_s=0.3,
    )


def test_omp_skills_args_translates_the_filter() -> None:
    """``skills_filter`` maps onto omp's ``--no-skills`` / ``--skills`` knobs."""
    from omnigent.harnesses.omp_native.main import omp_skills_args

    # "all" (and unknown shapes) add no flags: omp auto-discovery runs.
    assert omp_skills_args("all") == []
    assert omp_skills_args(object()) == []
    # "none" suppresses discovery AND loading.
    assert omp_skills_args("none") == ["--no-skills"]
    # A name list becomes a comma-separated allowlist; non-strings are dropped.
    assert omp_skills_args(["git", "docker"]) == ["--skills=git,docker"]
    assert omp_skills_args(["git", 5, None]) == ["--skills=git"]
    # An empty name list adds no flag (omp defaults: auto-discovery on).
    assert omp_skills_args([]) == []


def test_omp_identity_carries_the_harness_seams() -> None:
    """``OMP_IDENTITY`` names omp's agent/label/terminal, distinct from pi's."""
    from omnigent.harnesses.omp_native.main import OMP_IDENTITY

    assert OMP_IDENTITY.agent_name == "omp-native-ui"
    assert OMP_IDENTITY.wrapper_label == "omp-native-ui"
    assert OMP_IDENTITY.terminal_name == "omp"
    assert OMP_IDENTITY.terminal_session_key == "main"
    assert OMP_IDENTITY.display_name == "omp"
    # The session labels carry the omp wrapper label (the resume picker filters
    # on it), and the bundle filename keys off the agent name.
    assert OMP_IDENTITY.session_labels["omnigent.ui"] == "terminal"
    assert OMP_IDENTITY.bundle_filename == "omp-native-ui.tar.gz"
    # The terminal resource id is the deterministic omp terminal, not pi's.
    assert OMP_IDENTITY.terminal_resource_id() != "terminal_pi_main"
    assert "omp" in OMP_IDENTITY.terminal_resource_id()


def test_pi_identity_is_the_unchanged_default() -> None:
    """The launch machinery defaults to pi, so pi behavior is bit-identical."""
    from omnigent.harnesses.pi_native.main import _SESSION_LABELS, PI_IDENTITY

    assert PI_IDENTITY.agent_name == "pi-native-ui"
    assert PI_IDENTITY.terminal_name == "pi"
    # The identity's labels match the module's historical _SESSION_LABELS.
    assert PI_IDENTITY.session_labels == _SESSION_LABELS
    assert PI_IDENTITY.bundle_filename == "pi-native-ui.tar.gz"


def test_run_omp_native_requires_a_resolved_server() -> None:
    """``run_omp_native`` raises a usage error when the server is unresolved."""
    import click

    from omnigent.harnesses.omp_native.main import run_omp_native

    with pytest.raises(click.ClickException) as exc_info:
        run_omp_native(server=None, session_id=None)
    assert "resolved Omnigent server URL" in str(exc_info.value.message)


def test_run_omp_native_reuses_the_pi_launch_machinery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run_omp_native`` drives the shared pi launch path with the omp identity.

    omp speaks pi's RPC protocol, so it reuses ``_run_with_remote_server``
    rather than duplicating it; the omp identity (agent/label/terminal) is what
    must reach that call.
    """
    from omnigent.harnesses import omp_native, pi_native
    from omnigent.harnesses.omp_native.main import OMP_IDENTITY, run_omp_native

    captured: dict[str, object] = {}

    def _fake_run(*args: object, **kwargs: object) -> None:
        captured["args"] = args
        captured["kwargs"] = kwargs

    # tmux preflight must pass for the launch to reach the remote-server call.
    # The preflight helper lives in pi_native.main, so patch its shutil there.
    monkeypatch.setattr(pi_native.main.shutil, "which", lambda name: "/usr/bin/tmux")
    # run_omp_native calls the _run_with_remote_server name bound in its own
    # module (imported from pi_native.main), so patch that reference.
    monkeypatch.setattr(omp_native.main, "_run_with_remote_server", _fake_run)

    run_omp_native(server="http://ap.example", session_id=None)

    assert captured["kwargs"]["identity"] is OMP_IDENTITY
    # The spec path is the materialized omp-native-ui wrapper spec.
    assert captured["args"][1].name == "omp-native-ui.yaml"
