"""Tests for ``build-omnigent`` skill injection into native agent bundles.

The injector resolved its source path by counting ``.parent``s off its own
module file. Moving the module one package deeper left the count stale, so
the source directory did not exist and the ``not source.is_dir()`` guard
returned on every call — silently injecting nothing for every
``omnigent claude`` / ``omnigent codex`` user.

These tests pin the observable outcome (the skill lands in the bundle and
the Codex consumer resolves it) rather than the path expression, so the
next move of the module fails here instead of in the field.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import omnigent
from omnigent.inner.codex_executor import codex_skill_sources, select_codex_skill_dirs
from omnigent.runner.native.orchestration import (
    _ensure_orchestrator_skills_in_bundle,
)

SKILL_NAME = "build-omnigent"


def test_skill_source_lives_in_the_installed_package() -> None:
    """The canonical source directory ships inside the package."""
    source = Path(omnigent.__file__).resolve().parent / "onboarding" / "agent" / "skills"
    assert (source / SKILL_NAME / "SKILL.md").is_file()


def test_injects_skill_into_empty_bundle(tmp_path: Path) -> None:
    """A bare bundle gets a usable ``skills/build-omnigent`` with content."""
    _ensure_orchestrator_skills_in_bundle(tmp_path, None)

    target = tmp_path / "skills" / SKILL_NAME
    assert target.is_dir(), f"{SKILL_NAME} was not injected into the bundle"
    assert (target / "SKILL.md").is_file(), "injected skill has no readable SKILL.md"


def test_injection_is_idempotent(tmp_path: Path) -> None:
    """Re-running on the same bundle neither raises nor duplicates."""
    _ensure_orchestrator_skills_in_bundle(tmp_path, None)
    _ensure_orchestrator_skills_in_bundle(tmp_path, None)

    assert (tmp_path / "skills" / SKILL_NAME).is_dir()
    assert [p.name for p in (tmp_path / "skills").iterdir()] == [SKILL_NAME]


def test_codex_resolves_the_injected_skill(tmp_path: Path) -> None:
    """The injected skill reaches Codex's real skill-source resolution.

    Guards the downstream half: ``codex_skill_sources`` only returns the
    bundle root when ``<bundle>/skills`` exists, so an injector that links
    nothing drops the skill even though both sides look correct alone.
    """
    _ensure_orchestrator_skills_in_bundle(tmp_path, None)

    sources = codex_skill_sources(tmp_path, tmp_path / "fake-home").linked
    assert sources == [tmp_path / "skills"]
    assert SKILL_NAME in select_codex_skill_dirs("all", sources)


@pytest.mark.parametrize("workflows_enabled", [False, True])
@pytest.mark.parametrize("disabled_by", ["server", "journal", "missing_spec"])
def test_native_workflow_skills_require_server_flag_and_journal_tools(
    tmp_path: Path, workflows_enabled: bool, disabled_by: str
) -> None:
    """Native workflow instructions must agree with the tools advertised by the server."""
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    # Memory is off so that only the workflow skills vary; the memory skill has its own test.
    with_journal, without = tmp_path / "with", tmp_path / "without"
    # Without the space and memory tools, so only the workflow skills depend on these settings.
    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(spaces=False, memory=False))
    _ensure_orchestrator_skills_in_bundle(with_journal, spec, workflows_enabled=workflows_enabled)
    _ensure_orchestrator_skills_in_bundle(
        without,
        AgentSpec(
            spec_version=1,
            tool_groups=ToolGroupsConfig(journal=False, spaces=False, memory=False),
        ),
        workflows_enabled=workflows_enabled,
    )

    assert (with_journal / "skills" / "workflow" / "SKILL.md").is_file() is workflows_enabled
    assert (with_journal / "skills" / "save-workflow" / "SKILL.md").is_file() is workflows_enabled
    assert sorted(p.name for p in (with_journal / "skills").iterdir()) == sorted(
        [SKILL_NAME, *(["save-workflow", "workflow"] if workflows_enabled else [])]
    )
    assert [p.name for p in (without / "skills").iterdir()] == [SKILL_NAME]

    disabled_spec = (
        None
        if disabled_by == "missing_spec"
        else AgentSpec(
            spec_version=1,
            tool_groups=ToolGroupsConfig(journal=False, spaces=False, memory=False),
        )
        if disabled_by == "journal"
        else spec
    )
    _ensure_orchestrator_skills_in_bundle(
        with_journal, disabled_spec, workflows_enabled=disabled_by != "server"
    )
    assert [p.name for p in (with_journal / "skills").iterdir()] == [SKILL_NAME]
    user_skill = with_journal / "skills" / "workflow" / "SKILL.md"
    user_skill.parent.mkdir()
    user_skill.write_text("User-authored workflow instructions")
    _ensure_orchestrator_skills_in_bundle(
        with_journal, disabled_spec, workflows_enabled=disabled_by != "server"
    )
    assert user_skill.read_text() == "User-authored workflow instructions"


@pytest.mark.parametrize("workflows_enabled", [False, True])
def test_native_space_skill_follows_the_space_tools(
    tmp_path: Path, workflows_enabled: bool
) -> None:
    """The space skill comes with the space tools, whatever the workflow flag says."""
    from omnigent.automations_availability import without_space_tools
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    with_spaces, without = tmp_path / "with", tmp_path / "without"
    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(journal=False, memory=False))
    _ensure_orchestrator_skills_in_bundle(with_spaces, spec, workflows_enabled=workflows_enabled)
    assert (with_spaces / "skills" / "space" / "SKILL.md").is_file()

    # A server without spaces: the runner turns the tool group off, and a reused bundle
    # loses the link.
    stripped = without_space_tools(spec)
    _ensure_orchestrator_skills_in_bundle(without, stripped, workflows_enabled=workflows_enabled)
    _ensure_orchestrator_skills_in_bundle(
        with_spaces, stripped, workflows_enabled=workflows_enabled
    )
    for bundle in (with_spaces, without):
        assert [p.name for p in (bundle / "skills").iterdir()] == [SKILL_NAME]


@pytest.mark.parametrize("workflows_enabled", [False, True])
@pytest.mark.parametrize("memory_on", [False, True])
def test_native_memory_skill_follows_only_the_memory_tool_group(
    tmp_path: Path, workflows_enabled: bool, memory_on: bool
) -> None:
    """``import-memory`` is linked only when the memory group is on, never by workflows."""
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(journal=False, memory=memory_on))
    _ensure_orchestrator_skills_in_bundle(tmp_path, spec, workflows_enabled=workflows_enabled)

    assert (tmp_path / "skills" / "import-memory" / "SKILL.md").is_file() is memory_on
    assert not (tmp_path / "skills" / "workflow").exists()


@pytest.mark.parametrize("scheduled_tasks_on", [False, True])
@pytest.mark.parametrize("session_triggers_enabled", [False, True])
def test_native_orchestrator_skill_requires_flag_and_scheduled_tasks_group(
    tmp_path: Path, scheduled_tasks_on: bool, session_triggers_enabled: bool
) -> None:
    """``orchestrator`` is linked only when session_triggers and scheduled_tasks are both on."""
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    spec = AgentSpec(
        spec_version=1,
        tool_groups=ToolGroupsConfig(
            journal=False, memory=False, spaces=False, scheduled_tasks=scheduled_tasks_on
        ),
    )
    _ensure_orchestrator_skills_in_bundle(
        tmp_path, spec, session_triggers_enabled=session_triggers_enabled
    )

    want = scheduled_tasks_on and session_triggers_enabled
    assert (tmp_path / "skills" / "orchestrator" / "SKILL.md").is_file() is want
    if want:
        # Turning session_triggers back off removes the stale framework symlink.
        _ensure_orchestrator_skills_in_bundle(tmp_path, spec, session_triggers_enabled=False)
        assert not (tmp_path / "skills" / "orchestrator").exists()


def test_native_setup_project_skill_follows_only_the_session_s_own_offer(tmp_path: Path) -> None:
    """``setup-project`` is linked only while the session's init offers it, e.g. to a Lead."""
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    spec = AgentSpec(
        spec_version=1,
        tool_groups=ToolGroupsConfig(journal=False, memory=False, spaces=False),
    )
    skill = tmp_path / "skills" / "setup-project" / "SKILL.md"
    for offer in (frozenset(), frozenset({"setup-project"}), frozenset()):
        _ensure_orchestrator_skills_in_bundle(tmp_path, spec, session_skills=offer)
        # A later init that no longer offers it removes the framework symlink.
        assert skill.is_file() is bool(offer)


