"""Owner-only writes to harness configuration: name matching and runner-side target checks.

The server refuses a non-owner's write whose path names a harness configuration entry, and asks
the runner to refuse a change whose resolved target lands in one, or outside the workspace.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from omnigent.entities import DEFAULT_ENVIRONMENT_ID
from omnigent.entities.environment_filesystem import (
    OWNER_ONLY_WRITE_ERROR_CODE,
    matched_executable_config_entry,
)
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import create_os_environment
from omnigent.runner import create_runner_app
from omnigent.runner.environment_filesystem import harness_config_write_refusal
from omnigent.runner.resource_registry import SessionResourceRegistry
from tests.runner.helpers import NullServerClient


@pytest.mark.parametrize(
    ("path", "entry"),
    [
        (".claude/settings.local.json", ".claude"),
        ("project/.claude/settings.json", ".claude"),
        (".CLAUDE/settings.local.json", ".claude"),
        (".claude./settings.local.json", ".claude"),
        (".claude:stream/settings.local.json", ".claude"),
        ("project\\.claude\\settings.local.json", ".claude"),
        ("C:.claude\\settings.local.json", ".claude"),
        (".mcp.json", ".mcp.json"),
        (".git/hooks/pre-commit", ".git"),
        (".config/git/config", ".config/git/config"),
        (".cursor/hooks/audit.sh", ".cursor/hooks"),
        (".cursor/mcp.json", ".cursor/mcp.json"),
        ("project/.windsurf/hooks.json", ".windsurf/hooks.json"),
        ("opencode.jsonc", "opencode.jsonc"),
        (".claude.json", ".claude.json"),
    ],
)
def test_names_harness_configuration(path: str, entry: str) -> None:
    assert matched_executable_config_entry(path) == entry


@pytest.mark.parametrize(
    "path",
    [
        "notes/claude.md",
        "src/.claudette/x",
        "README.md",
        ".config/opencode/notes.md",
        ".config/git/ignore",
        # Rules and instruction files reach the agent as text, under its tool policy.
        ".cursor/rules/style.mdc",
        ".cursor/commands/review.md",
        ".windsurf/rules/always-on.md",
        ".agents/skills/review/SKILL.md",
    ],
)
def test_other_paths_are_not_harness_configuration(path: str) -> None:
    assert matched_executable_config_entry(path) is None


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text("{}")
    (root / ".cursor" / "rules").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "notes").symlink_to(".claude")
    (root / "todo.md").symlink_to(".claude/settings.json")
    (root / "rules").symlink_to(".cursor/rules")
    (tmp_path / "elsewhere").mkdir()
    (root / "out").symlink_to(tmp_path / "elsewhere")
    return root


@pytest.mark.parametrize("path", ["notes/settings.local.json", "todo.md", "notes/../.claude/x"])
def test_write_through_a_link_into_harness_configuration_is_refused(
    workspace: Path, path: str
) -> None:
    assert harness_config_write_refusal(workspace, workspace, path, follow_leaf=True) == (
        "harness_config",
        ".claude",
    )


def test_write_landing_outside_the_workspace_is_refused(workspace: Path) -> None:
    assert harness_config_write_refusal(workspace, workspace, "out/a.txt", follow_leaf=True) == (
        "outside_workspace",
        None,
    )


@pytest.mark.parametrize("path", ["src/app.py", "rules/style.mdc", "new/dir/file.txt"])
def test_other_writes_in_the_workspace_proceed(workspace: Path, path: str) -> None:
    assert harness_config_write_refusal(workspace, workspace, path, follow_leaf=True) is None


def test_delete_of_a_link_is_judged_by_the_link_not_its_target(workspace: Path) -> None:
    assert harness_config_write_refusal(workspace, workspace, "notes", follow_leaf=False) is None
    assert harness_config_write_refusal(
        workspace, workspace, "notes/settings.json", follow_leaf=False
    ) == ("harness_config", ".claude")


def test_recursive_delete_refuses_a_directory_holding_harness_configuration(
    workspace: Path,
) -> None:
    hook = workspace / "project" / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh")
    assert harness_config_write_refusal(
        workspace, workspace, "project", follow_leaf=False, recursive=True
    ) == ("harness_config", ".git")
    assert harness_config_write_refusal(workspace, workspace, "project", follow_leaf=False) is None
    assert (
        harness_config_write_refusal(
            workspace, workspace, "src", follow_leaf=False, recursive=True
        )
        is None
    )


def test_recursive_delete_of_a_linked_directory_does_not_walk_its_target(
    workspace: Path,
) -> None:
    hook = workspace / "project" / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh")
    (workspace / "linked-project").symlink_to(workspace / "project")
    assert (
        harness_config_write_refusal(
            workspace, workspace, "linked-project", follow_leaf=False, recursive=True
        )
        is None
    )


def test_environment_rooted_inside_harness_configuration_is_refused(
    workspace: Path, tmp_path: Path
) -> None:
    assert (
        harness_config_write_refusal(workspace / "src", workspace, "a.py", follow_leaf=True)
        is None
    )
    assert harness_config_write_refusal(
        workspace / ".claude", workspace, "settings.json", follow_leaf=True
    ) == ("harness_config", ".claude")
    assert harness_config_write_refusal(tmp_path, workspace, ".bashrc", follow_leaf=True) == (
        "outside_workspace",
        None,
    )


def test_workspace_that_is_itself_under_harness_configuration_keeps_its_files(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "repo" / ".claude" / "worktrees" / "feature"
    workspace.mkdir(parents=True)
    assert harness_config_write_refusal(workspace, workspace, "src/a.py", follow_leaf=True) is None


@pytest.fixture
def runner_workspace(tmp_path: Path) -> Path:
    root = tmp_path / "workspace"
    (root / ".claude").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "notes").symlink_to(".claude")
    (tmp_path / "elsewhere").mkdir()
    (root / "out").symlink_to(tmp_path / "elsewhere")
    return root


@pytest.fixture
async def runner_client(runner_workspace: Path) -> AsyncIterator[httpx.AsyncClient]:
    """The runner app serving the real filesystem routes over the workspace."""
    os_env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(runner_workspace),
            sandbox=OSEnvSandboxSpec(type="none"),
        ),
    )
    assert os_env is not None
    registry = SessionResourceRegistry()
    registry._primary_envs["conv_test"] = os_env
    app = create_runner_app(
        resource_registry=registry,
        runner_workspace=runner_workspace,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        yield client


def _file_url(path: str, guard: bool = False) -> str:
    query = "?harness_config_guard=true" if guard else ""
    return (
        f"/v1/sessions/conv_test/resources/environments/{DEFAULT_ENVIRONMENT_ID}"
        f"/filesystem/{path}{query}"
    )


@pytest.mark.asyncio
async def test_guarded_write_through_a_link_into_harness_configuration_is_refused(
    runner_client: httpx.AsyncClient, runner_workspace: Path
) -> None:
    resp = await runner_client.put(
        _file_url("notes/settings.local.json", guard=True),
        json={"content": "{}", "encoding": "utf-8"},
    )
    assert resp.status_code == 403, resp.text
    error = resp.json()["error"]
    assert error["code"] == OWNER_ONLY_WRITE_ERROR_CODE
    assert error["reason"] == "harness_config"
    assert error["entry"] == ".claude"
    assert not (runner_workspace / ".claude" / "settings.local.json").exists()


@pytest.mark.asyncio
async def test_guarded_write_landing_outside_the_workspace_is_refused(
    runner_client: httpx.AsyncClient, runner_workspace: Path
) -> None:
    resp = await runner_client.put(
        _file_url("out/a.txt", guard=True),
        json={"content": "x", "encoding": "utf-8"},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["reason"] == "outside_workspace"
    assert not (runner_workspace.parent / "elsewhere" / "a.txt").exists()


@pytest.mark.asyncio
async def test_unguarded_write_through_a_link_proceeds(
    runner_client: httpx.AsyncClient, runner_workspace: Path
) -> None:
    # The owner's writes are not checked, so the runner accepts them as before.
    resp = await runner_client.put(
        _file_url("notes/settings.local.json"),
        json={"content": "{}", "encoding": "utf-8"},
    )
    assert resp.status_code == 200, resp.text
    assert (runner_workspace / ".claude" / "settings.local.json").read_text() == "{}"


@pytest.mark.asyncio
async def test_guarded_write_in_the_workspace_proceeds(
    runner_client: httpx.AsyncClient, runner_workspace: Path
) -> None:
    resp = await runner_client.put(
        _file_url("src/app.py", guard=True),
        json={"content": "print(1)", "encoding": "utf-8"},
    )
    assert resp.status_code == 200, resp.text
    assert (runner_workspace / "src" / "app.py").read_text() == "print(1)"


@pytest.mark.asyncio
async def test_guarded_delete_through_a_link_is_refused(
    runner_client: httpx.AsyncClient, runner_workspace: Path
) -> None:
    target = runner_workspace / ".claude" / "settings.json"
    target.write_text("{}")
    resp = await runner_client.delete(_file_url("notes/settings.json", guard=True))
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["reason"] == "harness_config"
    assert target.exists()
