"""The ``space`` framework skill: what the short sys_space_* descriptions point agents to."""

from __future__ import annotations

import json
import re
from pathlib import Path

from omnigent.automations_availability import without_space_tools
from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR, framework_skills
from omnigent.spec.types import AgentSpec, ToolGroupsConfig
from omnigent.tools.builtins.spaces import SPACE_TOOL_NAMES, SPACE_TOOLS

SKILL_DIR = FRAMEWORK_SKILLS_DIR / "space"
SKILL = SKILL_DIR / "SKILL.md"
SDK_REFERENCE = SKILL_DIR / "references" / "sdk.md"
EXAMPLE_PAGE = SKILL_DIR / "references" / "example-page.html"
REPO_ROOT = Path(__file__).resolve().parents[2]
SDK_TYPES = REPO_ROOT / "web" / "src" / "spaces" / "sdk" / "omnigentSdkTypes.ts"


def _skills(spec: AgentSpec, *, workflows: bool) -> set[str]:
    return {skill.name for skill in framework_skills(spec, workflows_enabled=workflows)}


def test_the_skill_comes_with_the_space_tool_group_not_with_workflows() -> None:
    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(journal=False, memory=False))
    assert _skills(spec, workflows=False) == {"space"}
    assert _skills(
        AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(memory=False)), workflows=True
    ) == {
        "space",
        "workflow",
        "save-workflow",
    }
    assert "space" not in _skills(without_space_tools(spec), workflows=True)
    [skill] = [s for s in framework_skills(spec, workflows_enabled=False) if s.name == "space"]
    # Agent-facing: it never shows in the composer's slash menu.
    assert skill.user_invocable is False
    assert "Space action" in skill.description


def _skill_text() -> str:
    """SKILL.md and every file it points to, so a name counts wherever the guidance lives."""
    return "\n".join(path.read_text() for path in sorted(SKILL_DIR.rglob("*")) if path.is_file())


def test_the_skill_names_only_tools_that_exist_and_the_exact_watch_signatures() -> None:
    text = _skill_text()
    named = set(re.findall(r"sys_space_[a-z_]+", text))
    assert named <= SPACE_TOOL_NAMES, named - SPACE_TOOL_NAMES
    assert {"sys_space_describe", "sys_space_action_update", "sys_space_records"} <= named
    # The listener comes first, the action IDs go in options, and snapshots list items.
    assert "{ actionIds: [actionId] }" in EXAMPLE_PAGE.read_text()
    assert "snapshot.items.find((item) => item.id === actionId)" in EXAMPLE_PAGE.read_text()
    assert "watch: OmnigentWatch;" in SDK_REFERENCE.read_text()


def test_every_reference_the_skill_names_exists() -> None:
    named = set(re.findall(r"references/[A-Za-z0-9_.-]+", SKILL.read_text()))
    assert named == {
        "references/sdk.md",
        "references/revisions.md",
        "references/example-page.html",
    }
    for name in named:
        assert (SKILL_DIR / name).is_file(), name


def test_the_example_page_follows_recent_actions_on_load() -> None:
    script = EXAMPLE_PAGE.read_text()
    watches = [
        script[start : start + 400]
        for start in [m.start() for m in re.finditer(r"client\.agent\.watch\(", script)]
    ]
    # One watch runs on load without actionIds, so a reloaded page shows the last outcome.
    assert any("actionIds" not in window for window in watches), watches
    assert script.index("client.agent.watch(") < script.index("client.agent.request(")


def test_the_skill_stays_a_short_first_build_guide() -> None:
    # The SDK reference and revision declarations load on demand, not with every space turn.
    assert len(SKILL.read_bytes()) < 12_000


def test_the_tool_schemas_stay_small_and_point_to_the_skill() -> None:
    schemas = {tool.name(): tool().get_schema() for tool in SPACE_TOOLS}
    # Every turn carries these; the how-to belongs in the skill.
    assert sum(len(json.dumps(schema)) for schema in schemas.values()) < 7500
    for name in (
        "sys_space_create",
        "sys_space_revision_create",
        "sys_space_publish",
        "sys_space_action_update",
        "sys_space_records",
    ):
        assert "Load the space skill" in schemas[name]["function"]["description"], name


# -- SDK reference parity with web/src/spaces/sdk/omnigentSdkTypes.ts ---------------------------

_DECLARATION = re.compile(r"^(export )?(interface|type) (\w+)", re.MULTILINE)


def _without_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"^\s*//.*$", "", text, flags=re.MULTILINE)


def _norm(text: str) -> str:
    """Whitespace and trailing separators removed, so a wrapped signature compares equal."""
    text = re.sub(r"^export\s+", "", text.strip())
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"[,;](?=[)}\]])", "", text)
    return text.rstrip(";,")


def _split_members(body: str) -> list[str]:
    """Split an interface body or a type's value at its top-level semicolons."""
    members, depth, current = [], 0, []
    for char in body:
        if char in "([{":
            depth += 1
        elif char in ")]}":
            depth -= 1
        if char == ";" and depth == 0:
            members.append("".join(current))
            current = []
        else:
            current.append(char)
    if "".join(current).strip():
        members.append("".join(current))
    return [member for member in members if member.strip()]


def _declarations(source: str) -> dict[str, dict]:
    """Each top-level interface or type alias: its header, and its members or value."""
    clean = _without_comments(source)
    found: dict[str, dict] = {}
    for match in _DECLARATION.finditer(clean):
        kind, name = match.group(2), match.group(3)
        if kind == "interface":
            open_brace = clean.index("{", match.end())
            header = clean[match.start() : open_brace]
            depth, index = 0, open_brace
            while True:
                if clean[index] == "{":
                    depth += 1
                elif clean[index] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                index += 1
            body = clean[open_brace + 1 : index]
            members = [_member(text) for text in _split_members(body)]
        else:
            equals = clean.index("=", match.end())
            end = clean.index(";", equals)
            header = clean[match.start() : equals]
            members = [("value", _norm(clean[equals + 1 : end]))]
        found[name] = {
            "exported": match.group(1) is not None,
            "kind": kind,
            "header": _norm(header),
            "members": members,
        }
    return found


def _member(text: str) -> tuple[str, str]:
    """A member's name (or its whole text, for a call signature) and its normalized text."""
    name = re.match(r"\s*(?:readonly\s+)?([A-Za-z_]\w*)\??\s*[:(<]", text)
    return (name.group(1) if name else "()", _norm(text))


def test_the_sdk_reference_matches_the_sdk_types_exactly() -> None:
    types = _declarations(SDK_TYPES.read_text())
    reference_blocks = re.findall(r"```ts\n(.*?)```", SDK_REFERENCE.read_text(), flags=re.DOTALL)
    documented: dict[str, dict] = {}
    for block in reference_blocks:
        for name, declaration in _declarations(block).items():
            assert name not in documented, f"{name} is documented twice"
            documented[name] = declaration

    exported = {name for name, declaration in types.items() if declaration["exported"]}
    assert exported <= set(documented), f"not documented: {sorted(exported - set(documented))}"
    extra = sorted(set(documented) - set(types))
    assert not extra, f"not in SDK types: {extra}"
    for name, declaration in documented.items():
        expected = types[name]
        assert declaration["kind"] == expected["kind"], name
        assert declaration["header"] == expected["header"], f"{name}: header differs"
        assert sorted(declaration["members"]) == sorted(expected["members"]), (
            f"{name}: members differ; documented {sorted(declaration['members'])}, "
            f"SDK types {sorted(expected['members'])}"
        )
