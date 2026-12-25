"""A sandboxed agent cannot swap its workspace for a link that a later launch binds.

A workspace is pinned (its resolved path) at its first sandboxed launch, and every launch
path verifies that pin before it binds the workspace. A later session checks the raw path
once, when it starts. The pins live in the runner process, keyed by the workspace path as
written, so a clone or a re-dispatch of a spec cannot drop them. These tests cover both
legs and each launch path that binds a workspace.
"""

from __future__ import annotations

import importlib
import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import omnigent.inner.sandbox as sandbox_module
from omnigent.host.connect import _build_runner_env
from omnigent.inner import claude_sdk_executor
from omnigent.inner.claude_sdk_executor import (
    ClaudeSDKExecutor,
    prepare_claude_cli_path,
)
from omnigent.inner.datamodel import (
    OSEnvSandboxSpec,
    OSEnvSpec,
    TerminalEnvSpec,
    WorkspacePin,
    WritePathSpec,
)
from omnigent.inner.os_env import CallerProcessOSEnvironment, create_os_environment
from omnigent.inner.os_env_serialization import encode_os_env_spec
from omnigent.inner.sandbox import (
    _SPAWN_WRAP_BACKENDS,
    WORKSPACE_LINK_OPT_OUT_ENV,
    HarnessSandboxPreparationError,
    SandboxPolicy,
    WorkspaceLinkRefused,
    _decode_json_arg,
    _encode_json_arg,
    create_exec_launcher,
    find_refused_workspace_link,
    get_backend,
    harness_sandbox_preparation,
    pin_session_workspace,
    verify_sandbox_workspace,
    with_registered_workspace_pin,
)
from omnigent.runner.tool_dispatch import _clone_os_env_spec


@pytest.fixture(autouse=True)
def _fresh_runner_pins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_module, "_WORKSPACE_PINS", {})


def _restart_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new runner process holds no pins; only the raw-path check guards its sessions."""
    monkeypatch.setattr(sandbox_module, "_WORKSPACE_PINS", {})


def _policy(write_roots: list[Path], backend: str = "linux_bwrap") -> SandboxPolicy:
    return SandboxPolicy(
        backend_type=backend,
        active=True,
        read_roots=None,
        write_roots=write_roots,
        write_files=[],
        allow_network=False,
    )


def _spec(cwd: Path, write_paths: list[str] | None = None) -> OSEnvSpec:
    grants: list[str | WritePathSpec] = (
        [*write_paths] if write_paths is not None else [str(cwd.parent)]
    )
    return OSEnvSpec(
        type="caller_process",
        cwd=str(cwd),
        sandbox=OSEnvSandboxSpec(type="linux_bwrap", write_paths=grants, allow_network=True),
    )


def _environment(spec: OSEnvSpec, sandbox_policy: SandboxPolicy) -> CallerProcessOSEnvironment:
    environment = create_os_environment(spec, sandbox_policy=sandbox_policy)
    assert isinstance(environment, CallerProcessOSEnvironment)
    return environment


def _home(tmp_path: Path) -> tuple[Path, Path]:
    """A home with a private key directory and a work directory holding a workspace."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_ed25519").write_text("private key")
    work = home / "work"
    (work / "api").mkdir(parents=True)
    return home, work


def _swap_workspace_for_ssh_link(home: Path, work: Path) -> None:
    """Replace the workspace with a link to the private key directory."""
    (work / "api").rename(work / "api.swapped")
    (work / "api").symlink_to(Path("..") / ".ssh")


def test_swapped_workspace_under_an_ancestor_grant_is_refused_at_session_start(
    tmp_path: Path,
) -> None:
    home, work = _home(tmp_path)
    _swap_workspace_for_ssh_link(home, work)
    spec = _spec(work / "api", write_paths=[str(work)])
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus") as excinfo:
        _environment(spec, sandbox_policy=_policy([work]))
    message = str(excinfo.value)
    assert str(work / "api") in message
    assert str(work) in message
    assert WORKSPACE_LINK_OPT_OUT_ENV in message


def test_operator_opt_out_allows_a_link_that_predates_the_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, work = _home(tmp_path)
    _swap_workspace_for_ssh_link(home, work)
    monkeypatch.setenv(WORKSPACE_LINK_OPT_OUT_ENV, "1")
    spec = _spec(work / "api", write_paths=[str(work)])
    environment = _environment(spec, sandbox_policy=_policy([work]))
    # The opt-out lets the session start, and it still pins the workspace it found.
    assert environment.sandbox.workspace_pin is not None
    assert Path(environment.cwd) == (home / ".ssh").resolve()


def test_later_session_refuses_a_link_reached_through_a_target_above_the_grant(
    tmp_path: Path,
) -> None:
    # ``~/work -> /data/work`` with a grant on ``/data``; the agent re-pointed ``/data/work``.
    data = tmp_path / "data"
    (data / "work").mkdir(parents=True)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / "work").symlink_to(data / "work")
    (data / "work").rename(data / "work.old")
    (data / "work").symlink_to(home / ".ssh")
    link = find_refused_workspace_link(home / "work", [data])
    assert link is not None
    assert link.link == data / "work"
    assert link.grant == data
    assert "leaves the write grant" in link.reason


