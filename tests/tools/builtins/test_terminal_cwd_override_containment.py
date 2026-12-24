"""A terminal cwd override cannot move a sandbox's root, through a link or a loop."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import omnigent.inner.terminal as terminal_module
from omnigent.inner.claude_model_access import ClaudeModelAccess
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.sandbox import resolve_sandbox
from omnigent.inner.terminal import CwdOverrideRefused, build_terminal_os_env_spec
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals import TerminalRegistry
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.sys_terminal import SysTerminalLaunchTool


def _workspace(tmp_path: Path) -> tuple[Path, Path]:
    """A workspace with an in-root link, an escaping link, and the reported loop."""
    home = tmp_path / "home"
    workspace = home / "project"
    (workspace / "sub" / "deeper").mkdir(parents=True)
    (home / "outside").mkdir()
    (home / "outside" / "secret.txt").write_text("owner data")
    (workspace / "alias").symlink_to("sub")
    (workspace / "escape").symlink_to("../outside")
    (workspace / "loop").symlink_to("loop")
    (workspace / "up").symlink_to("..")
    (workspace / "docs").symlink_to("loop/../up")
    return home, workspace.resolve()


def _terminal_spec(root: str, *, allow: bool = True) -> TerminalEnvSpec:
    return TerminalEnvSpec(
        command="bash",
        allow_cwd_override=allow,
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=root,
            sandbox=OSEnvSandboxSpec(type="none"),
        ),
    )


@pytest.mark.parametrize(
    "override",
    ["sub", "sub/deeper", "./sub/../sub", "alias", "alias/deeper", "new/dir"],
)
def test_in_workspace_override_is_accepted(tmp_path: Path, override: str) -> None:
    _home, workspace = _workspace(tmp_path)
    built = build_terminal_os_env_spec(_terminal_spec(str(workspace)), cwd_override=override)
    # Resolution is non-strict, so a directory that does not exist yet is still admitted.
    assert built.cwd == os.path.realpath(workspace / override)


def test_absolute_in_workspace_override_is_accepted(tmp_path: Path) -> None:
    _home, workspace = _workspace(tmp_path)
    built = build_terminal_os_env_spec(
        _terminal_spec(str(workspace)), cwd_override=str(workspace / "sub")
    )
    assert built.cwd == str(workspace / "sub")


def test_override_is_accepted_under_a_symlinked_root(tmp_path: Path) -> None:
    home, workspace = _workspace(tmp_path)
    alias_root = home / "alias_root"
    alias_root.symlink_to(workspace)
    built = build_terminal_os_env_spec(_terminal_spec(str(alias_root)), cwd_override="sub")
    assert built.cwd == str(workspace / "sub")


@pytest.mark.parametrize("kind", ["parent", "relative_outside", "link_outside", "absolute"])
def test_escaping_override_is_refused(tmp_path: Path, kind: str) -> None:
    home, workspace = _workspace(tmp_path)
    override = {
        "parent": "..",
        "relative_outside": "../outside",
        "link_outside": "escape",
        "absolute": str(home / "outside"),
    }[kind]
    spec = _terminal_spec(str(workspace))
    with pytest.raises(ValueError, match="outside the allowed root"):
        build_terminal_os_env_spec(spec, cwd_override=override)
    assert isinstance(spec.os_env, OSEnvSpec)
    assert spec.os_env.cwd == str(workspace)


@pytest.mark.parametrize("override", ["loop", "loop/nested", "docs", "docs/anything"])
def test_symlink_loop_override_is_refused_without_hanging(tmp_path: Path, override: str) -> None:
    _home, workspace = _workspace(tmp_path)
    with pytest.raises(ValueError, match="symlink loop"):
        build_terminal_os_env_spec(_terminal_spec(str(workspace)), cwd_override=override)


def test_override_is_refused_when_the_terminal_disallows_it(tmp_path: Path) -> None:
    _home, workspace = _workspace(tmp_path)
    with pytest.raises(ValueError, match="does not allow cwd overrides"):
        build_terminal_os_env_spec(_terminal_spec(str(workspace), allow=False), cwd_override="sub")


def test_default_without_override_keeps_the_spec_cwd(tmp_path: Path) -> None:
    _home, workspace = _workspace(tmp_path)
    built = build_terminal_os_env_spec(_terminal_spec(str(workspace)))
    assert built.cwd == str(workspace)


# The sys_terminal_launch tool decides containment from the sandbox its launch gets. An
# unsandboxed terminal (the native shells) keeps an outside cwd; a sandboxed one refuses it.
def _placeholder(sandbox_type: str) -> TerminalEnvSpec:
    return TerminalEnvSpec(
        command="bash",
        allow_cwd_override=True,
        allow_sandbox_override=True,
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=".",
            sandbox=OSEnvSandboxSpec(type=sandbox_type),
        ),
    )


_UNSANDBOXED = _placeholder("none")
_SANDBOXED = _placeholder("linux_bwrap")


def _launch_tool(terminal_spec: TerminalEnvSpec) -> SysTerminalLaunchTool:
    # The launch tool reads only ``os_env`` and ``terminals`` from the agent spec, so a
    # stand-in with those two fields keeps the test free of a full agent definition.
    agent = cast(AgentSpec, SimpleNamespace(os_env=None, terminals={"bash": terminal_spec}))
    return SysTerminalLaunchTool(agent, TerminalRegistry())


def _tool_context(workspace: Path) -> ToolContext:
    return ToolContext(
        task_id="task",
        agent_id="agent",
        workspace=workspace,
        conversation_id="conversation",
    )


def test_sandbox_decision_is_the_one_the_refusal_relies_on(tmp_path: Path) -> None:
    # The refusal tests above would also pass through the fail-closed fallback, so pin the
    # decision itself: the unsandboxed launch is inactive and the forced one is active.
    _home, workspace = _workspace(tmp_path)
    unsandboxed = build_terminal_os_env_spec(_UNSANDBOXED, cwd_override=None)
    forced = build_terminal_os_env_spec(
        _UNSANDBOXED, cwd_override=None, sandbox_override="linux_bwrap"
    )
    assert not resolve_sandbox(unsandboxed, workspace).active
    assert resolve_sandbox(forced, workspace).active


def test_unsandboxed_launch_tool_keeps_an_outside_cwd(tmp_path: Path) -> None:
    home, workspace = _workspace(tmp_path)
    tool = _launch_tool(_UNSANDBOXED)
    ctx = _tool_context(workspace)
    assert tool._resolve_cwd("../outside", _UNSANDBOXED, ctx) == os.path.realpath(home / "outside")
    assert tool._resolve_cwd("sub", _UNSANDBOXED, ctx) == os.path.realpath(workspace / "sub")


def test_sandboxed_launch_tool_refuses_an_outside_cwd(tmp_path: Path) -> None:
    home, workspace = _workspace(tmp_path)
    tool = _launch_tool(_SANDBOXED)
    ctx = _tool_context(workspace)
    for override in ["../outside", "escape", str(home / "outside")]:
        with pytest.raises(CwdOverrideRefused, match="outside the allowed root"):
            tool._resolve_cwd(override, _SANDBOXED, ctx)
    assert tool._resolve_cwd("sub", _SANDBOXED, ctx) == os.path.realpath(workspace / "sub")


def test_forced_sandbox_launch_tool_refuses_an_outside_cwd(tmp_path: Path) -> None:
    _home, workspace = _workspace(tmp_path)
    tool = _launch_tool(_UNSANDBOXED)
    ctx = _tool_context(workspace)
    with pytest.raises(CwdOverrideRefused, match="outside the allowed root"):
        tool._resolve_cwd("../outside", _UNSANDBOXED, ctx, sandbox_override="linux_bwrap")
    assert tool._resolve_cwd(
        "sub", _UNSANDBOXED, ctx, sandbox_override="linux_bwrap"
    ) == os.path.realpath(workspace / "sub")


@pytest.mark.parametrize("terminal", [_UNSANDBOXED, _SANDBOXED], ids=["unsandboxed", "sandboxed"])
def test_launch_tool_refuses_a_loop_whatever_the_sandbox(
    tmp_path: Path, terminal: TerminalEnvSpec
) -> None:
    _home, workspace = _workspace(tmp_path)
    with pytest.raises(CwdOverrideRefused, match="symlink loop"):
        _launch_tool(terminal)._resolve_cwd("docs", terminal, _tool_context(workspace))


def test_launch_tool_without_override_returns_the_default_root(tmp_path: Path) -> None:
    _home, workspace = _workspace(tmp_path)
    assert _launch_tool(_UNSANDBOXED)._resolve_cwd(
        None, _UNSANDBOXED, _tool_context(workspace)
    ) == str(workspace)


@pytest.mark.parametrize(
    ("terminal", "override", "expected"),
    [
        (_SANDBOXED, "../outside", "outside the allowed root"),
        (_UNSANDBOXED, "loop", "symlink loop"),
    ],
    ids=["sandboxed-outside-refused", "unsandboxed-loop-refused"],
)
def test_launch_tool_reports_a_refused_override_to_the_caller(
    tmp_path: Path, terminal: TerminalEnvSpec, override: str, expected: str
) -> None:
    _home, workspace = _workspace(tmp_path)
    # Refusals return before any launch, so no tmux session is started here.
    envelope = json.loads(
        _launch_tool(terminal).invoke(
            json.dumps({"terminal": "bash", "session": "s1", "cwd": override}),
            _tool_context(workspace),
        )
    )
    assert "cwd override rejected" in envelope["error"]
    assert expected in envelope["error"]


# A terminal with no ``sandbox:`` block is sandboxed only for a Claude SDK session, whose
# launch gets the platform default. Every other pane starts unwrapped, as before this change.
# The agent spec's harness decides which session it is; a stand-in spec would not carry one.
_NO_BLOCK = TerminalEnvSpec(
    command="bash",
    allow_cwd_override=True,
    os_env=OSEnvSpec(type="caller_process", cwd="."),
)


def _agent(
    terminal_spec: TerminalEnvSpec,
    *,
    harness: str | None = None,
    os_env: OSEnvSpec | None = None,
) -> AgentSpec:
    executor = ExecutorSpec(config={"harness": harness}) if harness else ExecutorSpec()
    return AgentSpec(
        spec_version=1,
        name="terminal-test",
        executor=executor,
        os_env=os_env,
        terminals={"bash": terminal_spec},
    )


def _tool(
    terminal_spec: TerminalEnvSpec,
    *,
    harness: str | None = None,
    os_env: OSEnvSpec | None = None,
) -> SysTerminalLaunchTool:
    return SysTerminalLaunchTool(
        _agent(terminal_spec, harness=harness, os_env=os_env), TerminalRegistry()
    )


def _sandbox_decision_must_not_run(*_args: Any, **_kwargs: Any) -> Any:
    raise AssertionError("an unsandboxed launch must not evaluate a sandbox")


def _stub_resolve_sandbox(monkeypatch: pytest.MonkeyPatch, *, active: bool) -> None:
    monkeypatch.setattr(
        terminal_module, "resolve_sandbox", lambda *_a, **_k: SimpleNamespace(active=active)
    )


def test_block_less_pane_keeps_an_outside_cwd_outside_claude_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, workspace = _workspace(tmp_path)
    monkeypatch.setattr(terminal_module, "resolve_sandbox", _sandbox_decision_must_not_run)
    tool = _tool(_NO_BLOCK)
    assert tool._resolve_cwd(
        "../outside", _NO_BLOCK, _tool_context(workspace)
    ) == os.path.realpath(home / "outside")


def test_block_less_pane_launches_with_the_outside_cwd_unwrapped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, workspace = _workspace(tmp_path)
    tool = _tool(_NO_BLOCK)
    captured: dict[str, Any] = {}

    async def capture_launch(
        conversation_id: str, name: str, key: str, spec: Any, **kwargs: Any
    ) -> None:
        captured.update(spec=spec, **kwargs)
        raise RuntimeError("stop before tmux")

    monkeypatch.setattr(tool._registry, "launch", capture_launch)
    envelope = json.loads(
        tool.invoke(
            json.dumps({"terminal": "bash", "session": "s1", "cwd": "../outside"}),
            _tool_context(workspace),
        )
    )
    assert envelope == {"error": "launch failed: stop before tmux"}
    built = build_terminal_os_env_spec(
        captured["spec"],
        parent_os_env_spec=captured["parent_os_env"],
        cwd_override=captured["cwd_override"],
    )
    assert built.cwd == os.path.realpath(home / "outside")
    assert built.sandbox is None


def test_block_less_claude_sdk_pane_refuses_an_outside_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home, workspace = _workspace(tmp_path)
    _stub_resolve_sandbox(monkeypatch, active=True)
    with pytest.raises(CwdOverrideRefused, match="outside the allowed root") as refused:
        _tool(_NO_BLOCK, harness="claude-sdk")._resolve_cwd(
            "../outside", _NO_BLOCK, _tool_context(workspace)
        )
    assert "runs sandboxed" in str(refused.value)


# The sandbox decision only checks whether model access exists, so a sentinel stands in for it.
_ACCESS = cast(ClaudeModelAccess, object())


def test_model_access_at_the_override_sandboxes_the_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The registry asks the model-access resolver about the cwd the launch starts in, the override.
    # Access that exists only there makes the launch sandboxed, so the escape must be refused.
    home, workspace = _workspace(tmp_path)
    outside = Path(os.path.realpath(home / "outside"))
    _stub_resolve_sandbox(monkeypatch, active=True)
    tool = _tool(_NO_BLOCK)

    async def resolver(_conversation_id: str, cwd: Path) -> ClaudeModelAccess | None:
        return _ACCESS if cwd == outside else None

    tool._registry.model_access_resolver = resolver
    with pytest.raises(CwdOverrideRefused, match="outside the allowed root") as refused:
        tool._resolve_cwd("../outside", _NO_BLOCK, _tool_context(workspace))
    assert "runs sandboxed" in str(refused.value)


def test_model_access_only_at_the_root_does_not_sandbox_the_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Access at the root does not decide the launch: the registry finds none at the override and
    # launches unwrapped, so the override is kept.
    home, workspace = _workspace(tmp_path)
    outside = Path(os.path.realpath(home / "outside"))
    monkeypatch.setattr(terminal_module, "resolve_sandbox", _sandbox_decision_must_not_run)
    tool = _tool(_NO_BLOCK)

    async def resolver(_conversation_id: str, cwd: Path) -> ClaudeModelAccess | None:
        return None if cwd == outside else _ACCESS

    tool._registry.model_access_resolver = resolver
    assert tool._resolve_cwd("../outside", _NO_BLOCK, _tool_context(workspace)) == str(outside)


def test_type_none_pane_keeps_an_outside_cwd_for_claude_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, workspace = _workspace(tmp_path)
    monkeypatch.setattr(terminal_module, "resolve_sandbox", _sandbox_decision_must_not_run)
    resolved = _tool(_UNSANDBOXED, harness="claude-sdk")._resolve_cwd(
        "../outside", _UNSANDBOXED, _tool_context(workspace)
    )
    assert resolved == os.path.realpath(home / "outside")


def test_explicit_sandbox_refuses_an_outside_cwd_outside_claude_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home, workspace = _workspace(tmp_path)
    _stub_resolve_sandbox(monkeypatch, active=True)
    with pytest.raises(CwdOverrideRefused, match="outside the allowed root"):
        _tool(_SANDBOXED)._resolve_cwd("../outside", _SANDBOXED, _tool_context(workspace))


@pytest.mark.parametrize(
    "harness", [None, "claude-sdk"], ids=["explicit-sandbox", "claude-sdk-no-block"]
)
def test_sandbox_evaluation_error_refuses_and_logs_the_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    harness: str | None,
) -> None:
    _home, workspace = _workspace(tmp_path)
    terminal = _SANDBOXED if harness is None else _NO_BLOCK

    def broken_probe(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("bwrap probe failed: binary missing")

    monkeypatch.setattr(terminal_module, "resolve_sandbox", broken_probe)
    with pytest.raises(CwdOverrideRefused, match="outside the allowed root"):
        _tool(terminal, harness=harness)._resolve_cwd(
            "../outside", terminal, _tool_context(workspace)
        )
    assert "bwrap probe failed: binary missing" in caplog.text


def test_refusal_for_an_unsandboxed_terminal_does_not_call_it_sandboxed(tmp_path: Path) -> None:
    _home, workspace = _workspace(tmp_path)
    # The REST route and every other builder caller contain an override, whatever the sandbox.
    # The wording must not describe the terminal as sandboxed (the tmp path may contain the
    # word, so the assertion checks the sandbox sentence rather than the bare word).
    with pytest.raises(CwdOverrideRefused, match="outside the allowed root") as refused:
        build_terminal_os_env_spec(_terminal_spec(str(workspace)), cwd_override="../outside")
    assert "runs sandboxed" not in str(refused.value)
    assert "workspace root" not in str(refused.value)


# Parity with the previous behavior for unsandboxed terminals. The tool previously passed the
# raw override through, so
# the launch-time check was the builder's: a placeholder cwd took the override and accepted it,
# and a cwd the spec names (the terminal's own, or the agent's for an inherited os_env) was the
# root the builder checked it against. The tool accepts an unsandboxed override in every shape,
# as before, and the builder reproduces the previous outcome. A symlink loop is still refused.
@pytest.mark.parametrize(
    ("terminal_kind", "agent_kind", "override", "expected"),
    [
        ("own-cwd", "cwd", "../outside", None),
        ("own-cwd", "cwd", "sub", "project/sub"),
        ("inherit", "cwd", "../outside", None),
        ("inherit", "cwd", "sub", "project/sub"),
        ("own-placeholder", "cwd", "../outside", "outside"),
        ("inherit", "placeholder", "../outside", "outside"),
        ("inherit", "none", "../outside", "outside"),
        ("own-placeholder", "none", "../outside", "outside"),
    ],
)
def test_unsandboxed_override_outcomes_match_previous_behavior(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_kind: str,
    agent_kind: str,
    override: str,
    expected: str | None,
) -> None:
    home, workspace = _workspace(tmp_path)
    no_sandbox = OSEnvSandboxSpec(type="none")
    terminal_os_env = {
        "own-cwd": OSEnvSpec(type="caller_process", cwd=str(workspace), sandbox=no_sandbox),
        "own-placeholder": OSEnvSpec(type="caller_process", cwd=".", sandbox=no_sandbox),
        "inherit": None,
    }[terminal_kind]
    agent_os_env = {
        "cwd": OSEnvSpec(type="caller_process", cwd=str(workspace)),
        "placeholder": OSEnvSpec(type="caller_process", cwd="."),
        "none": None,
    }[agent_kind]
    terminal = TerminalEnvSpec(command="bash", allow_cwd_override=True, os_env=terminal_os_env)
    tool = _tool(terminal, os_env=agent_os_env)
    captured: dict[str, Any] = {}

    async def capture_launch(
        conversation_id: str, name: str, key: str, spec: Any, **kwargs: Any
    ) -> None:
        captured.update(spec=spec, **kwargs)
        raise RuntimeError("stop before tmux")

    monkeypatch.setattr(tool._registry, "launch", capture_launch)
    envelope = json.loads(
        tool.invoke(
            json.dumps({"terminal": "bash", "session": "s1", "cwd": override}),
            _tool_context(workspace),
        )
    )
    assert envelope == {"error": "launch failed: stop before tmux"}
    launch_builder = {
        "parent_os_env_spec": captured["parent_os_env"],
        "cwd_override": captured["cwd_override"],
    }
    if expected is None:
        with pytest.raises(CwdOverrideRefused, match="outside the allowed root") as refused:
            build_terminal_os_env_spec(captured["spec"], **launch_builder)
        assert "A terminal cwd override must point at the spec's cwd or a subdirectory" in str(
            refused.value
        )
        return
    built = build_terminal_os_env_spec(captured["spec"], **launch_builder)
    assert built.cwd == os.path.realpath(home / expected)


def _resolution_that_moves(
    monkeypatch: pytest.MonkeyPatch, target: str, first: str, later: str
) -> list[str]:
    """Make *target* resolve to *first* once and to *later* on every call after."""
    real_realpath = os.path.realpath
    seen: list[str] = []

    def moving_realpath(path: Any, *args: Any, **kwargs: Any) -> str:
        if os.fspath(path) == target:
            seen.append(target)
            return first if len(seen) == 1 else later
        return real_realpath(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", moving_realpath)
    return seen


def test_contained_override_is_the_path_that_was_checked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The candidate first resolves outside the root and would resolve inside on a
    # second look. Resolving once means the outside value is refused, not returned.
    home, workspace = _workspace(tmp_path)
    outside = str(home / "outside")
    seen = _resolution_that_moves(
        monkeypatch, str(workspace / "moving"), outside, str(workspace / "sub")
    )
    with pytest.raises(CwdOverrideRefused, match="outside the allowed root"):
        terminal_module.resolve_cwd_override(str(workspace), "moving", contain=True)
    assert len(seen) == 1


def test_launch_tool_checks_and_returns_one_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The sandbox decision, the containment check and the returned cwd all use the
    # first resolution, so a later change cannot slip an outside path through.
    home, workspace = _workspace(tmp_path)
    seen = _resolution_that_moves(
        monkeypatch, str(workspace / "moving"), str(home / "outside"), str(workspace / "sub")
    )
    tool = _launch_tool(_UNSANDBOXED)
    with pytest.raises(CwdOverrideRefused, match="outside the allowed root"):
        tool._resolve_cwd(
            "moving", _UNSANDBOXED, _tool_context(workspace), sandbox_override="linux_bwrap"
        )
    assert len(seen) == 1
