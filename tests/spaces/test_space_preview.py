"""The space skill's local preview: its generated SDK copies extract from the web sources, its
hand-written files ship with the skill, and its stand-in host answers every SDK method."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

from omnigent.spec.skill_sources import framework_skills
from omnigent.spec.types import AgentSpec, SkillSpec, ToolGroupsConfig
from omnigent.tools.builtins.load_skill import list_skill_resources

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO_ROOT / "omnigent" / "resources" / "skills" / "space"
SCRIPTS_DIR = SKILL_DIR / "scripts"
SPACES_WEB = REPO_ROOT / "web" / "src" / "spaces"
HAND_WRITTEN = {
    "preview.py",
    "preview_assets.py",
    "fake_host.js",
    "palette.json",
    "example-seed.json",
    "example-steps.json",
}
GENERATED = {"sdk_runtime.js", "design_kit.css", "frame_contract.json"}


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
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


def _assets_module() -> ModuleType:
    return _load_module("space_preview_assets_under_test", SCRIPTS_DIR / "preview_assets.py")


def _render() -> dict[str, str]:
    if not SPACES_WEB.is_dir():
        pytest.skip("web/src/spaces is not in this checkout")
    return _assets_module().render_assets(SPACES_WEB)


def _contract() -> dict:
    return json.loads(_render()["frame_contract.json"])


def _space_skill() -> SkillSpec:
    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(journal=False, memory=False))
    [skill] = [item for item in framework_skills(spec) if item.name == "space"]
    return skill


def test_extraction_succeeds_on_the_current_web_sources() -> None:
    # Fails only when the TypeScript stops having the structure the extractor reads.
    assets = _render()
    assert set(assets) == GENERATED
    assert "(function (config)" in assets["sdk_runtime.js"]
    assert ":root {" in assets["design_kit.css"] and "--omni-bg" in assets["design_kit.css"]
    contract = json.loads(assets["frame_contract.json"])
    assert contract["sandbox"] == "allow-scripts"
    assert "connect-src 'none'" in contract["contentSecurityPolicy"]
    bootstrap = contract["bootstrapConfig"]
    assert bootstrap["protocol"] == 1
    assert bootstrap["limits"]["maxMessageBytes"] > 0
    assert "data.v1.get" in bootstrap["methodCapability"]
    assert len(bootstrap["themeTokens"]) > 15


def test_only_hand_written_files_are_committed_to_the_skill() -> None:
    committed = {
        path.name for path in SCRIPTS_DIR.iterdir() if path.is_file() and path.suffix != ".pyc"
    }
    assert committed == HAND_WRITTEN, committed ^ HAND_WRITTEN
    assert not (SKILL_DIR / "preview").exists()


def test_load_skill_lists_every_hand_written_driver_file() -> None:
    # load_skill lists only root files and references/, scripts/, assets/ (load_skill.py).
    listed = set(list_skill_resources(_space_skill()))
    expected = {f"scripts/{name}" for name in HAND_WRITTEN}
    assert expected <= listed, expected - listed
    assert "scripts/preview.py" in listed


def test_package_data_includes_every_skill_file() -> None:
    # Installed runners read the wheel's copy of the skill, so each file must match a pattern.
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    patterns = pyproject["tool"]["setuptools"]["package-data"]["omnigent.resources.skills"]
    skills_root = REPO_ROOT / "omnigent" / "resources" / "skills"
    relative_paths = [
        path.relative_to(skills_root).as_posix()
        for path in SKILL_DIR.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    relative_paths += [f"space/scripts/{name}" for name in GENERATED]
    unpackaged = [
        path
        for path in relative_paths
        if not any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)
    ]
    assert unpackaged == [], unpackaged
    assert "*/scripts/*" in patterns


def test_the_stand_in_host_answers_every_method_the_sdk_can_call() -> None:
    methods = set(_contract()["bootstrapConfig"]["methodCapability"])
    host = (SCRIPTS_DIR / "fake_host.js").read_text()
    unanswered = {method for method in methods if f"'{method}'" not in host}
    assert unanswered == set(), unanswered


def test_the_stand_in_host_takes_the_message_types_from_the_contract() -> None:
    host = (SCRIPTS_DIR / "fake_host.js").read_text()
    assert "types.helloType" in host and "types.connectType" in host
    assert _contract()["bootstrapConfig"]["protocol"] == 1


def test_the_palette_covers_exactly_the_theme_tokens_the_host_sends() -> None:
    names = set(_contract()["bootstrapConfig"]["themeTokens"])
    palette = json.loads((SCRIPTS_DIR / "palette.json").read_text())
    derived = {"--omni-font", "--omni-ui-font-size", "--omni-scheme"}
    for scheme in ("light", "dark"):
        tokens = set(palette[scheme])
        assert tokens <= names, tokens - names
        assert names - tokens - derived == set(), names - tokens - derived


def test_the_example_seed_declares_the_action_and_collection_the_page_uses() -> None:
    seed = json.loads((SCRIPTS_DIR / "example-seed.json").read_text())
    page = (SKILL_DIR / "references" / "example-page.html").read_text()
    steps = json.loads((SCRIPTS_DIR / "example-steps.json").read_text())
    assert set(seed["actions"]) == {"summarize"}
    assert '"summarize"' in page and 'data.collection("ideas")' in page
    assert "ideas" in seed["collections"]
    assert seed["permissions"]["publish"] is True, "actions need Can edit access in the SDK"
    assert steps, "the example steps are not empty"


def test_the_frame_document_matches_the_app_frame_policy() -> None:
    preview = _load_module("space_preview_under_test", SCRIPTS_DIR / "preview.py")
    assets = _render()
    contract = json.loads(assets["frame_contract.json"])
    document = preview.frame_document("<!DOCTYPE html><p>Hi</p>", assets, "nonce-1")
    policy = contract["contentSecurityPolicy"].replace('"', "&quot;")
    assert f'content="{policy}"' in document
    assert document.startswith('<!DOCTYPE html><meta http-equiv="Content-Security-Policy"')
    assert document.endswith("<p>Hi</p>")
    # Only the bootstrap's own closing tag: the config JSON cannot end the script element early.
    assert document.count("</script>") == 1
    assert "nonce-1" in document and "connect-src 'none'" in document


def test_the_driver_module_imports_without_playwright() -> None:
    preview = _load_module("space_preview_under_test", SCRIPTS_DIR / "preview.py")
    assert callable(preview.main)
    assert preview.PREVIEW_DIR == SCRIPTS_DIR


def test_the_reference_gives_the_driver_path_under_scripts() -> None:
    reference = (SKILL_DIR / "references" / "local-preview.md").read_text()
    assert "scripts/preview.py" in reference
    assert "preview/" not in reference