def test_later_session_refuses_the_user_link_swap_through_pin_session_workspace(
    tmp_path: Path,
) -> None:
    data = tmp_path / "data"
    (data / "work").mkdir(parents=True)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / "work").symlink_to(data / "work")
    (data / "work").rename(data / "work.old")
    (data / "work").symlink_to(home / ".ssh")
    spec = _spec(home / "work", write_paths=[str(data)])
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(spec, home / "work", policy=_policy([data]))
    assert sandbox_module._WORKSPACE_PINS == {}


def test_in_session_swap_is_refused_by_every_launch_choke_point(tmp_path: Path) -> None:
    home, work = _home(tmp_path)
    spec = _spec(work / "api")
    environment = _environment(spec, sandbox_policy=_policy([work]))
    sandbox = environment.sandbox
    assert sandbox.workspace_pin is not None
    pinned = Path(environment.cwd)

    _swap_workspace_for_ssh_link(home, work)

    # Harness and terminal launches: each resolves its cwd through the pin before it binds.
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(spec, work / "api")
    # Exec launchers: ACP, Claude, Codex, Kimi, Qwen, Goose, Pi and terminal launches all
    # write their launcher through create_exec_launcher.
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        create_exec_launcher("/bin/true", sandbox, cwd=str(pinned))
    # Direct wraps: the Codex and Claude probes and the OS helper wrap the policy directly.
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        get_backend("linux_bwrap").wrap_launcher_argv(
            ["/bin/true"], sandbox, pinned, target="/bin/true"
        )
    # The policy that the in-launcher pass decodes also carries the pin.
    decoded = SandboxPolicy.from_jsonable(json.loads(json.dumps(sandbox.to_jsonable())))
    assert decoded.workspace_pin == sandbox.workspace_pin
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        verify_sandbox_workspace(decoded, pinned)


@pytest.mark.parametrize(
    "replace_workspace",
    [
        pytest.param(
            lambda work: (shutil.rmtree(work / "api"), (work / "api").mkdir()),
            id="re-created",
        ),
        pytest.param(
            lambda work: (
                (work / "api").rename(work / "api.before"),
                (work / "api.new").mkdir(),
                (work / "api.new").rename(work / "api"),
            ),
            id="renamed-into-place",
        ),
    ],
)
def test_a_replaced_workspace_keeps_launching_and_a_later_swap_is_refused(
    tmp_path: Path, replace_workspace
) -> None:
    home, work = _home(tmp_path)
    spec = _spec(work / "api")
    environment = _environment(spec, sandbox_policy=_policy([work]))
    sandbox = environment.sandbox
    replace_workspace(work)
    # A replaced directory keeps its resolved path, so every later call still launches.
    for _ in range(2):
        assert pin_session_workspace(spec, work / "api") == (work / "api").resolve()
        verify_sandbox_workspace(sandbox, work / "api")
    _swap_workspace_for_ssh_link(home, work)
    for _ in range(2):
        with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
            verify_sandbox_workspace(sandbox, work / "api")
        with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
            pin_session_workspace(spec, work / "api")


def test_a_pinned_workspace_that_is_removed_is_refused_until_it_returns(tmp_path: Path) -> None:
    _, work = _home(tmp_path)
    spec = _spec(work / "api")
    sandbox = _environment(spec, sandbox_policy=_policy([work])).sandbox
    shutil.rmtree(work / "api")
    with pytest.raises(WorkspaceLinkRefused, match="can no longer be read"):
        verify_sandbox_workspace(sandbox, work / "api")
    (work / "api").mkdir()
    verify_sandbox_workspace(sandbox, work / "api")


def test_a_link_above_the_grant_swapped_in_session_is_refused(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "work").mkdir(parents=True)
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / "work").symlink_to(data / "work")
    spec = _spec(home / "work", write_paths=[str(data)])
    environment = _environment(spec, sandbox_policy=_policy([data]))
    assert Path(environment.cwd) == data / "work"
    (data / "work").rename(data / "work.old")
    (data / "work").symlink_to(home / ".ssh")
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        create_exec_launcher("/bin/true", environment.sandbox, cwd=str(environment.cwd))


@pytest.mark.parametrize(
    "grants",
    [
        pytest.param([".", ".."], id="dot-and-parent"),
        pytest.param([".", "WORK"], id="dot-and-absolute-work"),
        pytest.param([".", ".", ".."], id="duplicate-dot"),
        pytest.param([".", "./", ".."], id="dot-slash"),
        pytest.param([".", "WORKSPACE", ".."], id="absolute-workspace-name"),
        pytest.param([".", "ALIAS", ".."], id="workspace-through-an-alias"),
    ],
)
def test_a_dot_grant_cannot_vouch_for_a_swap_inside_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, grants: list[str]
) -> None:
    home, work = _home(tmp_path)
    (home / "alias").symlink_to("work")
    spellings = {
        "WORK": str(work),
        "WORKSPACE": str(work / "api"),
        "ALIAS": str(home / "alias" / "api"),
    }
    write_paths = [spellings.get(grant, grant) for grant in grants]
    spec = _spec(work / "api", write_paths=write_paths)
    policy = _policy([work / "api", work])
    # Benign first session: the grants judge each other and the workspace launches.
    environment = _environment(spec, sandbox_policy=policy)
    assert Path(environment.cwd) == (work / "api").resolve()

    _swap_workspace_for_ssh_link(home, work)

    # A later session in the same runner is refused by the pin...
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        _environment(spec, sandbox_policy=policy)
    # ...and a later session in a new runner is refused by the raw-path check, which the
    # swapped "." grant can no longer vouch for.
    _restart_runner(monkeypatch)
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(spec, work / "api", policy=policy)
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        _environment(spec, sandbox_policy=policy)


