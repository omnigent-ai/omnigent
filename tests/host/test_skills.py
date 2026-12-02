"""Host catalogs preserve session scope without depending on a runner."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml

from omnigent.host.frames import HostSkillsFrame
from omnigent.host.skills import (
    INCOMPLETE_CATALOG_TTL_SECONDS,
    SKILLS_CACHE_TTL_SECONDS,
    HostSkillDiscovery,
)
from omnigent.memory_availability import MEMORY_HEADER, without_memory_tools
from omnigent.spec import load
from omnigent.spec.skill_sources import resolve_session_skills


def _skill(name: str, *, hidden: bool = False) -> str:
    return (
        f"---\nname: {name}\ndescription: {name} description\n"
        f"user-invocable: {str(not hidden).lower()}\n---\nPrivate instructions\n"
    )


def _bundle(files: dict[str, str], **config: object) -> bytes:
    """A gzipped agent bundle; it leaves out the framework ``workflow`` skill unless asked."""
    config = {
        "spec_version": 1,
        "name": "test-agent",
        "llm": {"model": "test", "connection": {"api_key": "test-key"}},
        "executor": {"config": {"harness": "claude-sdk"}},
        "tool_groups": {"journal": False},
        **config,
    }
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for path, text in {"config.yaml": yaml.safe_dump(config), **files}.items():
            content = text.encode()
            info = tarfile.TarInfo(path)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return output.getvalue()


def _response(bundle: bytes, version: str = "1") -> httpx.Response:
    return httpx.Response(
        200,
        content=bundle,
        headers={
            "X-Agent-Id": "agent",
            "X-Agent-Version": version,
            "X-Agent-Session-Scoped": "true",
        },
        request=httpx.Request("GET", "http://server/bundle"),
    )


def _git_runner(repo: Path):
    """Git plumbing against *repo* with a pinned identity, text in and out."""

    def git(*args: str) -> str:
        return subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.test",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    return git


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)


@pytest.mark.parametrize(
    "skill_filter,expected",
    [("all", ["bundled", "local"]), ("none", ["bundled"]), (["local"], ["bundled", "local"])],
)
def test_session_catalog_matches_invocation_scope(
    tmp_path: Path, skill_filter: object, expected: list[str]
) -> None:
    for name in ("bundled", "hidden", "local"):
        directory = tmp_path / ".claude" / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(_skill(name))
    bundle = _bundle(
        {
            "skills/bundled/SKILL.md": _skill("bundled"),
            "skills/hidden/SKILL.md": _skill("hidden", hidden=True),
        },
        skills=skill_filter,
    )
    fetch = Mock(return_value=_response(bundle))
    discovery = HostSkillDiscovery(fetch)
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    catalog = discovery.discover(frame, tmp_path)
    assert [s["name"] for s in catalog] == expected
    assert all(set(s) == {"name", "description"} for s in catalog)

    runner_bundle = tmp_path / "runner-bundle"
    spec = load(bundle, dest=runner_bundle, expand_env=False)
    # The response carries no memory header, so the host has memory off; so does the runner.
    resolved = resolve_session_skills(
        without_memory_tools(spec), (tmp_path, runner_bundle), runner_bundle
    )
    assert catalog == [{"name": s.name, "description": s.description} for s in resolved]
    assert resolved[0].skill_dir == runner_bundle / "skills" / "bundled"


def test_session_catalog_ends_with_the_framework_workflow_skills(tmp_path: Path) -> None:
    """Agents with the journal tools get ``/workflow`` and ``/save-workflow``; their own wins."""
    plain = _bundle({"skills/bundled/SKILL.md": _skill("bundled")}, tool_groups={})
    own = _bundle({"skills/workflow/SKILL.md": _skill("workflow")}, tool_groups={})
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    discovery = HostSkillDiscovery(lambda _: _response(plain))
    spec = load(plain, dest=tmp_path / "runner-bundle", expand_env=False)
    custom = HostSkillDiscovery(lambda _: _response(own))
    for enabled in (False, True, False):
        current = replace(frame, workflows_enabled=enabled)
        catalog = discovery.discover(current, tmp_path)
        expected = ["bundled", "save-workflow", "workflow"] if enabled else ["bundled"]
        assert [skill["name"] for skill in catalog] == expected
        if enabled:
            assert catalog[1]["description"].startswith(
                "Design, revise, or save a reusable workflow"
            )
            assert catalog[2]["description"].startswith("Run a multi-step workflow")
        resolved = resolve_session_skills(
            without_memory_tools(spec),
            (tmp_path,),
            tmp_path / "runner-bundle",
            workflows_enabled=enabled,
        )
        assert catalog == [{"name": s.name, "description": s.description} for s in resolved]
        overridden = custom.discover(current, tmp_path)
        assert {"name": "workflow", "description": "workflow description"} in overridden
        assert [skill["name"] for skill in overridden].count("workflow") == 1


@pytest.mark.parametrize("memory_header", [None, "0", "1"])
def test_session_catalog_offers_the_memory_skill_only_when_the_server_has_memory(
    tmp_path: Path, memory_header: str | None
) -> None:
    """The session's memory group follows the bundle response's memory header, as in the runner."""
    bundle = _bundle(
        {"skills/bundled/SKILL.md": _skill("bundled")}, tool_groups={"journal": False}
    )
    response = _response(bundle)
    if memory_header is not None:
        response.headers[MEMORY_HEADER] = memory_header
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")

    catalog = HostSkillDiscovery(lambda _: response).discover(frame, tmp_path)

    expected = ["bundled", "import-memory"] if memory_header == "1" else ["bundled"]
    assert [skill["name"] for skill in catalog] == expected


@pytest.mark.parametrize("remove_link", [True, False], ids=["removed", "permission-denied"])
def test_session_catalog_handles_host_skill_symlink_race(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    remove_link: bool,
) -> None:
    skills_dir = Path.home() / ".codex" / "skills"
    local = skills_dir / "local"
    local.mkdir(parents=True)
    (local / "SKILL.md").write_text(_skill("local"))
    installed = tmp_path / "installed"
    installed.mkdir()
    (installed / "SKILL.md").write_text(_skill("changing"))
    changing = skills_dir / "changing"
    changing.symlink_to(installed, target_is_directory=True)
    readlink = os.readlink

    def readlink_during_update(path: str, *, dir_fd: int | None = None) -> str:
        if path == str(changing):
            if not remove_link:
                raise PermissionError("synthetic access denial")
            # The provider already read SKILL.md; resolve has just seen a symlink.
            changing.unlink()
        return readlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "readlink", readlink_during_update)
    bundle = _bundle(
        {"skills/bundled/SKILL.md": _skill("bundled")},
        executor={"config": {"harness": "codex-native"}},
    )
    discovery = HostSkillDiscovery(lambda _: _response(bundle))
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    if not remove_link:
        with pytest.raises(PermissionError, match="synthetic access denial"):
            discovery.discover(frame, tmp_path)
        return

    assert discovery.discover(frame, tmp_path) == [
        {"name": "bundled", "description": "bundled description"},
        {"name": "local", "description": "local description"},
    ]
    assert "Skipping host skill whose directory disappeared during discovery" in caplog.text
    assert str(changing) not in caplog.text


def test_nested_subagent_uses_directory_name_and_own_filter(tmp_path: Path) -> None:
    child_config = yaml.safe_dump(
        {
            "spec_version": 1,
            "name": "display-name",
            "llm": {"model": "test", "connection": {"api_key": "test"}},
            "skills": "none",
            "executor": {"config": {"harness": "claude-sdk"}},
            "tool_groups": {"journal": False},
        }
    )
    bundle = _bundle(
        {
            "skills/parent/SKILL.md": _skill("parent"),
            "agents/level/config.yaml": child_config.replace("display-name", "middle"),
            "agents/level/agents/child-dir/config.yaml": child_config,
            "agents/level/agents/child-dir/skills/child/SKILL.md": _skill("child"),
        }
    )
    discovery = HostSkillDiscovery(lambda _: _response(bundle))
    frame = HostSkillsFrame(
        "request", "session", str(tmp_path), "session", "agent", "1", "display-name"
    )
    assert discovery.discover(frame, tmp_path) == [
        {"name": "child", "description": "child description"}
    ]


@pytest.mark.parametrize(
    "harness,variable,subdir",
    [
        ("claude-native", "CLAUDE_CONFIG_DIR", "skills"),
        ("codex-native", "CODEX_HOME", "skills"),
    ],
)
def test_host_and_runner_discover_the_same_custom_config_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    variable: str,
    subdir: str,
) -> None:
    from omnigent.host.connect import _build_runner_env

    config_dir = tmp_path / "custom-config"
    directory = config_dir / subdir / "custom"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(_skill("custom"))
    monkeypatch.setenv(variable, str(config_dir))
    expected_names = {"custom"}
    tiers = [(".agents", "portable")]
    if harness == "claude-native":
        tiers.append((".claude", "native"))
    for tier, name in tiers:
        skill = tmp_path / tier / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(_skill(name))
        expected_names.add(name)
    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", harness, str(tmp_path))
    host_catalog = discovery.discover(frame, tmp_path)
    env = _build_runner_env(
        {variable: str(config_dir)},
        server_url="http://server",
        runner_id="runner",
        binding_token="token",
        workspace=str(tmp_path),
        parent_pid=1,
    )
    assert env[variable] == str(config_dir)
    monkeypatch.setenv(variable, env[variable])
    bundle = _bundle({}, executor={"config": {"harness": harness}})
    spec = load(bundle, dest=tmp_path / "runner-bundle", expand_env=False)
    resolved = resolve_session_skills(without_memory_tools(spec), (tmp_path,), None)
    assert host_catalog == [{"name": s.name, "description": s.description} for s in resolved]
    assert {s["name"] for s in host_catalog} == expected_names


def test_directory_cache_separates_agent_filters(tmp_path: Path) -> None:
    directory = tmp_path / ".claude" / "skills" / "local"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(_skill("local"))
    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "claude-sdk", str(tmp_path))
    assert discovery.discover(frame, tmp_path)
    assert discovery.discover(replace(frame, skills_filter="none"), tmp_path) == []
    assert discovery.discover(replace(frame, skills_filter=["local"]), tmp_path)


def test_host_cache_expires_and_keys_by_directory_and_agent_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr("omnigent.host.skills.time", SimpleNamespace(monotonic=lambda: now[0]))
    fetch = Mock(side_effect=lambda frame: _response(_bundle({}), frame.agent_version))
    discovery = HostSkillDiscovery(fetch)
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    assert discovery.discover(frame, tmp_path) == []
    discovery.discover(frame, tmp_path)
    assert fetch.call_count == 1
    directory = tmp_path / ".claude/skills/new"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(_skill("new"))
    assert discovery.discover(frame, tmp_path) == []
    now[0] = 61
    assert discovery.discover(frame, tmp_path)[0]["name"] == "new"
    discovery.discover(replace(frame, agent_version="2"), tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    discovery.discover(frame, other)
    assert fetch.call_count == 4


def test_failed_or_changed_bundle_is_not_cached(tmp_path: Path) -> None:
    fetch = Mock(
        side_effect=[
            httpx.ReadTimeout("unavailable"),
            _response(_bundle({}), "2"),
            _response(_bundle({})),
        ]
    )
    discovery = HostSkillDiscovery(fetch)
    frame = HostSkillsFrame("request", "session", str(tmp_path), "session", "agent", "1")
    with pytest.raises(httpx.ReadTimeout):
        discovery.discover(frame, tmp_path)
    with pytest.raises(ValueError, match="agent changed"):
        discovery.discover(frame, tmp_path)
    assert discovery.discover(frame, tmp_path) == []
    assert fetch.call_count == 3


def test_directory_catalog_never_downloads_a_session_bundle(tmp_path: Path) -> None:
    directory = tmp_path / ".claude/skills/local"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(_skill("local"))
    fetch = Mock()
    discovery = HostSkillDiscovery(fetch)
    assert discovery.discover(
        HostSkillsFrame("request", "claude-native", str(tmp_path)), tmp_path
    ) == [{"name": "local", "description": "local description"}]
    fetch.assert_not_called()


@pytest.mark.parametrize("harness", ["codex-native", "claude-native", "claude-sdk", "claude_sdk"])
def test_new_worktree_catalog_uses_its_base_revision(tmp_path: Path, harness: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _git_runner(repo)

    git("init", "-b", "old")
    (repo / "README").write_text("old checkout\n")
    git("add", "README")
    old = git("commit-tree", git("write-tree"), "-m", "old")
    git("update-ref", "refs/heads/old", old)
    skill = repo / ".agents/skills/new-skill/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(_skill("new-skill"))
    native_skill = repo / ".claude/skills/native-skill/SKILL.md"
    native_skill.parent.mkdir(parents=True)
    native_skill.write_text(_skill("native-skill"))
    git("add", ".agents", ".claude")
    new = git("commit-tree", git("write-tree"), "-p", old, "-m", "new")
    git("update-ref", "refs/heads/new-base", new)
    git("rm", "--cached", str(skill.relative_to(repo)))
    skill.unlink()
    git("rm", "--cached", str(native_skill.relative_to(repo)))
    native_skill.unlink()

    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", harness, str(repo))
    old_frame = replace(frame, base_ref="old")
    new_frame = replace(frame, base_ref="new-base")
    assert discovery.discover(old_frame, repo) == []
    expected = {"new-skill"} if harness == "codex-native" else {"new-skill", "native-skill"}
    assert {item["name"] for item in discovery.discover(new_frame, repo)} == expected
    # A moving ref must not reuse the previous revision's catalog.
    git("update-ref", "refs/heads/new-base", old)
    assert discovery.discover(new_frame, repo) == []
    # A ref the host cannot resolve falls back to the checkout with a warning.
    warnings: list[str] = []
    assert discovery.discover(replace(frame, base_ref="--help"), repo, warnings=warnings) == []
    assert warnings == [
        "Base '--help' isn't available locally; skills reflect the current checkout."
    ]
    with pytest.raises(ValueError, match="supports Claude and Codex"):
        discovery.discover(replace(frame, harness="devin-native", base_ref="old"), repo)


@pytest.mark.parametrize(
    "harness,expected,linked",
    [
        ("codex-native", {"review"}, "skill-directory"),
        ("codex-native", {"review"}, "skill-metadata-file"),
        ("claude-native", {"deploy"}, "commands-directory"),
    ],
    ids=["skill-directory-link", "skill-file-link", "commands-directory-link"],
)
def test_new_worktree_catalog_follows_linked_sources(
    tmp_path: Path, harness: str, expected: set[str], linked: str
) -> None:
    """A committed link previews through its repository-internal target."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _git_runner(repo)
    git("init", "-b", "old")
    (repo / "README").write_text("old checkout\n")
    git("add", "README")
    old = git("commit-tree", git("write-tree"), "-m", "old")
    git("update-ref", "refs/heads/old", old)
    if linked == "skill-directory":
        skill = repo / "shared" / "review" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(_skill("review"))
        link = repo / ".agents" / "skills" / "review"
        link.parent.mkdir(parents=True)
        link.symlink_to("../../shared/review")
        git("add", "shared", ".agents")
        strip = ("shared", ".agents")
    elif linked == "skill-metadata-file":
        target = repo / "shared" / "review.md"
        target.parent.mkdir(parents=True)
        target.write_text(_skill("review"))
        skill_dir = repo / ".agents" / "skills" / "review"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").symlink_to("../../../shared/review.md")
        git("add", "shared", ".agents")
        strip = ("shared", ".agents")
    else:
        commands = repo / "shared" / "commands"
        commands.mkdir(parents=True)
        (commands / "deploy.md").write_text("Deploy the service\n")
        (repo / ".claude").mkdir()
        (repo / ".claude" / "commands").symlink_to("../shared/commands")
        git("add", "shared", ".claude")
        strip = ("shared", ".claude")
    new = git("commit-tree", git("write-tree"), "-p", old, "-m", "new")
    git("update-ref", "refs/heads/new-base", new)
    git("rm", "--cached", "-r", *strip)
    for path in strip:
        shutil.rmtree(repo / path)

    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", harness, str(repo))
    assert discovery.discover(replace(frame, base_ref="old"), repo) == []
    assert {
        item["name"] for item in discovery.discover(replace(frame, base_ref="new-base"), repo)
    } == expected


