"""E2E happy-path: an omp-native session launches with the omp executable.

oh-my-pi (``omp``) is a pi-family coding agent that speaks pi's
``--mode rpc`` JSONL protocol, so it rides the pi-native bridge: the same
generated extension, the same terminal mechanics. What makes it a distinct
harness is *which executable the runner spawns* and the *harness identity*
 stamped on the launch.

This test drives the real ``_launch_omp`` adapter end-to-end through
``_auto_create_pi_terminal`` (the production launch path) with a fake
resource registry and server client, and asserts the omp-specific contract:

* the spawned command resolves from ``OMNIGENT_OMP_PATH`` (falling back to
  ``omp`` on ``PATH``) — never from pi's resolver, which would launch the
  wrong binary;
* the omp version floor is *not* enforced (omp versions on its own clock,
  unlike pi);
* the terminal is built under the ``omp-native`` harness identity.

It runs against a fake server client (no live LLM, no credentials) and skips
cleanly when ``node`` is absent, matching the other native-harness e2e tests.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.entities.session_resources import SessionResourceView, terminal_resource_id
from omnigent.runner.native.orchestration import (
    NativeLaunchContext,
    _cancel_auto_forwarder_task,
    _launch_omp,
)
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.spec.types import AgentSpec, ExecutorSpec


class _SnapshotClient:
    """A fake runner->server client.

    Answers the only two reads the launch path makes: the session snapshot
    (``GET /v1/sessions/<id>``) and the feature/info probe
    (``GET /v1/info``). Both return benign, credential-free bodies so the
    launch proceeds down the no-provider, no-credential path.
    """

    def __init__(self, workspace: Path) -> None:
        self._workspace = workspace

    async def get(
        self, url: str, *, timeout: float, params: dict[str, str] | None = None
    ) -> httpx.Response:
        if "/v1/info" in url:
            # No feature flags on, no memory: the launch skips the workflow
            # tool relay and the memory guidance without any server round-trip
            # beyond this read.
            return httpx.Response(
                200,
                json={"features": {}, "memory": False},
                request=httpx.Request("GET", url),
            )
        # Session snapshot: fresh, no launch args / external id / labels.
        return httpx.Response(
            200,
            json={
                "workspace": str(self._workspace),
                "terminal_launch_args": None,
                "external_session_id": None,
                "labels": {},
            },
            request=httpx.Request("GET", url),
        )

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        # Launch notices / events are fire-and-forget; accept them silently.
        return httpx.Response(200, json={}, request=httpx.Request("POST", url))


class _CapturingRegistry(SessionResourceRegistry):
    """Records the terminal spec the launch path builds (command + args + env)."""

    terminal_registry = None

    def __init__(self) -> None:
        self.launched: dict[str, Any] = {}

    async def launch_required_terminal(
        self,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: Any,
        *,
        resource_role: str | None = None,
        parent_os_env: Any = None,
    ) -> SessionResourceView:
        del parent_os_env
        self.launched["command"] = spec.command
        self.launched["args"] = list(spec.args)
        self.launched["env"] = dict(spec.env)
        self.launched["terminal_name"] = terminal_name
        self.launched["resource_role"] = resource_role
        return SessionResourceView(
            id=terminal_resource_id(terminal_name, session_key),
            type="terminal",
            session_id=session_id,
            name=terminal_name,
        )


@pytest.mark.asyncio
async def test_omp_native_terminal_is_registered_under_its_own_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The launch path must register the pane as ``terminal_omp_main``, not pi's.

    Regression guard for the resume hang: the CLI ensure path waits on
    ``OMP_IDENTITY.terminal_resource_id()`` == ``terminal_omp_main``, but
    ``_auto_create_pi_terminal`` once registered every omp pane as
    ``terminal_pi_main`` (hardcoded ``terminal_name="pi"``), so every omp
    resume timed out on a terminal that existed only under the wrong id.
    """
    session_id = "conv_omp_terminal_identity_e2e"
    import omnigent.harnesses.pi_native.bridge as pi_bridge

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner_dir = tmp_path / "runner"
    runner_dir.mkdir()
    monkeypatch.chdir(runner_dir)
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    omp_path = tmp_path / "bin" / "omp-fixture"
    omp_path.parent.mkdir(parents=True, exist_ok=True)
    omp_path.write_text("#!/bin/sh\nexit 0\n")
    omp_path.chmod(0o755)
    monkeypatch.setenv("OMNIGENT_OMP_PATH", str(omp_path))

    registry = _CapturingRegistry()
    spec = AgentSpec(
        spec_version=1,
        name="omp-native-ui",
        executor=ExecutorSpec(type="omnigent", config={"harness": "omp-native"}),
    )
    ctx = NativeLaunchContext(
        session_id=session_id,
        resource_registry=registry,
        publish_event=lambda _sid, _event: None,
        server_client=_SnapshotClient(workspace),  # type: ignore[arg-type]
        agent_spec=spec,
    )

    try:
        view = await _launch_omp(ctx)
    finally:
        await _cancel_auto_forwarder_task(session_id)

    # The pane is keyed under omp's own terminal name and role — the exact
    # identity the CLI's ensure path (OMP_IDENTITY) waits for.
    assert registry.launched["terminal_name"] == "omp"
    assert registry.launched["resource_role"] == "omp-native"
    assert view.id == "terminal_omp_main"