def test_an_established_pin_is_judged_by_each_later_specs_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, work = _home(tmp_path)
    _swap_workspace_for_ssh_link(home, work)
    policy = _policy([work])
    # A spec that grants only the workspace has no grant the link sits under, so it launches
    # and pins the workspace.
    permissive = _spec(work / "api", write_paths=["."])
    assert Path(_environment(permissive, sandbox_policy=policy).cwd) == (home / ".ssh").resolve()
    # A spec that grants work refuses the same link, with or without the pin.
    strict = _spec(work / "api", write_paths=[str(work)])
    with pytest.raises(WorkspaceLinkRefused, match="leaves the write grant"):
        _environment(strict, sandbox_policy=policy)
    _restart_runner(monkeypatch)
    with pytest.raises(WorkspaceLinkRefused, match="leaves the write grant"):
        _environment(strict, sandbox_policy=policy)


def test_an_empty_hidden_allowlist_also_applies_to_the_grants_that_vouch(
    tmp_path: Path,
) -> None:
    _, work = _home(tmp_path)
    shutil.rmtree(work / "api")
    (work / ".venv" / "project").mkdir(parents=True)
    (work / "api").symlink_to(Path(".venv") / "project")
    spec = _spec(work / "api", write_paths=[".", ".."])
    hidden = replace(spec, sandbox=replace(spec.sandbox, cwd_allow_hidden=[]))
    with pytest.raises(WorkspaceLinkRefused, match="dot-named"):
        _environment(hidden, sandbox_policy=_policy([work]))
    # The default allowlist leaves .venv visible, so the same layout launches.
    assert (
        Path(_environment(spec, sandbox_policy=_policy([work])).cwd)
        == (work / ".venv" / "project").resolve()
    )


def test_benign_dot_grant_layouts_launch_in_a_later_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = _home(tmp_path)
    spec = _spec(work / "api", write_paths=[".", ".."])
    _environment(spec, sandbox_policy=_policy([work / "api", work]))
    _restart_runner(monkeypatch)
    assert (
        pin_session_workspace(spec, work / "api", policy=_policy([work]))
        == (work / "api").resolve()
    )


def test_a_clone_of_the_spec_keeps_the_workspace_protected(tmp_path: Path) -> None:
    # The runner's dispatch copies the spec with dataclasses.replace; the pin lives beside it.
    home, work = _home(tmp_path)
    spec = _spec(work / "api")
    _environment(spec, sandbox_policy=_policy([work]))
    clone = _clone_os_env_spec(spec)
    _swap_workspace_for_ssh_link(home, work)
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(clone, work / "api")
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        _environment(clone, sandbox_policy=_policy([work]))


def test_attaching_the_pin_does_not_change_the_lease_policy(tmp_path: Path) -> None:
    # A lease compares its policy; a pin attached after the lease was made must not relaunch it.
    _, work = _home(tmp_path)
    before = _policy([work])
    spec = _spec(work / "api")
    _environment(spec, sandbox_policy=before)
    after = with_registered_workspace_pin(before, (work / "api").resolve())
    assert after.workspace_pin is not None
    assert before.workspace_pin is None
    assert after == before


def test_the_pin_is_absent_from_the_harness_os_env_encoding(tmp_path: Path) -> None:
    _, work = _home(tmp_path)
    spec = _spec(work / "api")
    before = json.dumps(encode_os_env_spec(spec), sort_keys=True)
    _environment(spec, sandbox_policy=_policy([work]))
    after = json.dumps(encode_os_env_spec(spec), sort_keys=True)
    assert before == after
    assert "workspace_pin" not in after


def test_an_absolute_os_env_cwd_above_the_workspace_is_served(tmp_path: Path) -> None:
    # ACP, Goose and Qwen delegate file ops with an os_env cwd above the session workspace.
    _, work = _home(tmp_path)
    (work / "sibling").mkdir()
    spec = _spec(work, write_paths=[str(work)])
    policy = _policy([work])
    assert pin_session_workspace(spec, work / "api", policy=policy) == (work / "api").resolve()
    environment = _environment(spec, sandbox_policy=policy)
    assert Path(environment.cwd) == work.resolve()
    assert pin_session_workspace(spec, work / "api", policy=policy) == (work / "api").resolve()
    # A sibling checkout is pinned on its own and is not refused by the session's workspace.
    assert (
        pin_session_workspace(spec, work / "sibling", policy=policy)
        == (work / "sibling").resolve()
    )


def test_dotdot_collapses_while_the_sandbox_is_active_when_no_link_precedes_it(
    tmp_path: Path,
) -> None:
    (tmp_path / "shared").mkdir()
    (tmp_path / "repo").mkdir()
    raw = tmp_path / "shared" / ".." / "repo"
    spec = OSEnvSpec(type="caller_process", cwd=str(raw), sandbox=OSEnvSandboxSpec(type="none"))
    inactive = SandboxPolicy(
        backend_type="none",
        active=False,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )
    assert pin_session_workspace(spec, raw, policy=inactive) == (tmp_path / "repo").resolve()
    # No link precedes the ``..``, so it collapses as the pre-change physical resolution does.
    assert (
        pin_session_workspace(spec, raw, policy=_policy([tmp_path]))
        == (tmp_path / "repo").resolve()
    )


