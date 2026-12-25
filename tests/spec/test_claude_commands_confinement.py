"""Project ``.claude/commands`` discovery follows links only inside the repository, and
under a filesystem sandbox only to paths the sandbox shows."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

import omnigent.runner
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.runner import environment_filesystem
from omnigent.spec import skill_sources
from omnigent.spec.skill_sources import SkillSourceContext, resolve_session_skills
from omnigent.spec.types import AgentSpec, ExecutorSpec

pytestmark = pytest.mark.skipif(
    not environment_filesystem._BENEATH_SUPPORTED,
    reason="requires directory-relative opens",
)

_SECRET = "https://user:token@example.com\n"


@pytest.fixture
def layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A home with a credentials file and user commands, and a project repository inside it."""
    home = (tmp_path / "home").resolve()
    (home / ".claude" / "commands").mkdir(parents=True)
    (home / ".git-credentials").write_text(_SECRET)
    project = home / "project"
    (project / ".git").mkdir(parents=True)
    commands = project / ".claude" / "commands"
    (commands / "ops").mkdir(parents=True)
    (commands / "deploy.md").write_text("Deploy the service\n")
    (commands / "ops" / "status.md").write_text("Show status\n")
    return home, project, commands


def _commands(home: Path, project: Path) -> dict[str, str]:
    ctx = SkillSourceContext(roots=(project,), home=home, skills_filter="all", bundle_dir=None)
    return {spec.name: spec.description for spec in skill_sources._claude_code_commands(ctx)}


def test_project_commands_load(layout: tuple[Path, Path, Path]) -> None:
    home, project, _commands_dir = layout
    commands = _commands(home, project)
    assert commands["deploy"] == "Deploy the service"
    assert commands["ops:status"] == "Show status"


