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
        [SKILL_NAME, "orchestrator", *(["save-workflow", "workflow"] if workflows_enabled else [])]
    )
    assert {p.name for p in (without / "skills").iterdir()} == {SKILL_NAME, "orchestrator"}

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
    expected = {SKILL_NAME} if disabled_spec is None else {SKILL_NAME, "orchestrator"}
    assert {p.name for p in (with_journal / "skills").iterdir()} == expected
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
        assert sorted(p.name for p in (bundle / "skills").iterdir()) == sorted(
            [SKILL_NAME, "orchestrator"]
        )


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


def test_orchestrator_skill_is_available_without_workflows_and_respects_project_tools(tmp_path):
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    _ensure_orchestrator_skills_in_bundle(tmp_path, AgentSpec(spec_version=1))
    skill = (tmp_path / "skills" / "orchestrator" / "SKILL.md").read_text()
    source = Path(omnigent.__file__).resolve().parent / "resources" / "skills" / "orchestrator"
    assert skill == (source / "SKILL.md").read_text()
    assert "explicitly assess **stage fit**" in skill
    assert "Progress alone is not stage fit" in skill
    assert "stage owner" not in skill.replace("-", " ")
    assert "assigned ticket owner" not in skill
    assert "A stage decision never grants approval or resolves `needs-human`" in skill
    assert not (tmp_path / "skills" / "workflow").exists()
    sources = codex_skill_sources(tmp_path, tmp_path / "fake-home").linked
    assert "orchestrator" in select_codex_skill_dirs("all", sources)

    _ensure_orchestrator_skills_in_bundle(
        tmp_path, AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(projects=False))
    )
    assert not (tmp_path / "skills" / "orchestrator").exists()


def test_orchestrator_skill_staffs_workstreams_with_reused_specialist_identities():
    source = Path(omnigent.__file__).resolve().parent / "resources" / "skills" / "orchestrator"
    skill = (source / "SKILL.md").read_text()
    start = skill.index("### Staff each workstream with a specialist")
    section = skill[start : skill.index("\n## ", start)]
    for required in (
        "only when it earns a seat",
        "three or more tickets",
        "use a helper session instead",
        "Keep the team lean",
        "Only after the owner approves, retire it",
        "`sys_project_identity_retire`",
        "never create a persona or a ticket",
        "`sys_project_identity_list`",
        "including after a rollover or a retry",
        "Match by responsibility",
        "`sys_project_identity_create`",
        "repository conventions",
        "`existing: true`",
        "`instructions_differ`",
        "`assignee: <name>`",
        "`sys_project_identity_session`",
        "`sys_session_link_ticket`",
        "planning-only request is a planning assignment",
        "Verify it starts",
        "Don't create a second identity",
        "specialist keeps ownership",
        "file\n  ownership",
        "Resumed sessions",
    ):
        assert required in section, required
    assert "specialist identity first" in skill