def test_inactive_sandbox_resolves_a_link_before_dotdot(tmp_path: Path) -> None:
    # As before this change: the link is followed physically, so ``ln/../repo`` is not lexical.
    real = tmp_path / "x" / "y"
    real.mkdir(parents=True)
    (tmp_path / "x" / "repo").mkdir()
    link = tmp_path / "ln"
    link.symlink_to(real)
    raw = link / ".." / "repo"
    spec = OSEnvSpec(type="caller_process", cwd=str(raw), sandbox=OSEnvSandboxSpec(type="none"))
    inactive = SandboxPolicy(
        backend_type="none",
        active=False,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )
    assert pin_session_workspace(spec, raw, policy=inactive) == (tmp_path / "x" / "repo").resolve()


def test_windows_job_object_is_not_pinned(tmp_path: Path) -> None:
    home, work = _home(tmp_path)
    _swap_workspace_for_ssh_link(home, work)
    policy = _policy([work], backend="windows_jobobject")
    spec = _spec(work / "api")
    assert "windows_jobobject" not in _SPAWN_WRAP_BACKENDS
    resolved = pin_session_workspace(spec, work / "api", policy=policy)
    assert sandbox_module._WORKSPACE_PINS == {}
    assert resolved == (home / ".ssh").resolve()


def test_harness_users_see_the_refusal_not_the_generic_preparation_message() -> None:
    with pytest.raises(HarnessSandboxPreparationError) as excinfo:
        with harness_sandbox_preparation():
            raise WorkspaceLinkRefused(
                "os_env workspace path crosses /data/work under the write grant /data: the "
                "link's target leaves the write grant (/home/u/.ssh). Refusing to launch."
            )
    assert "crosses /data/work" in excinfo.value.client_message
    assert "could not be prepared" not in excinfo.value.client_message


def test_the_operator_opt_out_reaches_a_host_spawned_runner() -> None:
    env = _build_runner_env(
        {WORKSPACE_LINK_OPT_OUT_ENV: "1", "PATH": "/usr/bin"},
        server_url="https://example.invalid",
        runner_id="runner",
        binding_token="token",
        workspace="/tmp",
        parent_pid=1,
    )
    assert env[WORKSPACE_LINK_OPT_OUT_ENV] == "1"


def test_directory_targets_inside_the_grant_and_masked_names_are_judged_separately(
    tmp_path: Path,
) -> None:
    grant = tmp_path / "grant"
    (grant / "repo" / "packages" / "web").mkdir(parents=True)
    (grant / "repo" / ".pnpm-store").mkdir(parents=True)
    # Nested dot-named entries are not hidden by the masker; top-level ones are.
    (grant / "repo" / "pnpm").symlink_to(".pnpm-store")
    assert find_refused_workspace_link(grant / "repo" / "pnpm", [grant]) is None
    (grant / "dot").symlink_to(".cache")
    refused = find_refused_workspace_link(grant / "dot", [grant])
    assert refused is not None and "dot-named" in refused.reason
    # Names the masker leaves visible: .venv by default, or the spec's cwd_allow_hidden.
    (grant / "env").symlink_to(".venv/project")
    assert find_refused_workspace_link(grant / "env", [grant]) is None
    assert find_refused_workspace_link(grant / "dot", [grant], allow_hidden=[".cache"]) is None
    assert find_refused_workspace_link(grant / "dot", [grant], allow_hidden=["*"]) is None
    refused = find_refused_workspace_link(grant / "env", [grant], allow_hidden=[])
    assert refused is not None and "dot-named" in refused.reason


def test_benign_layouts_are_allowed(tmp_path: Path) -> None:
    data = tmp_path / "data"
    (data / "work").mkdir(parents=True)
    (data / "releases" / "r5").mkdir(parents=True)
    (data / "ssd1").mkdir()
    (data / "ssd1" / "work").mkdir()
    home = tmp_path / "home"
    home.mkdir()
    (data / "current").symlink_to("releases/r5")
    (data / "pkg").mkdir()
    (data / "pkg" / "web").mkdir()
    (data / "node_modules").mkdir()
    (data / "node_modules" / "web").symlink_to("../pkg/web")
    (home / "work").symlink_to(data / "work")
    (home / "descend").symlink_to(data / "ssd1" / "work")
    (data / "alias").symlink_to(data / "ssd1" / "work")
    grants = [data]
    for raw in [
        home / "work",
        home / "descend",
        data / "current",
        data / "node_modules" / "web",
        data / "alias",
    ]:
        assert find_refused_workspace_link(raw, grants) is None, raw


def test_absolute_target_through_an_alias_of_the_grant_is_allowed(tmp_path: Path) -> None:
    grant = tmp_path / "grant"
    real = grant / "real"
    (real / "releases" / "r5").mkdir(parents=True)
    alias = grant / "alias"
    alias.symlink_to(real)
    (real / "current").symlink_to(alias / "releases" / "r5")
    assert find_refused_workspace_link(real / "current", [grant]) is None


def test_a_link_under_a_grant_written_through_a_link_is_judged_by_its_real_grant(
    tmp_path: Path,
) -> None:
    real = tmp_path / "real"
    (real / "work").mkdir(parents=True)
    (real / "work" / "link").symlink_to(Path("..") / ".." / "etc")
    via = tmp_path / "via"
    via.symlink_to(real)
    # The grant is written through a link, so the link is judged against the grant's real path.
    assert find_refused_workspace_link(via / "work" / "link", [via]) is not None