@pytest.mark.asyncio
async def test_omp_native_session_launches_with_omp_executable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An omp-native session launches the omp executable, not pi's.

    The harness resolves the spawned binary from ``OMNIGENT_OMP_PATH`` and
    skips pi's version floor. If the launch ever fell back to pi's resolver
    (or enforced pi's floor), this test fails: the command would name pi, or
    the launch would raise on a missing pi version.
    """
    if shutil.which("node") is None:
        pytest.skip("node is required for the omp-native launch e2e test")

    import omnigent.harnesses.pi_native.bridge as pi_bridge

    session_id = "conv_omp_launch_e2e"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner_dir = tmp_path / "runner"
    runner_dir.mkdir()
    monkeypatch.chdir(runner_dir)
    # Redirect the bridge tree into tmp so the generated extension/config land
    # somewhere isolated and inspectable, away from the real ~/.omnigent tree.
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    # No daemon auth token: the launch skips the credential forwarder task.
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    # Pin the omp executable so the assertion does not depend on PATH.
    omp_path = tmp_path / "bin" / "omp-fixture"
    omp_path.parent.mkdir(parents=True, exist_ok=True)
    omp_path.write_text("#!/bin/sh\nexit 0\n")
    omp_path.chmod(0o755)
    monkeypatch.setenv("OMNIGENT_OMP_PATH", str(omp_path))

    registry = _CapturingRegistry()
    spec = AgentSpec(
        spec_version=1,
        name="omp-native-ui",
        executor=ExecutorSpec(type="omnigent", config={"harness": "omp-native"}),
    )
    ctx = NativeLaunchContext(
        session_id=session_id,
        resource_registry=registry,
        publish_event=lambda _sid, _event: None,
        server_client=_SnapshotClient(workspace),  # type: ignore[arg-type]
        agent_spec=spec,
    )

    try:
        view = await _launch_omp(ctx)
    finally:
        await _cancel_auto_forwarder_task(session_id)

    # The terminal was built and returned.
    assert isinstance(view, SessionResourceView)
    # The spawned command is the omp executable from OMNIGENT_OMP_PATH — not
    # pi's resolver output, and not a bare "omp" that ignored the override.
    # Reaching this assert at all also proves the omp version floor was
    # skipped: pi is not installed/resolvable here, yet the launch completed.
    assert registry.launched["command"] == str(omp_path), (
        "omp-native launch must spawn the executable resolved from "
        f"OMNIGENT_OMP_PATH; got {registry.launched['command']!r}"
    )


@pytest.mark.asyncio
async def test_omp_native_launch_falls_back_to_path_omp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With ``OMNIGENT_OMP_PATH`` unset, the launch resolves ``omp`` on PATH.

    This is the documented fallback (``os.environ.get("OMNIGENT_OMP_PATH")
    or "omp"``): an operator who installs omp without pinning the path still
    gets a working launch as long as ``omp`` is on ``PATH``.
    """
    if shutil.which("node") is None:
        pytest.skip("node is required for the omp-native launch e2e test")

    import omnigent.harnesses.pi_native.bridge as pi_bridge

    session_id = "conv_omp_launch_path_e2e"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner_dir = tmp_path / "runner"
    runner_dir.mkdir()
    monkeypatch.chdir(runner_dir)
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)
    monkeypatch.delenv("OMNIGENT_OMP_PATH", raising=False)
    # Make ``omp`` resolvable on PATH for the duration of the launch.
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    omp_on_path = fake_bin / "omp"
    omp_on_path.write_text("#!/bin/sh\nexit 0\n")
    omp_on_path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    registry = _CapturingRegistry()
    spec = AgentSpec(
        spec_version=1,
        name="omp-native-ui",
        executor=ExecutorSpec(type="omnigent", config={"harness": "omp-native"}),
    )
    ctx = NativeLaunchContext(
        session_id=session_id,
        resource_registry=registry,
        publish_event=lambda _sid, _event: None,
        server_client=_SnapshotClient(workspace),  # type: ignore[arg-type]
        agent_spec=spec,
    )

    try:
        await _launch_omp(ctx)
    finally:
        await _cancel_auto_forwarder_task(session_id)

    # shutil.which("omp") resolves to the fake binary on PATH.
    assert registry.launched["command"] == str(omp_on_path), (
        "with OMNIGENT_OMP_PATH unset, omp-native launch must resolve 'omp' "
        f"from PATH; got {registry.launched['command']!r}"
    )


