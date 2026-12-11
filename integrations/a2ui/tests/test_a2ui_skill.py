"""The ``a2ui`` framework skill, which the sys_a2ui_render description points agents to."""

from __future__ import annotations

import json
import re

from omnigent.automations_availability import without_a2ui_tools
from omnigent.spec.skill_sources import (
    framework_skill_names,
    framework_skills,
)
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent_a2ui.integration import SKILLS_DIR
from omnigent_a2ui.protocol import (
    CATALOG_COMPONENTS,
    CATALOG_ID,
    apply_batch,
    build_component_index,
)
from omnigent_a2ui.tools import A2UI_TOOL_NAMES

SKILL = SKILLS_DIR / "a2ui" / "SKILL.md"


def _skills(spec: AgentSpec) -> set[str]:
    return {skill.name for skill in framework_skills(spec, workflows_enabled=False)}


def test_the_skill_comes_only_with_the_a2ui_tool_group() -> None:
    off = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(memory=False, spaces=False))
    on = AgentSpec(
        spec_version=1, tool_groups=ToolGroupsConfig(memory=False, spaces=False, a2ui=True)
    )

    assert "a2ui" not in _skills(off)
    assert _skills(on) == {"a2ui"}
    assert "a2ui" not in _skills(without_a2ui_tools(on))
    assert "a2ui" in framework_skill_names()
    [skill] = [s for s in framework_skills(on, workflows_enabled=False) if s.name == "a2ui"]
    assert skill.user_invocable is False


def test_the_skill_documents_the_catalog_and_only_real_tools() -> None:
    text = SKILL.read_text()
    assert CATALOG_ID in text
    assert set(re.findall(r"sys_a2ui_[a-z_]+", text)) == A2UI_TOOL_NAMES
    for component in CATALOG_COMPONENTS:
        assert f"`{component}`" in text, component
    assert "openUrl" in text and "still_open" in text and "wait=true" in text


def test_the_skill_examples_are_valid_batches() -> None:
    blocks = [
        json.loads(block) for block in re.findall(r"```json\n(.*?)```", SKILL.read_text(), re.S)
    ]
    assert len(blocks) == 4
    states: dict = {}
    for block in blocks:
        states = apply_batch(block["messages"], states)
        if block.get("wait"):
            [surface_id] = {
                body["surfaceId"]
                for message in block["messages"]
                for key, body in message.items()
                if key != "version"
            }
            assert build_component_index(states[surface_id]).has_reachable_unconditional_button()