def test_pinned_workspace_round_trips_through_the_launcher_payload(tmp_path: Path) -> None:
    pin = WorkspacePin(path=str(tmp_path), device=1, inode=2)
    policy = replace(_policy([tmp_path]), workspace_pin=pin)
    decoded = _decode_json_arg(_encode_json_arg(policy.to_jsonable()))
    assert isinstance(decoded, dict)
    assert SandboxPolicy.from_jsonable(decoded).workspace_pin == pin


_PINNED_LAUNCH_MODULES = (
    "acp_executor",
    "claude_sdk_executor",
    "codex_executor",
    "codex_worker",
    "goose_executor",
    "kimi_acp_executor",
    "kimi_executor",
    "pi_executor",
    "qwen_executor",
    "terminal",
)


def test_every_harness_and_terminal_launch_module_resolves_its_cwd_through_the_pin() -> None:
    # A launch that resolves its workspace on its own skips the pin, so each module that
    # builds a sandbox for a launch must take its cwd from pin_session_workspace.
    for module in _PINNED_LAUNCH_MODULES:
        loaded = importlib.import_module(f"omnigent.inner.{module}")
        source = Path(str(loaded.__file__)).read_text(encoding="utf-8")
        assert "pin_session_workspace(" in source, module


def test_a_new_claude_sdk_session_is_refused_after_a_link_swap_in_a_write_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An earlier session pinned the workspace, then the sandbox swapped
    # its name to a link to ~/.ssh. A new Claude session must not pin the resolved target.
    home, work = _home(tmp_path)
    spec = _spec(work / "api", write_paths=[str(work)])
    pin_session_workspace(spec, work / "api", policy=_policy([work]))
    _swap_workspace_for_ssh_link(home, work)
    fake_cli = tmp_path / "claude"
    fake_cli.write_text("#!/bin/sh\n")
    monkeypatch.setattr(claude_sdk_executor, "_find_system_claude", lambda: str(fake_cli))
    # The harness reports the refusal as a preparation error that keeps the message.
    with pytest.raises(HarnessSandboxPreparationError, match=r"(?i)refus"):
        ClaudeSDKExecutor(cwd=str(work / "api"), os_env=spec)


def test_a_claude_sdk_rebuild_keeps_a_link_in_the_runner_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The runner workspace is named through a link the sandbox could re-point, and the
    # session's relative cwd is under it. Claude must pin it by that name, so a swap is seen.
    home = tmp_path / "home"
    (home / "ws" / "api").mkdir(parents=True)
    (home / ".hidden" / "api").mkdir(parents=True)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(home / "ws"))
    spec = _spec(Path("api"), write_paths=[str(home)])
    named = claude_sdk_executor._sandbox_cwd_path("api")
    assert named == home / "ws" / "api"
    pin_session_workspace(spec, named, policy=_policy([home]))
    (home / "ws").rename(home / "ws.old")
    (home / "ws").symlink_to(home / ".hidden")

    assert claude_sdk_executor._sandbox_cwd_path("api") == home / "ws" / "api"
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(
            spec, claude_sdk_executor._sandbox_cwd_path("api"), policy=_policy([home])
        )


class _PinReached(BaseException):
    """Stops a launch path at its pin call once the argument it pinned has been recorded."""


def _stub_executor(**attributes: object) -> SimpleNamespace:
    return SimpleNamespace(**attributes)


# Each entry drives one launch path that pins a workspace, with ``named`` as its os_env cwd.
_PIN_LAUNCH_PATHS = {
    "acp": lambda named, spec, tmp: importlib.import_module(
        "omnigent.inner.acp_executor"
    ).AcpExecutor._sandbox_launch(
        _stub_executor(_argv=["agent"], _os_env=spec, _cwd=str(named)), ()
    ),
    "kimi_acp": lambda named, spec, tmp: importlib.import_module(
        "omnigent.inner.kimi_acp_executor"
    ).KimiAcpExecutor._sandbox_launch(_stub_executor(_os_env=spec, _cwd=str(named)), ()),
    "kimi": lambda named, spec, tmp: importlib.import_module(
        "omnigent.inner.kimi_executor"
    ).KimiExecutor._sandbox_launch_path(_stub_executor(_os_env=spec, _cwd=str(named)), ()),
    "goose": lambda named, spec, tmp: importlib.import_module(
        "omnigent.inner.goose_executor"
    ).GooseExecutor._sandbox_launch_path(_stub_executor(_os_env=spec, _cwd=str(named)), ()),
    "qwen": lambda named, spec, tmp: importlib.import_module(
        "omnigent.inner.qwen_executor"
    ).QwenExecutor._sandbox_launch_path(_stub_executor(_os_env=spec, _cwd=str(named)), ()),
    "pi": lambda named, spec, tmp: importlib.import_module(
        "omnigent.inner.pi_executor"
    )._try_sandbox_pi("/bin/true", spec, str(named)),
    "codex_worker_catalog_probe": lambda named, spec, tmp: importlib.import_module(
        "omnigent.inner.codex_worker"
    ).prepare_codex_catalog_probe(
        codex_path="/bin/true",
        cwd=named,
        codex_home=tmp,
        os_env=spec,
        spawn_env_names=(),
    ),
    "codex_worker": lambda named, spec, tmp: importlib.import_module(
        "omnigent.inner.codex_worker"
    ).prepare_codex_worker(
        codex_path="/bin/true",
        cwd=named,
        codex_home=tmp,
        os_env=spec,
        spawn_env_names=(),
    ),
    "claude_sdk_cli": lambda named, spec, tmp: prepare_claude_cli_path(
        "/bin/true", spec, cwd=str(named)
    ),
    "os_env": lambda named, spec, tmp: create_os_environment(
        spec, sandbox_policy=_policy([named.parent])
    ),
}