def test_new_worktree_catalog_keeps_ancestor_discovery(tmp_path: Path) -> None:
    """Sources above the repository are revision-independent and survive the preview."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _git_runner(repo)
    git("init", "-b", "old")
    (repo / "README").write_text("old checkout\n")
    git("add", "README")
    old = git("commit-tree", git("write-tree"), "-m", "old")
    git("update-ref", "refs/heads/old", old)
    skill = repo / ".agents" / "skills" / "repo-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(_skill("repo-skill"))
    git("add", ".agents")
    base = git("commit-tree", git("write-tree"), "-p", old, "-m", "base")
    git("update-ref", "refs/heads/new-base", base)
    git("rm", "--cached", str(skill.relative_to(repo)))
    skill.unlink()
    # Live above the repository, so no revision of them can enter the snapshot.
    ancestor = tmp_path / ".claude" / "skills" / "ancestor-skill" / "SKILL.md"
    ancestor.parent.mkdir(parents=True)
    ancestor.write_text(_skill("ancestor-skill"))
    # A hidden ancestor copy must suppress the visible user one, as in a real scan.
    hidden = tmp_path / ".claude" / "skills" / "review" / "SKILL.md"
    hidden.parent.mkdir(parents=True)
    hidden.write_text(_skill("review", hidden=True))
    home_review = tmp_path / "home" / ".claude" / "skills" / "review" / "SKILL.md"
    home_review.parent.mkdir(parents=True)
    home_review.write_text(_skill("review"))
    # Claude scopes commands to the repository, so this one must never load.
    command = tmp_path / ".claude" / "commands" / "ancestor-command.md"
    command.parent.mkdir(parents=True, exist_ok=True)
    command.write_text("Run the ancestor command\n")
    # A checkout of the base revision, as the new worktree will be: a sibling
    # directory whose .git is a worktree pointer file, so command scoping and
    # skill walks see the same sources the real worktree will.
    twin = tmp_path / "real-checkout"
    (twin / ".agents" / "skills" / "repo-skill").mkdir(parents=True)
    (twin / ".agents" / "skills" / "repo-skill" / "SKILL.md").write_text(_skill("repo-skill"))
    (twin / ".git").write_text("gitdir: /nonexistent\n")

    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "claude-native", str(repo))
    names = {
        item["name"] for item in discovery.discover(replace(frame, base_ref="new-base"), repo)
    }
    assert names == {"repo-skill", "ancestor-skill"}
    # The preview must agree with discovery on the equivalent real checkout.
    plain = HostSkillsFrame("request", "claude-native", str(twin))
    assert {item["name"] for item in discovery.discover(plain, twin)} == names


def test_unresolved_base_previews_the_current_checkout(tmp_path: Path) -> None:
    """A base the host cannot resolve yet falls back to the checkout with a warning."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _git_runner(repo)
    git("init", "-b", "old")
    (repo / "README").write_text("old checkout\n")
    git("add", "README")
    old = git("commit-tree", git("write-tree"), "-m", "old")
    git("update-ref", "refs/heads/old", old)
    # The checked-out worktree has an uncommitted skill the menu should still show.
    local = repo / ".agents" / "skills" / "local-skill" / "SKILL.md"
    local.parent.mkdir(parents=True)
    local.write_text(_skill("local-skill"))

    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "codex-native", str(repo))
    for ref in ("mian", "HEAD~99"):
        warnings: list[str] = []
        names = {
            item["name"]
            for item in discovery.discover(replace(frame, base_ref=ref), repo, warnings=warnings)
        }
        assert names == {"local-skill"}
        assert warnings == [
            f"Base '{ref}' isn't available locally; skills reflect the current checkout."
        ]


