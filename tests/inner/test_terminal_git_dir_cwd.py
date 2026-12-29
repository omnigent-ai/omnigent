"""SEC-38820: a terminal cwd override can't point into the repository's ``.git`` directory.

The sandbox masks the hidden entries of its cwd and anchors its grants there. A terminal launched
with ``cwd=".git"`` therefore exposed ``.git/config`` to the terminal and to the file routes that
read through its environment, and the runner later ran host-side ``git`` against that config.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from omnigent.host.connect import _RUNNER_ENV_ALLOWLIST
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.os_env import create_os_environment
from omnigent.inner.terminal import (
    _ALLOW_GIT_DIR_CWD_ENV,
    _file_environment_spec,
    build_terminal_os_env_spec,
    refuse_git_dir_cwd,
)
from omnigent.spec.types import AgentSpec
from omnigent.terminals import TerminalRegistry
from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.sys_terminal import SysTerminalLaunchTool


def _spec(root: Path) -> TerminalEnvSpec:
    return TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(cwd=str(root), sandbox=OSEnvSandboxSpec(type="linux_bwrap")),
        allow_cwd_override=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git" / "hooks").mkdir(parents=True)
    (tmp_path / "src" / ".git-notes").mkdir(parents=True)
    (tmp_path / ".worktrees" / "feature").mkdir(parents=True)
    return tmp_path


@pytest.mark.parametrize(
    "override",
    [".git", ".git/hooks", "./.git", "src/../.git", ".GIT", ".Git/hooks"],
)
def test_cwd_override_into_git_dir_is_refused(repo: Path, override: str) -> None:
    with pytest.raises(ValueError, match=r"\.git directory"):
        build_terminal_os_env_spec(_spec(repo), cwd_override=override)


def test_absolute_cwd_override_into_git_dir_is_refused(repo: Path) -> None:
    with pytest.raises(ValueError, match=r"\.git directory"):
        build_terminal_os_env_spec(_spec(repo), cwd_override=str(repo / ".git"))


@pytest.mark.parametrize("git_dir", [".git", ".git/hooks", ".GIT"])
def test_override_materialized_as_the_spec_cwd_is_refused(repo: Path, git_dir: str) -> None:
    # sys_terminal_launch writes an absolute override in as the cwd of a placeholder spec, so the
    # spec cwd and the override are the same .git path and nothing below the root is left to check.
    target = repo / git_dir
    with pytest.raises(ValueError, match=r"\.git directory"):
        build_terminal_os_env_spec(
            _spec(target), cwd_override=str(target), cwd_trusted_root=str(repo)
        )


def test_the_error_names_the_resolved_path(repo: Path) -> None:
    with pytest.raises(ValueError, match=f"resolves to {(repo / '.git').resolve()}"):
        build_terminal_os_env_spec(_spec(repo), cwd_override="src/../.git")


@pytest.mark.parametrize("workspace_dir", [".git/wt/feature", "data/.Git/proj"])
@pytest.mark.parametrize("override", [".", "src", "<absolute>"])
def test_a_workspace_under_a_git_named_directory_keeps_working(
    tmp_path: Path, workspace_dir: str, override: str
) -> None:
    # A linked worktree in repo/.git/wt, or any .Git ancestor on a case-sensitive filesystem:
    # only the part below the session's root is checked.
    workspace = tmp_path / workspace_dir
    (workspace / "src").mkdir(parents=True)
    cwd = str(workspace) if override == "<absolute>" else override
    os_env = build_terminal_os_env_spec(_spec(workspace), cwd_override=cwd)
    assert os_env.cwd is not None
    assert (
        Path(os_env.cwd) == (workspace / ("." if override == "<absolute>" else override)).resolve()
    )


def test_materialized_override_under_a_git_named_workspace_keeps_working(tmp_path: Path) -> None:
    # sys_terminal_launch materializes the override as the spec cwd and passes the session root.
    workspace = tmp_path / ".git" / "wt" / "feature"
    (workspace / "src").mkdir(parents=True)
    target = workspace / "src"
    os_env = build_terminal_os_env_spec(
        _spec(target), cwd_override=str(target), cwd_trusted_root=str(workspace)
    )
    assert os_env.cwd == str(target.resolve())


def test_materialized_override_outside_the_trusted_root_is_checked_whole(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "elsewhere" / ".git"
    target.mkdir(parents=True)
    with pytest.raises(ValueError, match=r"\.git directory"):
        build_terminal_os_env_spec(
            _spec(target), cwd_override=str(target), cwd_trusted_root=str(workspace)
        )


def test_kill_switch_reaches_host_spawned_runners() -> None:
    # The host strips the runner's environment to an allowlist; the switch is read in the runner.
    assert _ALLOW_GIT_DIR_CWD_ENV in _RUNNER_ENV_ALLOWLIST


@pytest.mark.parametrize("override", [".", "src", ".worktrees/feature", "src/.git-notes"])
def test_working_tree_cwd_overrides_still_work(repo: Path, override: str) -> None:
    os_env = build_terminal_os_env_spec(_spec(repo), cwd_override=override)
    assert os_env.cwd is not None
    assert Path(os_env.cwd) == (repo / override).resolve()


def test_a_git_cwd_is_allowed_for_a_sandbox_none_terminal(repo: Path) -> None:
    # A sandbox:none terminal masks nothing, so the refusal is attack-only when a sandbox runs.
    spec = TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(cwd=str(repo), sandbox=OSEnvSandboxSpec(type="none")),
        allow_cwd_override=True,
    )
    os_env = build_terminal_os_env_spec(spec, cwd_override=".git")
    assert os_env.cwd == str((repo / ".git").resolve())


def test_a_sandbox_none_override_allows_a_git_cwd(repo: Path) -> None:
    spec = TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(cwd=str(repo), sandbox=OSEnvSandboxSpec(type="none")),
        allow_cwd_override=True,
        allow_sandbox_override=True,
    )
    os_env = build_terminal_os_env_spec(spec, cwd_override=".git", sandbox_override="none")
    assert os_env.cwd == str((repo / ".git").resolve())


def test_an_active_sandbox_still_refuses_a_git_cwd(repo: Path) -> None:
    spec = TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(cwd=str(repo), sandbox=OSEnvSandboxSpec(type="linux_bwrap")),
        allow_cwd_override=True,
    )
    with pytest.raises(ValueError, match=r"\.git directory"):
        build_terminal_os_env_spec(spec, cwd_override=".git")


def test_an_unset_sandbox_allows_a_git_cwd(repo: Path) -> None:
    # The shell of an unset-sandbox terminal is unsandboxed, so it keeps the cwd; its file
    # environment is anchored at the trusted root (see the file-environment tests).
    spec = TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(cwd=str(repo)),
        allow_cwd_override=True,
    )
    os_env = build_terminal_os_env_spec(spec, cwd_override=".git")
    assert os_env.cwd == str((repo / ".git").resolve())


def test_the_git_cwd_check_recheck_at_the_default_site(tmp_path: Path) -> None:
    workspace = tmp_path / ".git" / "wt" / "feature"
    workspace.mkdir(parents=True)
    # Below the trusted root: allowed; through .git outside it: refused.
    refuse_git_dir_cwd(str(workspace), str(workspace))
    with pytest.raises(ValueError, match="sandbox: none"):
        refuse_git_dir_cwd(str(workspace), str(tmp_path))
    # No trusted root: the whole path is checked, and the message says how to proceed.
    with pytest.raises(ValueError, match="sandbox: none"):
        refuse_git_dir_cwd(str(tmp_path / ".git"))
    refuse_git_dir_cwd(str(tmp_path / "src"))
    refuse_git_dir_cwd(None)


def test_kill_switch_restores_the_old_behavior(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_ALLOW_GIT_DIR_CWD_ENV, "1")
    os_env = build_terminal_os_env_spec(_spec(repo), cwd_override=".git")
    assert os_env.cwd is not None
    assert Path(os_env.cwd) == (repo / ".git").resolve()


def test_override_outside_the_root_is_still_refused(repo: Path) -> None:
    with pytest.raises(ValueError, match="outside the allowed root"):
        build_terminal_os_env_spec(_spec(repo), cwd_override="..")


def _unset_sandbox_spec(root: Path) -> TerminalEnvSpec:
    return TerminalEnvSpec(
        command="bash", os_env=OSEnvSpec(cwd=str(root)), allow_cwd_override=True
    )


def test_an_unset_sandbox_git_cwd_anchors_its_file_environment_at_the_root(repo: Path) -> None:
    spec = _unset_sandbox_spec(repo)
    shell = build_terminal_os_env_spec(spec, cwd_override=".git")
    file_spec = _file_environment_spec(
        spec, shell, parent_os_env_spec=None, cwd_override=".git", cwd_trusted_root=None
    )
    assert file_spec.cwd == str(repo.resolve())
    assert shell.cwd == str((repo / ".git").resolve())


def test_a_materialized_git_cwd_anchors_its_file_environment_at_the_trusted_root(
    repo: Path,
) -> None:
    # sys_terminal_launch passes the override as the spec cwd and the §4.6 root separately.
    target = repo / ".git"
    spec = _unset_sandbox_spec(target)
    shell = build_terminal_os_env_spec(spec, cwd_override=str(target), cwd_trusted_root=str(repo))
    file_spec = _file_environment_spec(
        spec,
        shell,
        parent_os_env_spec=None,
        cwd_override=str(target),
        cwd_trusted_root=str(repo),
    )
    assert file_spec.cwd == str(repo.resolve())


@pytest.mark.parametrize("override", [".", "src", ".worktrees/feature", "src/.git-notes"])
def test_a_working_tree_override_keeps_its_file_environment(repo: Path, override: str) -> None:
    spec = _unset_sandbox_spec(repo)
    shell = build_terminal_os_env_spec(spec, cwd_override=override)
    file_spec = _file_environment_spec(
        spec, shell, parent_os_env_spec=None, cwd_override=override, cwd_trusted_root=None
    )
    assert file_spec.cwd == shell.cwd


def test_an_unset_sandbox_git_file_environment_is_built_outside_git(repo: Path) -> None:
    # The environment builder, not a mock: the file environment it returns is anchored at the root,
    # where the default sandbox masks the .git entry. The shell's own environment stays at .git.
    spec = _unset_sandbox_spec(repo)
    shell = build_terminal_os_env_spec(spec, cwd_override=".git")
    file_spec = _file_environment_spec(
        spec, shell, parent_os_env_spec=None, cwd_override=".git", cwd_trusted_root=None
    )

    shell_env = create_os_environment(shell)
    file_env = create_os_environment(file_spec)
    assert shell_env is not None and file_env is not None
    try:
        assert Path(shell_env.cwd) == (repo / ".git").resolve()
        assert Path(file_env.cwd) == repo.resolve()
    finally:
        shell_env.close()
        file_env.close()


def _launch_tool(
    workspace: Path, sandbox: str | None, launches: list[dict[str, Any]]
) -> SysTerminalLaunchTool:
    # A launch that reaches the registry raises here, so the tests see whether the refusal ran
    # before any tmux spawn without starting one.
    async def fake_launch(*_args: Any, **kwargs: Any) -> None:
        launches.append(kwargs)
        raise RuntimeError("launch reached")

    terminal = TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type=sandbox)) if sandbox is not None else None,
        allow_cwd_override=True,
    )
    spec = AgentSpec(spec_version=1, name="sec-38820", terminals={"bash": terminal})
    registry = TerminalRegistry()
    registry.launch = fake_launch  # type: ignore[method-assign]
    return SysTerminalLaunchTool(spec, registry)


def _launch(tool: SysTerminalLaunchTool, workspace: Path, cwd: str) -> dict[str, Any]:
    ctx = ToolContext(
        task_id="task", agent_id="agent", workspace=workspace, conversation_id="conv"
    )
    arguments = json.dumps({"terminal": "bash", "session": "s1", "cwd": cwd})
    return json.loads(tool.invoke(arguments, ctx))


_ANCESTORS = ["..", "../../", "<parent>", "<grandparent>"]


def _ancestor_cwd(tmp_path: Path, workspace: Path, cwd_from_workspace: str) -> str:
    return {
        "<parent>": str(workspace.parent),
        "<grandparent>": str(tmp_path),
    }.get(cwd_from_workspace, cwd_from_workspace)


@pytest.mark.parametrize("cwd_from_workspace", _ANCESTORS)
def test_an_unsandboxed_launch_allows_an_ancestor_of_the_workspace(
    tmp_path: Path, cwd_from_workspace: str
) -> None:
    workspace = tmp_path / "outer" / "ws"
    workspace.mkdir(parents=True)
    launches: list[dict[str, Any]] = []
    cwd = _ancestor_cwd(tmp_path, workspace, cwd_from_workspace)
    result = _launch(_launch_tool(workspace, None, launches), workspace, cwd)
    assert result == {"error": "launch failed: launch reached"}
    assert len(launches) == 1


@pytest.mark.parametrize("cwd_from_workspace", _ANCESTORS)
def test_a_named_sandbox_refuses_an_ancestor_of_the_workspace(
    tmp_path: Path, cwd_from_workspace: str
) -> None:
    # A sandboxed launch refuses an override that escapes the root (SEC-38877), so the root's
    # .git never sits below a sandbox cwd on this path.
    workspace = tmp_path / "outer" / "ws"
    workspace.mkdir(parents=True)
    launches: list[dict[str, Any]] = []
    cwd = _ancestor_cwd(tmp_path, workspace, cwd_from_workspace)
    result = _launch(_launch_tool(workspace, "linux_bwrap", launches), workspace, cwd)
    assert result["error"].startswith("cwd override rejected:"), result
    assert launches == []


@pytest.mark.parametrize("sandbox", ["linux_bwrap", None])
@pytest.mark.parametrize("cwd_from_workspace", [".", "src", "src/deeper"])
def test_launch_allows_the_workspace_and_its_subdirectories(
    tmp_path: Path, sandbox: str | None, cwd_from_workspace: str
) -> None:
    workspace = tmp_path / "ws"
    (workspace / "src" / "deeper").mkdir(parents=True)
    launches: list[dict[str, Any]] = []
    cwd = str((workspace / cwd_from_workspace).resolve())
    result = _launch(_launch_tool(workspace, sandbox, launches), workspace, cwd)
    assert result == {"error": "launch failed: launch reached"}
    assert len(launches) == 1


def test_a_sandbox_none_terminal_may_launch_above_the_workspace(tmp_path: Path) -> None:
    # sandbox: none masks nothing, so the ancestor check does not apply to it.
    workspace = tmp_path / "ws"
    workspace.mkdir()
    launches: list[dict[str, Any]] = []
    result = _launch(_launch_tool(workspace, "none", launches), workspace, str(tmp_path))
    assert result == {"error": "launch failed: launch reached"}
    assert len(launches) == 1


def _linked_worktree(repo: Path, name: str, worktree: Path) -> None:
    # A linked worktree: the worktree's .git file names repo/.git/worktrees/<name>, whose commondir
    # file names the shared repo/.git directory.
    git_dir = repo / ".git" / "worktrees" / name
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("../..\n")
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n")


def _unset_spec(root: Path) -> TerminalEnvSpec:
    return TerminalEnvSpec(
        command="bash", os_env=OSEnvSpec(cwd=str(root)), allow_cwd_override=True
    )


@pytest.mark.parametrize("above", ["workspace_parent", "home_like", "worktrees_dir"])
def test_named_sandbox_above_the_root_masks_the_root_git_dir(tmp_path: Path, above: str) -> None:
    # SEC-38820: an override above the workspace launches, with <workspace>/.git in mask_paths.
    home = tmp_path / "home"
    workspace = home / "projects" / "ws"
    (workspace / ".git" / "hooks").mkdir(parents=True)
    cwd = {
        "workspace_parent": workspace.parent,
        "home_like": home,
        "worktrees_dir": tmp_path,
    }[above]
    os_env = build_terminal_os_env_spec(
        _spec(cwd), cwd_override=str(cwd), cwd_trusted_root=str(workspace)
    )
    assert os_env.cwd == str(cwd.resolve())
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths == [str((workspace / ".git").resolve())]


def test_named_sandbox_above_a_linked_worktree_masks_its_git_file(tmp_path: Path) -> None:
    # A <repo>-worktrees session: the worktree's .git file is masked. The shared repo/.git lies
    # outside the cwd, where the sandbox grants nothing, so it is not added.
    repo = tmp_path / "repo"
    (repo / ".git" / "hooks").mkdir(parents=True)
    worktree = tmp_path / "repo-worktrees" / "feature"
    _linked_worktree(repo, "feature", worktree)
    os_env = build_terminal_os_env_spec(
        _spec(worktree.parent), cwd_override=str(worktree.parent), cwd_trusted_root=str(worktree)
    )
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths == [str((worktree / ".git").resolve())]


def test_main_checkout_above_a_git_named_worktree_masks_the_common_dir(tmp_path: Path) -> None:
    # A session in repo/.git/wt/<name>: the override is the main checkout, so repo/.git is masked.
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    worktree = repo / ".git" / "wt" / "feature"
    (worktree / "src").mkdir(parents=True)
    os_env = build_terminal_os_env_spec(
        _spec(repo), cwd_override=str(repo), cwd_trusted_root=str(worktree)
    )
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths == [str((repo / ".git").resolve())]


def test_repo_root_from_a_subdirectory_session_masks_its_git_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    os_env = build_terminal_os_env_spec(
        _spec(repo), cwd_override=str(repo), cwd_trusted_root=str(repo / "sub")
    )
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths == [str((repo / ".git").resolve())]


def test_no_git_metadata_above_the_root_needs_no_mask(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    os_env = build_terminal_os_env_spec(
        _spec(tmp_path), cwd_override=str(tmp_path), cwd_trusted_root=str(workspace)
    )
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths is None


def test_git_metadata_outside_the_override_is_not_masked(tmp_path: Path) -> None:
    # A git dir above the override is not inside the sandbox's cwd, so the cwd grants never
    # reach it.
    (tmp_path / ".git").mkdir()
    workspace = tmp_path / "outer" / "ws"
    workspace.mkdir(parents=True)
    cwd = tmp_path / "outer"
    os_env = build_terminal_os_env_spec(
        _spec(cwd), cwd_override=str(cwd), cwd_trusted_root=str(workspace)
    )
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths is None


def test_sandbox_none_above_the_root_is_unchanged(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    spec = TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(cwd=str(repo), sandbox=OSEnvSandboxSpec(type="none")),
        allow_cwd_override=True,
    )
    (repo / "sub").mkdir()
    os_env = build_terminal_os_env_spec(
        spec, cwd_override=str(repo), cwd_trusted_root=str(repo / "sub")
    )
    assert os_env.cwd == str(repo.resolve())
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths is None


def test_kill_switch_skips_the_root_git_masks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_ALLOW_GIT_DIR_CWD_ENV, "1")
    workspace = tmp_path / "ws"
    (workspace / ".git").mkdir(parents=True)
    os_env = build_terminal_os_env_spec(
        _spec(tmp_path), cwd_override=str(tmp_path), cwd_trusted_root=str(workspace)
    )
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths is None


def test_unset_sandbox_above_the_root_gets_the_anchored_file_environment(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / ".git").mkdir(parents=True)
    spec = _unset_spec(tmp_path)
    shell = build_terminal_os_env_spec(
        spec, cwd_override=str(tmp_path), cwd_trusted_root=str(workspace)
    )
    file_spec = _file_environment_spec(
        spec,
        shell,
        parent_os_env_spec=None,
        cwd_override=str(tmp_path),
        cwd_trusted_root=str(workspace),
    )
    assert shell.cwd == str(tmp_path.resolve())
    assert file_spec.cwd == str(workspace.resolve())


def test_kill_switch_skips_the_file_environment_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_ALLOW_GIT_DIR_CWD_ENV, "1")
    workspace = tmp_path / "ws"
    (workspace / ".git").mkdir(parents=True)
    spec = _unset_spec(tmp_path)
    shell = build_terminal_os_env_spec(
        spec, cwd_override=str(tmp_path), cwd_trusted_root=str(workspace)
    )
    file_spec = _file_environment_spec(
        spec,
        shell,
        parent_os_env_spec=None,
        cwd_override=str(tmp_path),
        cwd_trusted_root=str(workspace),
    )
    assert file_spec.cwd == shell.cwd


def _allow_hidden_spec(root: Path, allow_hidden: list[str]) -> TerminalEnvSpec:
    return TerminalEnvSpec(
        command="bash",
        os_env=OSEnvSpec(
            cwd=str(root),
            sandbox=OSEnvSandboxSpec(type="linux_bwrap", cwd_allow_hidden=allow_hidden),
        ),
        allow_cwd_override=True,
    )


def test_a_named_sandbox_cwd_at_the_root_adds_no_root_git_mask(repo: Path) -> None:
    # The sandbox already masks the root's top-level .git by default, so nothing is added at
    # the root.
    os_env = build_terminal_os_env_spec(_spec(repo), cwd_override=".", cwd_trusted_root=str(repo))
    assert os_env.cwd == str(repo.resolve())
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths is None


@pytest.mark.parametrize("allow_hidden", [[".git"], ["*"]])
def test_cwd_allow_hidden_git_adds_no_root_git_mask_above_the_root(
    tmp_path: Path, allow_hidden: list[str]
) -> None:
    # The spec exposes .git at its root on purpose, so no mask is added for an ancestor cwd either.
    workspace = tmp_path / "ws"
    (workspace / ".git" / "hooks").mkdir(parents=True)
    os_env = build_terminal_os_env_spec(
        _allow_hidden_spec(tmp_path, allow_hidden),
        cwd_override=str(tmp_path),
        cwd_trusted_root=str(workspace),
    )
    assert os_env.cwd == str(tmp_path.resolve())
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths is None


def test_other_cwd_allow_hidden_entries_still_mask_the_root_git_dir(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    (workspace / ".git" / "hooks").mkdir(parents=True)
    os_env = build_terminal_os_env_spec(
        _allow_hidden_spec(tmp_path, [".venv"]),
        cwd_override=str(tmp_path),
        cwd_trusted_root=str(workspace),
    )
    assert os_env.sandbox is not None
    assert os_env.sandbox.mask_paths == [str((workspace / ".git").resolve())]


def test_root_git_mask_is_logged_with_its_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.inner.terminal")
    workspace = tmp_path / "ws"
    (workspace / ".git" / "hooks").mkdir(parents=True)
    build_terminal_os_env_spec(
        _spec(tmp_path), cwd_override=str(tmp_path), cwd_trusted_root=str(workspace)
    )
    assert "SEC-38820: masking the trusted root's git metadata" in caplog.text
    assert str((workspace / ".git").resolve()) in caplog.text