_PIN_MODULES = {
    "acp": "acp_executor",
    "kimi_acp": "kimi_acp_executor",
    "kimi": "kimi_executor",
    "goose": "goose_executor",
    "qwen": "qwen_executor",
    "pi": "pi_executor",
    "codex_worker_catalog_probe": "codex_worker",
    "codex_worker": "codex_worker",
    "claude_sdk_cli": "claude_sdk_executor",
    "os_env": "os_env",
}


@pytest.mark.parametrize("launch_path", sorted(_PIN_LAUNCH_PATHS))
def test_each_launch_path_pins_the_unresolved_workspace_name(
    launch_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``alias`` is a link to the real workspace, so the name and its resolved path differ.
    work = tmp_path / "work"
    (work / "api").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(work)
    named = alias / "api"
    spec = _spec(named, write_paths=[str(alias)])
    pinned: list[Path] = []

    def record(_spec: OSEnvSpec, raw_cwd: Path, **_kwargs: object) -> Path:
        pinned.append(Path(raw_cwd))
        raise _PinReached

    monkeypatch.setattr(
        importlib.import_module(f"omnigent.inner.{_PIN_MODULES[launch_path]}"),
        "pin_session_workspace",
        record,
    )
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/usr/bin/bwrap")
    with pytest.raises(_PinReached):
        _PIN_LAUNCH_PATHS[launch_path](named, spec, tmp_path / "codex-home")
    assert pinned == [named]


def test_terminal_cwd_override_pins_the_unresolved_name(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "api").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(work)
    parent = _spec(alias, write_paths=[str(alias)])
    build_terminal_os_env_spec = importlib.import_module(
        "omnigent.inner.terminal"
    ).build_terminal_os_env_spec
    terminal_spec = TerminalEnvSpec(command="bash", allow_cwd_override=True, os_env="inherit")
    built = build_terminal_os_env_spec(
        terminal_spec, parent_os_env_spec=parent, cwd_override="api"
    )
    assert built.cwd == str(alias / "api")


def test_codex_executor_pins_the_unresolved_cwd_for_its_session_and_brokered_probe() -> None:
    # Too heavy to drive ``_start_unchecked``; its pin call and probe handoff are read by source.
    source = Path(
        str(importlib.import_module("omnigent.inner.codex_executor").__file__)
    ).read_text(encoding="utf-8")
    assert "pin_session_workspace(self._os_env_spec, raw_process_cwd)" in source
    assert (
        "\n                    raw_process_cwd,\n                    self._os_env_spec," in source
    )
    assert (
        "\n                    process_cwd,\n                    self._os_env_spec," not in source
    )


def _bwrap_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "/usr/bin/bwrap")


def _repoint(link: Path, target: Path) -> None:
    link.unlink()
    link.symlink_to(target)


def _record_launch_pin(
    monkeypatch: pytest.MonkeyPatch, launch_path: str, pinned: list[Path]
) -> None:
    """Let a launch path run the real pin, record what it binds, then stop it at the pin."""
    real_pin = sandbox_module.pin_session_workspace

    def pin_and_stop(
        spec: OSEnvSpec, raw_cwd: Path, *, policy: SandboxPolicy | None = None
    ) -> Path:
        pinned.append(real_pin(spec, raw_cwd, policy=policy))
        raise _PinReached

    monkeypatch.setattr(
        importlib.import_module(f"omnigent.inner.{_PIN_MODULES[launch_path]}"),
        "pin_session_workspace",
        pin_and_stop,
    )