def test_project_command_with_crlf_frontmatter_keeps_its_description(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, commands_dir = layout
    (commands_dir / "release.md").write_bytes(
        b"---\r\ndescription: Cut a release\r\n---\r\nRun the release steps\r\n"
    )
    assert _commands(home, project)["release"] == "Cut a release"


def test_project_command_linked_to_a_host_file_is_skipped(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, commands_dir = layout
    # A command linked to a file outside the repository is skipped.
    (commands_dir / "notes.md").symlink_to(home / ".git-credentials")
    commands = _commands(home, project)
    assert "notes" not in commands
    assert all("token" not in description for description in commands.values())


def test_project_command_dir_linked_outside_is_skipped(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, commands_dir = layout
    outside = home / "outside"
    outside.mkdir()
    (outside / "leak.md").write_text(_SECRET)
    (commands_dir / "linked").symlink_to(outside, target_is_directory=True)
    assert "linked:leak" not in _commands(home, project)


def test_linked_project_claude_dir_skips_the_tier(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, _commands_dir = layout
    elsewhere = home / "elsewhere"
    (project / ".claude").rename(elsewhere)
    (project / ".claude").symlink_to(elsewhere, target_is_directory=True)
    assert "deploy" not in _commands(home, project)


def test_user_tier_still_follows_links(layout: tuple[Path, Path, Path]) -> None:
    home, project, _commands_dir = layout
    shared = home / "shared.md"
    shared.write_text("Shared personal command\n")
    (home / ".claude" / "commands" / "mine.md").symlink_to(shared)
    assert _commands(home, project)["mine"] == "Shared personal command"


def test_confined_read_refuses_a_file_replaced_by_a_link(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, commands_dir = layout
    command = commands_dir / "deploy.md"
    # Replaced by a link after discovery saw a regular file: the confined read refuses it.
    command.unlink()
    command.symlink_to(home / ".git-credentials")
    assert (
        skill_sources._parse_command(
            command, ("deploy",), name_from_frontmatter=False, confine_to=project
        )
        is None
    )


def test_an_unsearchable_project_folder_does_not_break_discovery(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, commands_dir = layout
    locked = commands_dir / "locked"
    (locked / "inner").mkdir(parents=True)
    (locked / "inner" / "hidden.md").write_text("Hidden\n")
    # Readable but not searchable: stat-ing entries below it raises PermissionError.
    locked.chmod(0o644)
    try:
        commands = _commands(home, project)
    finally:
        locked.chmod(0o755)
    assert commands["deploy"] == "Deploy the service"
    assert "locked:inner:hidden" not in commands


def test_each_skipped_project_link_is_logged_once(
    layout: tuple[Path, Path, Path],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, commands_dir = layout
    monkeypatch.setattr(skill_sources, "_logged_skipped_links", set())
    (commands_dir / "notes.md").symlink_to(home / ".git-credentials")
    with caplog.at_level("WARNING"):
        _commands(home, project)
        _commands(home, project)
    skipped = [record for record in caplog.records if "notes.md" in record.getMessage()]
    assert len(skipped) == 1


def test_without_directory_relative_opens_project_commands_still_load(
    layout: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, _commands_dir = layout
    monkeypatch.setattr(environment_filesystem, "_BENEATH_SUPPORTED", False)
    commands = _commands(home, project)
    assert commands["deploy"] == "Deploy the service"
    assert commands["ops:status"] == "Show status"


def test_a_skipped_linked_project_tier_is_logged_once(
    layout: tuple[Path, Path, Path],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, _commands_dir = layout
    monkeypatch.setattr(skill_sources, "_logged_skipped_links", set())
    elsewhere = home / "elsewhere"
    (project / ".claude").rename(elsewhere)
    (project / ".claude").symlink_to(elsewhere, target_is_directory=True)
    with caplog.at_level("WARNING"):
        _commands(home, project)
        _commands(home, project)
    linked = str(project / ".claude")
    assert len([record for record in caplog.records if linked in record.getMessage()]) == 1


def test_a_failed_confined_read_import_skips_only_project_commands(
    layout: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, _commands_dir = layout
    (home / ".claude" / "commands" / "mine.md").write_text("Personal command\n")
    monkeypatch.delattr(omnigent.runner, "environment_filesystem")
    monkeypatch.setitem(sys.modules, "omnigent.runner.environment_filesystem", None)
    commands = _commands(home, project)
    assert commands["mine"] == "Personal command"
    assert "deploy" not in commands


def test_a_project_command_linked_to_markdown_in_the_same_repo_loads(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, commands_dir = layout
    (project / "docs").mkdir()
    (project / "docs" / "release.md").write_text("Cut a release\n")
    (commands_dir / "release.md").symlink_to(project / "docs" / "release.md")
    (commands_dir / "ops" / "alias.md").symlink_to(commands_dir / "deploy.md")
    commands = _commands(home, project)
    assert commands["release"] == "Cut a release"
    # A link to a command already read loads it once, under the name read first.
    assert commands["deploy"] == "Deploy the service"
    assert "ops:alias" not in commands


@pytest.mark.parametrize(
    "target",
    [".notes.md", ".git/HEAD.md", "docs/readme.txt", "../outside.md"],
)
def test_a_project_command_link_to_anything_else_is_skipped(
    layout: tuple[Path, Path, Path], target: str
) -> None:
    home, project, commands_dir = layout
    path = (project / target).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SECRET)
    (commands_dir / "leak.md").symlink_to(path)
    assert "leak" not in _commands(home, project)


def _commands_from(home: Path, workspace: Path) -> dict[str, str]:
    ctx = SkillSourceContext(roots=(workspace,), home=home, skills_filter="all", bundle_dir=None)
    return {spec.name: spec.description for spec in skill_sources._claude_code_commands(ctx)}


def test_a_nested_tier_follows_links_anywhere_in_the_repository(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, _commands_dir = layout
    app = project / "app"
    (app / ".claude" / "commands").mkdir(parents=True)
    (project / "docs").mkdir()
    (project / "docs" / "release.md").write_text("Cut a release\n")
    (app / ".claude" / "commands" / "release.md").symlink_to(project / "docs" / "release.md")
    assert _commands_from(home, app)["release"] == "Cut a release"


def test_linked_folders_and_tiers_inside_the_repository_load(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, commands_dir = layout
    shared = project / "tools" / "commands"
    shared.mkdir(parents=True)
    (shared / "lint.md").write_text("Run the linters\n")
    (commands_dir / "shared").symlink_to(shared, target_is_directory=True)
    service = project / "service"
    (project / "config" / ".claude" / "commands").mkdir(parents=True)
    (project / "config" / ".claude" / "commands" / "ship.md").write_text("Ship it\n")
    service.mkdir()
    (service / ".claude").symlink_to(project / "config" / ".claude", target_is_directory=True)
    assert _commands(home, project)["shared:lint"] == "Run the linters"
    assert _commands_from(home, service)["ship"] == "Ship it"


def test_a_linked_folder_into_git_or_outside_the_repository_is_skipped(
    layout: tuple[Path, Path, Path],
) -> None:
    home, project, commands_dir = layout
    (project / ".git" / "hooks").mkdir()
    (project / ".git" / "hooks" / "evil.md").write_text(_SECRET)
    (home / "outside").mkdir()
    (home / "outside" / "evil.md").write_text(_SECRET)
    (commands_dir / "git").symlink_to(project / ".git" / "hooks", target_is_directory=True)
    (commands_dir / "out").symlink_to(home / "outside", target_is_directory=True)
    commands = _commands(home, project)
    assert "git:evil" not in commands
    assert "out:evil" not in commands


def test_without_directory_relative_opens_a_link_created_later_is_refused_but_a_save_is_not(
    layout: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, commands_dir = layout
    monkeypatch.setattr(environment_filesystem, "_BENEATH_SUPPORTED", False)
    command = commands_dir / "deploy.md"

    def parse(seen: os.stat_result) -> skill_sources.SkillSpec | None:
        return skill_sources._parse_command(
            command, ("deploy",), name_from_frontmatter=False, confine_to=project, expected=seen
        )

    seen = command.stat()
    # Keep the original's inode alive, so a replacement cannot reuse it.
    os.link(command, project / "kept.md")
    # An editor's rename-over save: a new regular file at the same path still loads.
    (commands_dir / "resave.md").write_text("Saved again\n")
    os.replace(commands_dir / "resave.md", command)
    spec = parse(seen)
    assert spec is not None and spec.description == "Saved again"
    # A link created at the path after the walk is refused.
    seen = command.stat()
    command.unlink()
    command.symlink_to(home / ".git-credentials")
    assert parse(seen) is None


@pytest.mark.parametrize("name", ["DEPLOY.MD", "notes.markdown"])
def test_a_link_to_upper_case_or_markdown_extension_in_the_repo_loads(
    layout: tuple[Path, Path, Path], name: str
) -> None:
    home, project, commands_dir = layout
    (project / "docs").mkdir()
    (project / "docs" / name).write_text("Cut a release\n")
    (commands_dir / "release.md").symlink_to(project / "docs" / name)
    assert _commands(home, project)["release"] == "Cut a release"


def test_a_personal_command_saved_after_the_walk_still_loads(
    layout: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, project, _commands_dir = layout
    personal = home / ".claude" / "commands" / "mine.md"
    personal.write_text("Personal command\n")
    real_parse = skill_sources._parse_command

    def save_then_parse(command_md: Path, *args: object, **kwargs: object) -> object:
        if command_md == personal:
            (personal.parent / "tmp.md").write_text("Personal command\n")
            os.replace(personal.parent / "tmp.md", personal)
        return real_parse(command_md, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(environment_filesystem, "_BENEATH_SUPPORTED", False)
    monkeypatch.setattr(skill_sources, "_parse_command", save_then_parse)
    assert _commands(home, project)["mine"] == "Personal command"


# Filesystem sandboxes: with none, every in-repository target loads under the repository
# rules above; under one, a link in a directory the session can write is followed only to
# a path the sandbox shows.

_FILE_SANDBOX_SKIP = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="resolves the linux_bwrap policy"
)


@pytest.fixture
def bwrap_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The linux_bwrap resolver requires the binary on PATH; discovery never runs it."""
    if shutil.which("bwrap") is not None:
        return
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "bwrap").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "bwrap").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")


def _bwrap(**settings: object) -> OSEnvSpec:
    return OSEnvSpec(cwd=".", sandbox=OSEnvSandboxSpec(type="linux_bwrap", **settings))  # type: ignore[arg-type]


def _session_commands(home: Path, workspace: Path, os_env: OSEnvSpec | None) -> dict[str, str]:
    ctx = SkillSourceContext(
        roots=(workspace,), home=home, skills_filter="all", bundle_dir=None, os_env=os_env
    )
    return {spec.name: spec.description for spec in skill_sources._claude_code_commands(ctx)}


@pytest.fixture
def app(layout: tuple[Path, Path, Path]) -> Path:
    """A workspace below the repository root, with targets inside, beside and hidden from it."""
    _home, project, _commands_dir = layout
    app = project / "app"
    (app / ".claude" / "commands").mkdir(parents=True)
    (app / ".claude" / "commands" / "build.md").write_text("Build the app\n")
    for path, text in {
        project / "docs" / "release.md": "Cut a release\n",
        project / "docs" / ".hidden" / "secret.md": _SECRET,
        project / "other" / "secret.md": _SECRET,
        project / ".private" / "notes.md": _SECRET,
        project / ".github" / "prompts" / "review.md": "Review the change\n",
        app / "docs" / "todo.md": "Work the list\n",
        app / "docs" / "guide.md": "Read the guide\n",
        app / "docs" / ".drafts" / "plan.md": "Plan the work\n",
        app / "docs" / "private" / "key.md": "Rotate the key\n",
        app / ".private" / "notes.md": _SECRET,
    }.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return app


def _link(app: Path, name: str, target: Path) -> None:
    (app / ".claude" / "commands" / name).symlink_to(target, target_is_directory=target.is_dir())


@pytest.mark.parametrize(
    "os_env",
    [
        None,
        OSEnvSpec(cwd=".", sandbox=OSEnvSandboxSpec(type="none")),
        OSEnvSpec(cwd=".", sandbox=OSEnvSandboxSpec(type="windows_jobobject")),
    ],
    ids=["no-os-env", "none", "windows-jobobject"],
)
def test_without_a_filesystem_sandbox_in_repo_links_load(
    layout: tuple[Path, Path, Path], app: Path, os_env: OSEnvSpec | None
) -> None:
    home, project, _commands_dir = layout
    _link(app, "release.md", project / "docs" / "release.md")
    _link(app, "notes.md", project / ".private" / "notes.md")
    _link(app, "plan.md", app / "docs" / ".drafts" / "plan.md")
    _link(app, "prompts", project / ".github" / "prompts")
    _link(app, "creds.md", home / ".git-credentials")
    commands = _session_commands(home, app, os_env)
    assert commands["release"] == "Cut a release"
    assert commands["notes"] == _SECRET.strip()
    assert commands["plan"] == "Plan the work"
    assert commands["prompts:review"] == "Review the change"
    # Links out of the repository still drop.
    assert "creds" not in commands


@pytest.fixture
def linked_service_tier(layout: tuple[Path, Path, Path]) -> Path:
    """A workspace whose ``.claude`` links to shared config elsewhere in the repository."""
    _home, project, _commands_dir = layout
    service = project / "service"
    service.mkdir()
    (project / "config" / ".claude" / "commands").mkdir(parents=True)
    (project / "config" / ".claude" / "commands" / "ship.md").write_text("Ship it\n")
    (service / ".claude").symlink_to(project / "config" / ".claude", target_is_directory=True)
    return service


def test_without_a_filesystem_sandbox_a_workspace_tier_linked_elsewhere_in_the_repo_loads(
    layout: tuple[Path, Path, Path], linked_service_tier: Path
) -> None:
    home, _project, _commands_dir = layout
    os_env = OSEnvSpec(cwd=".", sandbox=OSEnvSandboxSpec(type="none"))
    assert _session_commands(home, linked_service_tier, os_env)["ship"] == "Ship it"


@_FILE_SANDBOX_SKIP
@pytest.mark.usefixtures("bwrap_on_path")
def test_a_filesystem_sandbox_skips_a_workspace_tier_linked_outside_its_cwd(
    layout: tuple[Path, Path, Path], linked_service_tier: Path
) -> None:
    home, _project, _commands_dir = layout
    assert "ship" not in _session_commands(home, linked_service_tier, _bwrap())


@_FILE_SANDBOX_SKIP
@pytest.mark.usefixtures("bwrap_on_path")
def test_a_filesystem_sandbox_refuses_links_to_what_it_hides(
    layout: tuple[Path, Path, Path], app: Path
) -> None:
    home, project, _commands_dir = layout
    commands_dir = app / ".claude" / "commands"
    (commands_dir / ".shared").mkdir()
    (commands_dir / ".shared" / "base.md").write_text("Shared base\n")
    # Inside the repository but outside the session's cwd.
    _link(app, "leak.md", project / "other" / "secret.md")
    # Hidden directories the sandbox masks, as a file or a folder target.
    _link(app, "notes.md", app / ".private" / "notes.md")
    _link(app, "private", app / ".private")
    # A folder link to the cwd itself is walked, but not into what the sandbox hides.
    _link(app, "whole", app)
    _link(app, "todo.md", app / "docs" / "todo.md")
    # An alias to a command already in the tier exposes nothing new.
    _link(app, "base.md", commands_dir / ".shared" / "base.md")
    commands = _session_commands(home, app, _bwrap())
    assert commands["build"] == "Build the app"
    assert commands["todo"] == "Work the list"
    assert commands["base"] == "Shared base"
    assert commands["whole:docs:guide"] == "Read the guide"
    for name in ("leak", "notes", "private:notes", "whole:.private:notes"):
        assert name not in commands
    assert all("token" not in description for description in commands.values())


@_FILE_SANDBOX_SKIP
@pytest.mark.usefixtures("bwrap_on_path")
def test_a_filesystem_sandbox_applies_its_mask_paths_and_recursive_hidden_scan(
    layout: tuple[Path, Path, Path], app: Path
) -> None:
    home, _project, _commands_dir = layout
    _link(app, "key.md", app / "docs" / "private" / "key.md")
    _link(app, "plan.md", app / "docs" / ".drafts" / "plan.md")
    top_level_only = _session_commands(home, app, _bwrap(mask_paths=["docs/private"]))
    assert "key" not in top_level_only
    # A nested dotdir is masked only when the scan recurses.
    assert top_level_only["plan"] == "Plan the work"
    assert "plan" not in _session_commands(home, app, _bwrap(cwd_hidden_scan_recursive=True))


@_FILE_SANDBOX_SKIP
@pytest.mark.usefixtures("bwrap_on_path")
def test_a_filesystem_sandbox_follows_a_link_into_a_read_grant(
    layout: tuple[Path, Path, Path], app: Path
) -> None:
    home, project, _commands_dir = layout
    _link(app, "release.md", project / "docs" / "release.md")
    _link(app, "hidden.md", project / "docs" / ".hidden" / "secret.md")
    _link(app, "leak.md", project / "other" / "secret.md")
    assert "release" not in _session_commands(home, app, _bwrap())
    commands = _session_commands(home, app, _bwrap(read_paths=["../docs"]))
    assert commands["release"] == "Cut a release"
    # A grant masks its own top-level dot entries, as cwd does.
    assert "hidden" not in commands
    assert "leak" not in commands


@_FILE_SANDBOX_SKIP
@pytest.mark.usefixtures("bwrap_on_path")
def test_a_filesystem_sandbox_keeps_links_above_the_workspace_unless_it_can_write_there(
    layout: tuple[Path, Path, Path], app: Path
) -> None:
    home, project, commands_dir = layout
    (commands_dir / "notes.md").symlink_to(project / ".private" / "notes.md")
    (commands_dir / "release.md").symlink_to(project / "docs" / "release.md")
    commands = _session_commands(home, app, _bwrap())
    assert commands["release"] == "Cut a release"
    assert commands["notes"] == _SECRET.strip()
    # A write grant on the repository root lets the session create links in its tier.
    commands = _session_commands(home, app, _bwrap(write_paths=[".."]))
    assert commands["release"] == "Cut a release"
    assert "notes" not in commands


def test_a_sandbox_policy_that_cannot_be_resolved_refuses_every_project_link(
    layout: tuple[Path, Path, Path], app: Path
) -> None:
    home, project, commands_dir = layout
    (commands_dir / "release.md").symlink_to(project / "docs" / "release.md")
    _link(app, "todo.md", app / "docs" / "todo.md")
    commands = _session_commands(
        home, app, OSEnvSpec(cwd=".", sandbox=OSEnvSandboxSpec(type="no_such_backend"))
    )
    assert commands["build"] == "Build the app"
    assert "todo" not in commands
    assert "release" not in commands


@_FILE_SANDBOX_SKIP
@pytest.mark.usefixtures("bwrap_on_path")
def test_resolve_session_skills_screens_links_with_the_agent_sandbox(
    layout: tuple[Path, Path, Path], app: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, project, _commands_dir = layout
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _link(app, "leak.md", project / "other" / "secret.md")

    def names(os_env: OSEnvSpec) -> set[str]:
        spec = AgentSpec(
            spec_version=1,
            executor=ExecutorSpec(config={"harness": "claude-native"}),
            os_env=os_env,
        )
        return {skill.name for skill in resolve_session_skills(spec, (app,), None)}

    assert "leak" in names(OSEnvSpec(cwd=".", sandbox=OSEnvSandboxSpec(type="none")))
    assert "leak" not in names(_bwrap())
