"""The space skill's local preview: its copied SDK and kit match the app, and its stand-in host
answers every method the SDK can call."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import sys
import tomllib
from types import ModuleType

from omnigent.spec.skill_sources import framework_skills
from omnigent.spec.types import AgentSpec, SkillSpec, ToolGroupsConfig
from omnigent.tools.builtins.load_skill import list_skill_resources
from tests.spaces.space_preview_assets import REPO_ROOT, render_assets

PREVIEW_DIR = REPO_ROOT / "omnigent" / "resources" / "skills" / "space" / "scripts"
SKILL_DIR = PREVIEW_DIR.parent
SDK_DIR = REPO_ROOT / "web" / "src" / "spaces" / "sdk"


def _load_preview_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("space_preview", PREVIEW_DIR / "preview.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Keep the skill directory free of __pycache__, which would ship with the skill.
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def test_the_copied_sdk_kit_and_contract_match_the_app_sources() -> None:
    # Regenerate with: python -m tests.spaces.space_preview_assets --write
    for name, expected in render_assets().items():
        assert (PREVIEW_DIR / name).read_text() == expected, name


def test_the_stand_in_host_answers_every_method_the_sdk_can_call() -> None:
    contract = json.loads((PREVIEW_DIR / "frame_contract.json").read_text())
    host = (PREVIEW_DIR / "fake_host.js").read_text()
    methods = set(contract["bootstrapConfig"]["methodCapability"])
    unanswered = {method for method in methods if f"'{method}'" not in host}
    assert unanswered == set(), unanswered


def test_the_stand_in_host_speaks_the_contract_message_types() -> None:
    contract = json.loads((PREVIEW_DIR / "frame_contract.json").read_text())
    host = (PREVIEW_DIR / "fake_host.js").read_text()
    # The host reads the message types from the contract, so none is written out in the file.
    assert "types.helloType" in host and "types.connectType" in host
    assert contract["bootstrapConfig"]["protocol"] == 1


def test_the_palette_covers_exactly_the_theme_tokens_the_host_sends() -> None:
    contract = json.loads((PREVIEW_DIR / "frame_contract.json").read_text())
    names = set(contract["bootstrapConfig"]["themeTokens"])
    palette = json.loads((PREVIEW_DIR / "palette.json").read_text())
    for scheme in ("light", "dark"):
        tokens = set(palette[scheme])
        assert tokens <= names, tokens - names
        derived = {"--omni-font", "--omni-ui-font-size", "--omni-scheme"}
        assert names - tokens - derived == set(), names - tokens - derived


def test_the_example_seed_declares_the_action_and_collection_the_page_uses() -> None:
    seed = json.loads((PREVIEW_DIR / "example-seed.json").read_text())
    page = (SKILL_DIR / "references" / "example-page.html").read_text()
    steps = json.loads((PREVIEW_DIR / "example-steps.json").read_text())
    assert set(seed["actions"]) == {"summarize"}
    assert '"summarize"' in page and 'data.collection("ideas")' in page
    assert "ideas" in seed["collections"]
    assert seed["permissions"]["publish"] is True, "actions need Can edit access in the SDK"
    assert steps, "the example steps are not empty"


def test_the_frame_document_matches_the_app_frame_policy() -> None:
    preview = _load_preview_module()
    contract = json.loads((PREVIEW_DIR / "frame_contract.json").read_text())
    document = preview.frame_document("<!DOCTYPE html><p>Hi</p>", contract, "nonce-1")
    policy = contract["contentSecurityPolicy"].replace('"', "&quot;")
    assert f'content="{policy}"' in document
    assert document.startswith('<!DOCTYPE html><meta http-equiv="Content-Security-Policy"')
    assert document.endswith("<p>Hi</p>")
    # Only the bootstrap's own closing tag: the config JSON cannot end the script element early.
    assert document.count("</script>") == 1
    assert "nonce-1" in document and "connect-src 'none'" in document


def test_the_driver_module_imports_without_playwright() -> None:
    preview = _load_preview_module()
    assert callable(preview.main)
    assert preview.PREVIEW_DIR == PREVIEW_DIR


def _space_skill() -> SkillSpec:
    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(journal=False, memory=False))
    [skill] = [item for item in framework_skills(spec) if item.name == "space"]
    return skill


def test_load_skill_lists_every_driver_file() -> None:
    # load_skill lists only root files and references/, scripts/, assets/ (load_skill.py).
    listed = set(list_skill_resources(_space_skill()))
    shipped = {f"scripts/{path.name}" for path in PREVIEW_DIR.iterdir() if path.is_file()}
    assert shipped <= listed, shipped - listed
    assert "scripts/preview.py" in listed


def test_package_data_includes_every_skill_file() -> None:
    # Installed runners read the wheel's copy of the skill, so each file must match a pattern.
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    patterns = pyproject["tool"]["setuptools"]["package-data"]["omnigent.resources.skills"]
    skills_root = REPO_ROOT / "omnigent" / "resources" / "skills"
    unpackaged = [
        path.relative_to(skills_root).as_posix()
        for path in (skills_root / "space").rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and not any(
            fnmatch.fnmatchcase(path.relative_to(skills_root).as_posix(), pattern)
            for pattern in patterns
        )
    ]
    assert unpackaged == [], unpackaged
    assert "*/scripts/*" in patterns


def test_the_reference_gives_the_driver_path_under_scripts() -> None:
    reference = (SKILL_DIR / "references" / "local-preview.md").read_text()
    assert "scripts/preview.py" in reference
    assert "preview/" not in reference