def test_new_worktree_catalog_skips_unresolvable_link_targets(tmp_path: Path) -> None:
    """Absolute and repository-escaping link targets neither crash nor materialize."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _git_runner(repo)
    git("init", "-b", "old")
    (repo / "README").write_text("old checkout\n")
    git("add", "README")
    old = git("commit-tree", git("write-tree"), "-m", "old")
    git("update-ref", "refs/heads/old", old)
    skills = repo / ".agents" / "skills"
    skills.mkdir(parents=True)
    (skills / "abs").symlink_to("/etc/omnigent-preview-absent")
    # Resolves to the repository root, which is not a materializable target.
    (skills / "all").symlink_to("../..")
    # Climbs out of the repository entirely.
    (skills / "deep").symlink_to("../../..")
    git("add", ".agents")
    new = git("commit-tree", git("write-tree"), "-p", old, "-m", "new")
    git("update-ref", "refs/heads/new-base", new)
    git("rm", "--cached", "-r", ".agents")
    shutil.rmtree(repo / ".agents")

    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "codex-native", str(repo))
    warnings: list[str] = []
    names = {
        item["name"]
        for item in discovery.discover(
            replace(frame, base_ref="new-base"), repo, warnings=warnings
        )
    }
    assert names == set()
    assert len(warnings) == 2


def test_base_preview_works_under_a_symlinked_temp_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """macOS temp directories live behind a symlink; the snapshot checks still hold."""
    real = tmp_path / "real-temp"
    real.mkdir()
    link = tmp_path / "link-temp"
    link.symlink_to(real.name)
    monkeypatch.setattr(tempfile, "tempdir", str(link))
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _git_runner(repo)
    git("init", "-b", "old")
    (repo / "README").write_text("old checkout\n")
    git("add", "README")
    old = git("commit-tree", git("write-tree"), "-m", "old")
    git("update-ref", "refs/heads/old", old)
    skill = repo / ".agents" / "skills" / "plain-skill" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text(_skill("plain-skill"))
    shared = repo / "shared" / "linked" / "SKILL.md"
    shared.parent.mkdir(parents=True)
    shared.write_text(_skill("linked-skill"))
    (repo / ".agents" / "skills" / "linked-skill").symlink_to("../../shared/linked")
    git("add", ".agents", "shared")
    new = git("commit-tree", git("write-tree"), "-p", old, "-m", "new")
    git("update-ref", "refs/heads/new-base", new)
    git("rm", "--cached", "-r", ".agents", "shared")
    shutil.rmtree(repo / ".agents")
    shutil.rmtree(repo / "shared")

    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "codex-native", str(repo))
    names = {
        item["name"] for item in discovery.discover(replace(frame, base_ref="new-base"), repo)
    }
    assert names == {"plain-skill", "linked-skill"}


def test_base_preview_rejects_tree_paths_outside_the_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crafted tree entry cannot write outside the preview snapshot."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    git = _git_runner(repo)
    git("init", "-b", "main")

    def raw_git(*args: str, input_data: bytes) -> bytes:
        return subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, input=input_data
        ).stdout.strip()

    def tree_entry(mode: bytes, name: bytes, object_id: bytes) -> bytes:
        return mode + b" " + name + b"\x00" + bytes.fromhex(object_id.decode())

    def write_tree(content: bytes) -> str:
        return raw_git(
            "hash-object", "-w", "-t", "tree", "--stdin", "--literally", input_data=content
        ).decode()

    blob = raw_git("hash-object", "-w", "--stdin", input_data=b"malicious\n").decode()
    skills_tree = write_tree(tree_entry(b"100644", b"../../../outside/SKILL.md", blob.encode()))
    agents_tree = write_tree(tree_entry(b"040000", b"skills", skills_tree.encode()))
    root = write_tree(tree_entry(b"040000", b".agents", agents_tree.encode()))
    git("update-ref", "refs/heads/bad", git("commit-tree", root, "-m", "bad"))

    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "codex-native", str(repo))
    with pytest.raises(ValueError, match="invalid skill paths"):
        discovery.discover(replace(frame, base_ref="bad"), repo)
    # The snapshot's parent is tmp_path here, so this is the escape target.
    assert not (tmp_path / "outside").exists()


def test_incomplete_codex_catalog_reports_warnings_and_is_cached_only_briefly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr("omnigent.host.skills.time", SimpleNamespace(monotonic=lambda: now[0]))
    codex_home = tmp_path / "home" / ".codex"
    for directory in (codex_home / "skills" / "local", codex_home / "skills" / "later"):
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(_skill(directory.name))
    plugin = codex_home / "plugins" / "cache" / "market" / "toolkit" / "1.0.0"
    (plugin / ".codex-plugin").mkdir(parents=True)
    (plugin / ".codex-plugin" / "plugin.json").write_text(json.dumps({"name": "toolkit"}))
    (plugin / "skills" / "review").mkdir(parents=True)
    (plugin / "skills" / "review" / "SKILL.md").write_text(_skill("review"))
    monkeypatch.setattr("omnigent.inner.codex_executor._find_codex_cli", lambda: "/test/codex")
    cli = Mock(side_effect=subprocess.CalledProcessError(1, "codex", stderr="Error: broken"))
    monkeypatch.setattr("omnigent.spec.codex_plugin_skills.subprocess.run", cli)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.skill_discovery.loaded_codex_skills",
        Mock(side_effect=RuntimeError("Codex skills/list connection failed")),
    )
    discovery = HostSkillDiscovery(lambda _: pytest.fail("No bundle expected"))
    frame = HostSkillsFrame("request", "codex-native", str(tmp_path))

    def names(warnings: list[str]) -> list[str]:
        return [skill["name"] for skill in discovery.discover(frame, tmp_path, warnings=warnings)]

    # Standalone skills survive both failed plugin sources, and the catalog says why.
    warning = (
        "Codex plugin skills unavailable: `codex plugin list` exited 1 and "
        "`codex app-server` could not list skills; see the host log for details."
    )
    assert names(warnings := []) == ["later", "local"]
    assert warnings == [warning]

    # Within its short TTL the incomplete catalog is served from the cache, warning included.
    cli.side_effect = None
    cli.return_value = subprocess.CompletedProcess(
        [],
        0,
        stdout=json.dumps(
            {
                "installed": [
                    {
                        "marketplaceName": "market",
                        "name": "toolkit",
                        "version": "1.0.0",
                        "enabled": True,
                    }
                ]
            }
        ),
    )
    assert names(warnings := []) == ["later", "local"]
    assert warnings == [warning]
    assert cli.call_count == 1

    # Once that expires a retry rescans, and the complete catalog is cached for the full TTL.
    now[0] = INCOMPLETE_CATALOG_TTL_SECONDS + 1
    assert names(warnings := []) == ["later", "local", "toolkit:review"]
    assert warnings == []
    cli.side_effect = OSError("gone")
    now[0] += SKILLS_CACHE_TTL_SECONDS - 1
    assert names(warnings := []) == ["later", "local", "toolkit:review"]
    assert warnings == []
    assert cli.call_count == 2