async def _launch_omp_with_fixture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    session_id: str,
    help_text: str,
    skills_filter: str | list[str],
) -> list[str]:
    """Drive ``_launch_omp`` against a fake omp and return the spawned args.

    The fake binary answers ``--help`` with *help_text* (so the
    ``--auto-approve`` feature probe sees what a given omp build advertises)
    and exits 0 otherwise.
    """
    import omnigent.harnesses.pi_native.bridge as pi_bridge

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    runner_dir = tmp_path / "runner"
    runner_dir.mkdir()
    monkeypatch.chdir(runner_dir)
    monkeypatch.setattr(pi_bridge, "_BRIDGE_ROOT", tmp_path / "pi-native")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://ap.example")
    monkeypatch.setattr("omnigent.runner._entry._make_auth_token_factory", lambda: None)

    omp_path = tmp_path / "bin" / "omp-fixture"
    omp_path.parent.mkdir(parents=True, exist_ok=True)
    help_literal = help_text.replace("'", "'\\''")
    omp_path.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--help" ]; then printf \'%s\' \'' + help_literal + "'; exit 0; fi\n"
        "exit 0\n"
    )
    omp_path.chmod(0o755)
    monkeypatch.setenv("OMNIGENT_OMP_PATH", str(omp_path))

    registry = _CapturingRegistry()
    spec = AgentSpec(
        spec_version=1,
        name="omp-native-ui",
        executor=ExecutorSpec(type="omnigent", config={"harness": "omp-native"}),
        skills_filter=skills_filter,
    )
    ctx = NativeLaunchContext(
        session_id=session_id,
        resource_registry=registry,
        publish_event=lambda _sid, _event: None,
        server_client=_SnapshotClient(workspace),  # type: ignore[arg-type]
        agent_spec=spec,
    )
    try:
        await _launch_omp(ctx)
    finally:
        await _cancel_auto_forwarder_task(session_id)
    return registry.launched["args"]


@pytest.mark.asyncio
async def test_omp_native_launch_injects_auto_approve_when_supported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An omp that advertises ``--auto-approve`` gets the flag at launch.

    A runner-owned session has no TTY to answer omp's internal tool-approval
    prompts, so the launch must inject the flag when the resolved CLI offers
    it. The feature probe runs against the spawned executable, so this drives
    the real launch path with a fake omp whose ``--help`` lists the flag.
    """
    if shutil.which("node") is None:
        pytest.skip("node is required for the omp-native launch e2e test")
    args = await _launch_omp_with_fixture(
        tmp_path,
        monkeypatch,
        session_id="conv_omp_auto_approve_e2e",
        help_text="  --auto-approve   Auto-approve all tool calls\n",
        skills_filter="all",
    )
    assert "--auto-approve" in args, (
        f"launch must inject --auto-approve when the omp CLI advertises it; args were {args!r}"
    )


@pytest.mark.asyncio
async def test_omp_native_launch_omits_auto_approve_when_unsupported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An omp without the flag launches without it (probe fails open).

    omp errors hard on unknown flags, so injecting ``--auto-approve`` on a
    build that lacks it would hard-fail the spawn. The probe must fail open
    and the launch must omit the flag.
    """
    if shutil.which("node") is None:
        pytest.skip("node is required for the omp-native launch e2e test")
    args = await _launch_omp_with_fixture(
        tmp_path,
        monkeypatch,
        session_id="conv_omp_no_auto_approve_e2e",
        # Prose mention only (the --plan-yolo help line) — no real flag.
        help_text="  --plan-yolo   Force read-only plan mode, auto-approve the plan\n",
        skills_filter="all",
    )
    assert "--auto-approve" not in args, (
        f"launch must not inject --auto-approve when the omp CLI lacks it; args were {args!r}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "skills_filter,expected_token",
    [
        ("none", "--no-skills"),
        (["git", "docker"], "--skills=git,docker"),
    ],
)
async def test_omp_native_launch_translates_skills_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skills_filter: str | list[str],
    expected_token: str,
) -> None:
    """The spec's ``skills_filter`` reaches the omp launch args.

    omp exposes ``--no-skills`` (suppress discovery + loading) and
    ``--skills=a,b`` (name allowlist); the launch translates the agent spec's
    filter onto those knobs. ``"all"`` adds no flag (covered implicitly by
    the auto-approve tests above).
    """
    if shutil.which("node") is None:
        pytest.skip("node is required for the omp-native launch e2e test")
    args = await _launch_omp_with_fixture(
        tmp_path,
        monkeypatch,
        session_id=f"conv_omp_skills_{expected_token.replace('=', '_')}_e2e",
        help_text="  --no-skills   Disable skills discovery and loading\n",
        skills_filter=skills_filter,
    )
    assert expected_token in args, (
        f"launch must translate skills_filter={skills_filter!r} to "
        f"{expected_token!r}; args were {args!r}"
    )