@pytest.mark.parametrize("launch_path", sorted(_PIN_LAUNCH_PATHS))
def test_each_launch_path_follows_a_repoint_that_no_grant_covers(
    launch_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A link outside every grant moves between worktrees. Every later launch on the path,
    # the next executor build, after a turn error included, binds the new target, as before.
    home = tmp_path / "home"
    (home / "src" / "wt-a").mkdir(parents=True)
    (home / "src" / "wt-b").mkdir(parents=True)
    (home / "work").mkdir()
    active = home / "src" / "active"
    active.symlink_to(home / "src" / "wt-a")
    spec = _spec(active, write_paths=[str(home / "work")])
    pinned: list[Path] = []
    _record_launch_pin(monkeypatch, launch_path, pinned)
    _bwrap_present(monkeypatch)
    with pytest.raises(_PinReached):
        _PIN_LAUNCH_PATHS[launch_path](active, spec, tmp_path / "codex-home")
    assert pinned == [(home / "src" / "wt-a").resolve()]
    _repoint(active, home / "src" / "wt-b")
    for _ in range(2):
        with pytest.raises(_PinReached):
            _PIN_LAUNCH_PATHS[launch_path](active, spec, tmp_path / "codex-home")
    assert pinned[1:] == [(home / "src" / "wt-b").resolve()] * 2


def test_a_terminal_cwd_override_follows_a_repoint_across_sessions(tmp_path: Path) -> None:
    # Terminal ``current`` moves from wt/a to wt/b between two sessions of the same runner.
    home = tmp_path / "home"
    (home / "wt" / "a").mkdir(parents=True)
    (home / "wt" / "b").mkdir(parents=True)
    (home / "work").mkdir()
    current = home / "wt" / "current"
    current.symlink_to(home / "wt" / "a")
    spec = _spec(current, write_paths=[str(home / "work")])
    policy = _policy([home / "work"])
    assert pin_session_workspace(spec, current, policy=policy) == (home / "wt" / "a").resolve()
    _repoint(current, home / "wt" / "b")
    _environment(spec, sandbox_policy=policy)
    assert pin_session_workspace(spec, current, policy=policy) == (home / "wt" / "b").resolve()


@pytest.mark.parametrize("launch_path", sorted(_PIN_LAUNCH_PATHS))
def test_each_launch_path_collapses_a_dotdot_after_a_real_directory(
    launch_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``api/../web`` resolves as before: api is a real directory, so the ``..`` is lexical.
    _, work = _home(tmp_path)
    (work / "web").mkdir()
    named = work / "api" / ".." / "web"
    spec = _spec(named, write_paths=[str(work)])
    pinned: list[Path] = []
    _record_launch_pin(monkeypatch, launch_path, pinned)
    _bwrap_present(monkeypatch)
    with pytest.raises(_PinReached):
        _PIN_LAUNCH_PATHS[launch_path](named, spec, tmp_path / "codex-home")
    assert pinned == [(work / "web").resolve()]


def test_a_runner_root_relative_cwd_with_dotdot_pins_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # ``os_env.cwd: ../shared`` at the runner root: the sibling directory is what launches bind.
    runner = tmp_path / "runner"
    runner.mkdir()
    (tmp_path / "shared").mkdir()
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(runner))
    named = claude_sdk_executor._sandbox_cwd_path("../shared")
    spec = _spec(named, write_paths=[str(runner)])
    policy = _policy([runner])
    assert pin_session_workspace(spec, named, policy=policy) == (tmp_path / "shared").resolve()
    _environment(spec, sandbox_policy=policy)


def test_a_dotdot_after_a_link_is_refused_while_the_sandbox_is_active(tmp_path: Path) -> None:
    # ``current/..`` climbs out of the link's target, which the name does not show.
    data = tmp_path / "data"
    (data / "releases" / "r5").mkdir(parents=True)
    (data / "x").mkdir()
    (data / "current").symlink_to("releases/r5")
    raw = data / "current" / ".." / "x"
    spec = _spec(raw, write_paths=[str(data)])
    with pytest.raises(WorkspaceLinkRefused, match=r"must not contain '\.\.'"):
        pin_session_workspace(spec, raw, policy=_policy([data]))


def test_a_link_flipped_inside_a_write_grant_is_refused_on_a_rebuild_even_with_the_opt_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The target stays inside the grant, so only the pin's re-pin rule can refuse it.
    _, work = _home(tmp_path)
    (work / "other").mkdir()
    spec = _spec(work / "api", write_paths=[str(work)])
    policy = _policy([work])
    assert pin_session_workspace(spec, work / "api", policy=policy) == (work / "api").resolve()
    (work / "api").rename(work / "api.old")
    (work / "api").symlink_to(work / "other")
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(spec, work / "api", policy=policy)
    # The opt-out covers only the session-start check; the established pin still holds.
    monkeypatch.setenv(WORKSPACE_LINK_OPT_OUT_ENV, "1")
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(spec, work / "api", policy=policy)


@pytest.mark.parametrize("launch_path", sorted(_PIN_LAUNCH_PATHS))
def test_each_launch_path_refuses_the_ssh_swap_on_a_rebuild_and_at_session_start(
    launch_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # mv api api.old && ln -s ../.ssh api, after a benign pin: refused by the pin on a rebuild
    # in the same runner, and by the raw-path check at session start in a new runner.
    home, work = _home(tmp_path)
    named = work / "api"
    spec = _spec(named, write_paths=[str(work)])
    pinned: list[Path] = []
    _record_launch_pin(monkeypatch, launch_path, pinned)
    _bwrap_present(monkeypatch)
    with pytest.raises(_PinReached):
        _PIN_LAUNCH_PATHS[launch_path](named, spec, tmp_path / "codex-home")
    benign = named.resolve()
    _swap_workspace_for_ssh_link(home, work)
    refused = (WorkspaceLinkRefused, HarnessSandboxPreparationError)
    with pytest.raises(refused, match=r"(?i)refus"):
        _PIN_LAUNCH_PATHS[launch_path](named, spec, tmp_path / "codex-home")
    _restart_runner(monkeypatch)
    with pytest.raises(refused, match=r"(?i)refus"):
        _PIN_LAUNCH_PATHS[launch_path](named, spec, tmp_path / "codex-home")
    assert pinned == [benign]


def _leave_the_process_in_a_deleted_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runner whose checkout was re-cloned or whose worktree was removed has no cwd."""
    removed = tmp_path / "removed-checkout"
    removed.mkdir()
    monkeypatch.chdir(removed)
    removed.rmdir()


@pytest.mark.parametrize("launch_path", sorted(_PIN_LAUNCH_PATHS))
def test_each_launch_path_pins_an_absolute_name_after_the_process_cwd_is_deleted(
    launch_path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = _home(tmp_path)
    named = work / "api"
    spec = _spec(named, write_paths=[str(work)])
    pinned: list[Path] = []
    _record_launch_pin(monkeypatch, launch_path, pinned)
    _bwrap_present(monkeypatch)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(work))
    _leave_the_process_in_a_deleted_directory(tmp_path, monkeypatch)
    for _ in range(2):
        with pytest.raises(_PinReached):
            _PIN_LAUNCH_PATHS[launch_path](named, spec, tmp_path / "codex-home")
    assert pinned == [named.resolve()] * 2


def _launch_os_helper(named: Path, spec: OSEnvSpec, work: Path, attempt: int) -> Path:
    return Path(_environment(spec, sandbox_policy=_policy([work])).cwd)


def _launch_terminal(named: Path, spec: OSEnvSpec, work: Path, attempt: int) -> Path:
    terminal_module = importlib.import_module("omnigent.inner.terminal")
    terminal_spec = TerminalEnvSpec(command="bash", allow_cwd_override=True, os_env="inherit")
    created = terminal_module.create_terminal_instance(
        f"t{attempt}",
        "session",
        terminal_spec,
        parent_os_env_spec=_spec(work, [str(work)]),
        cwd_override=named.name,
    )
    return Path(created.cwd)


def _launch_claude_executor(named: Path, spec: OSEnvSpec, work: Path, attempt: int) -> Path:
    executor = ClaudeSDKExecutor(cwd=str(named), os_env=spec)
    assert executor._cli_sandbox_cwd is not None
    return Path(executor._cli_sandbox_cwd)


# The launches that a deleted process cwd broke: sys_os_* helpers, terminals and Claude builds.
_ABSOLUTE_NAME_LAUNCHES = {
    "sys_os_helper": _launch_os_helper,
    "terminal": _launch_terminal,
    "claude_executor": _launch_claude_executor,
}


@pytest.mark.parametrize("launch", sorted(_ABSOLUTE_NAME_LAUNCHES))
def test_an_absolute_name_launches_after_the_process_cwd_is_deleted(
    launch: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, work = _home(tmp_path)
    named = work / "api"
    spec = _spec(named, write_paths=[str(work)])
    fake_cli = tmp_path / "claude"
    fake_cli.write_text("#!/bin/sh\n")
    monkeypatch.setattr(claude_sdk_executor, "_find_system_claude", lambda: str(fake_cli))
    real_prepare = claude_sdk_executor.prepare_claude_cli_path

    def prepare_without_brokered_auth(
        cli_path: str, os_env: OSEnvSpec, **kwargs: Any
    ) -> claude_sdk_executor.PreparedClaudeCli:
        # Brokered model access needs real Claude credentials and the host's managed config,
        # neither of which a unit test has; the workspace is pinned before either is read.
        kwargs["worker_env"] = None
        return real_prepare(cli_path, os_env, **kwargs)

    monkeypatch.setattr(
        claude_sdk_executor, "prepare_claude_cli_path", prepare_without_brokered_auth
    )
    # The launcher's runtime check stats every file of the trusted interpreter, which under
    # Bazel runfiles takes minutes; it reads no workspace path.
    monkeypatch.setattr(sandbox_module, "_validate_launcher_runtime", lambda _sandbox: None)
    monkeypatch.setattr(
        importlib.import_module("omnigent.inner.terminal"), "_require_supported_tmux", lambda: None
    )
    _bwrap_present(monkeypatch)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(work))
    _leave_the_process_in_a_deleted_directory(tmp_path, monkeypatch)
    # The first launch pins the workspace and the second verifies the pin.
    for attempt in range(2):
        assert _ABSOLUTE_NAME_LAUNCHES[launch](named, spec, work, attempt) == named.resolve()


def test_a_relative_name_is_still_resolved_against_the_process_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, work = _home(tmp_path)
    other = tmp_path / "other"
    (other / "api").mkdir(parents=True)
    spec = _spec(Path("api"), write_paths=[str(work), str(other)])
    policy = _policy([work, other])
    monkeypatch.chdir(work)
    assert pin_session_workspace(spec, Path("api"), policy=policy) == (work / "api").resolve()
    monkeypatch.chdir(other)
    assert pin_session_workspace(spec, Path("api"), policy=policy) == (other / "api").resolve()
    # The relative name shares the pin of the absolute name it reaches from the cwd.
    monkeypatch.chdir(work)
    _swap_workspace_for_ssh_link(home, work)
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(spec, Path("api"), policy=policy)
    with pytest.raises(WorkspaceLinkRefused, match=r"(?i)refus"):
        pin_session_workspace(spec, work / "api", policy=policy)


def test_the_moved_workspace_refusal_names_what_clears_the_pin(tmp_path: Path) -> None:
    # The pin outlives sessions and the opt-out, so the refusal names what does clear it.
    home, work = _home(tmp_path)
    spec = _spec(work / "api", write_paths=[str(work)])
    policy = _policy([work])
    pin_session_workspace(spec, work / "api", policy=policy)
    _swap_workspace_for_ssh_link(home, work)
    with pytest.raises(WorkspaceLinkRefused) as refused:
        pin_session_workspace(spec, work / "api", policy=policy)
    assert "restarting the runner" in str(refused.value)
    assert WORKSPACE_LINK_OPT_OUT_ENV not in str(refused.value)