def test_native_delegate_skill_follows_the_spawn_grant(tmp_path: Path) -> None:
    """Claude Code and Codex bundles link ``delegate`` only while ``spawn`` is on."""
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    groups = ToolGroupsConfig(journal=False, memory=False, spaces=False)
    skill = tmp_path / "skills" / "delegate" / "SKILL.md"
    for spawn in (True, False):
        spec = AgentSpec(spec_version=1, spawn=spawn, tool_groups=groups)
        _ensure_orchestrator_skills_in_bundle(tmp_path, spec)
        # A reused bundle loses the link once the agent can no longer create sessions.
        assert skill.is_file() is spawn


def test_a_disabled_orchestrator_skill_leaves_the_persistent_codex_home(tmp_path: Path) -> None:
    """A Codex home kept across launches loses the framework link, not a user's skill."""
    from omnigent.inner.codex_executor import populate_codex_skills_from_bundle
    from omnigent.runner.native.orchestration import _drop_disabled_framework_skill_links
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    spec = AgentSpec(
        spec_version=1,
        tool_groups=ToolGroupsConfig(
            journal=False, memory=False, spaces=False, scheduled_tasks=True
        ),
    )
    bundle, codex_home = tmp_path / "bundle", tmp_path / "codex-home"
    user_skill = tmp_path / "mine" / "orchestrator"
    user_skill.mkdir(parents=True)
    (user_skill / "SKILL.md").write_text("---\nname: orchestrator\n---\nMine.\n")

    def launch(*, enabled: bool) -> None:
        _ensure_orchestrator_skills_in_bundle(bundle, spec, session_triggers_enabled=enabled)
        _drop_disabled_framework_skill_links(bundle, codex_home / "skills")
        populate_codex_skills_from_bundle(codex_home, bundle, "all")

    launch(enabled=True)
    assert (codex_home / "skills" / "orchestrator" / "SKILL.md").is_file()
    # The next launch after the flag turns off no longer offers it.
    launch(enabled=False)
    assert not (codex_home / "skills" / "orchestrator").exists()
    # A skill of the same name the user put there is left alone.
    (codex_home / "skills" / "orchestrator").symlink_to(user_skill)
    launch(enabled=False)
    assert (codex_home / "skills" / "orchestrator").resolve() == user_skill.resolve()
