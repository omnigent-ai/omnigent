"""The space skill's local preview: its generated SDK copies extract from the web sources, its
hand-written files ship with the skill, and its stand-in host answers every SDK method."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


# -- The stand-in host, over a MessagePort under Node (no browser) ------------------------------

HARNESS = Path(__file__).resolve().parent / "fake_host_harness.cjs"
SEED = {
    "collections": {"ideas": [{"id": "idea-1", "value": {"title": "A"}}]},
    "actions": {"summarize": {"outcome": "done", "summary": "S", "delayMs": 10}},
    "permissions": {"writeData": True, "writeOwnData": True, "publish": True},
}


def _context(seed: dict) -> dict:
    return {
        "protocol": 1,
        "app": {"id": "preview-app", "name": "Preview"},
        "revisionId": "preview-revision",
        "viewer": {"id": "viewer-preview", "displayName": None},
        "capabilities": ["data.read", "data.write"],
        "permissions": seed["permissions"],
        "colorScheme": "light",
        "preview": False,
        "theme": {"colorScheme": "light", "tokens": {}},
    }


def _run_stand_in(tmp_path: Path, seed: dict, requests: list[dict], failures=None) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is needed to run the stand-in host harness")
    scenario = {
        "scriptsDir": str(SCRIPTS_DIR),
        "contract": _contract(),
        "seed": seed,
        "context": _context(seed),
        "failures": failures or [],
        "requests": requests,
    }
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(scenario))
    completed = subprocess.run(
        [node, str(HARNESS), str(scenario_path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(completed.stdout)


def _create(value: dict, key: str) -> dict:
    return {
        "method": "data.v1.create",
        "params": {"collection": "ideas", "value": value, "operationId": key},
    }


def test_the_stand_in_connects_and_delivers_the_init_context(tmp_path: Path) -> None:
    outcome = _run_stand_in(tmp_path, SEED, [])
    assert outcome["connected"] is True
    assert outcome["init"]["permissions"] == SEED["permissions"]


def test_a_fault_configured_before_mount_hits_the_first_call_after_connect(tmp_path: Path) -> None:
    failures = [{"method": "data.v1.list", "code": "UNAVAILABLE", "count": 1}]
    requests = [{"method": "data.v1.list", "params": {"collection": "ideas", "limit": 10}}] * 2
    first, second = _run_stand_in(tmp_path, SEED, requests, failures)["responses"]
    assert first["error"]["code"] == "UNAVAILABLE"
    assert second["ok"] is True


def test_distinct_idempotency_keys_with_a_shared_prefix_create_distinct_records(
    tmp_path: Path,
) -> None:
    requests = [
        _create({"title": "B"}, "add-idea-1"),
        _create({"title": "C"}, "add-idea-2"),
        _create({"title": "B"}, "add-idea-1"),  # the same key again: a replay, not a new record
        {"method": "data.v1.list", "params": {"collection": "ideas", "limit": 10}},
    ]
    first, second, replay, listing = _run_stand_in(tmp_path, SEED, requests)["responses"]
    assert first["ok"] and second["ok"], (first, second)
    assert first["result"]["id"] != second["result"]["id"]
    assert replay["result"]["id"] == first["result"]["id"]
    assert len(listing["result"]["items"]) == 3


def test_stale_versions_and_missing_records_fail_with_the_sdk_codes(tmp_path: Path) -> None:
    requests = [
        {
            "method": "data.v1.replace",
            "params": {
                "collection": "ideas",
                "id": "idea-1",
                "value": {"title": "X"},
                "ifVersion": "v0",
                "operationId": "r1",
            },
        },
        {
            "method": "data.v1.replace",
            "params": {
                "collection": "ideas",
                "id": "idea-1",
                "value": {"title": "X"},
                "ifVersion": "v1",
                "operationId": "r2",
            },
        },
        {
            "method": "data.v1.replace",
            "params": {
                "collection": "ideas",
                "id": "missing",
                "value": {},
                "ifVersion": "v1",
                "operationId": "r3",
            },
        },
        {"method": "data.v1.get", "params": {"collection": "ideas", "id": "missing"}},
    ]
    stale, fresh, missing, absent = _run_stand_in(tmp_path, SEED, requests)["responses"]
    assert stale["error"]["code"] == "CONFLICT"
    assert fresh["ok"] is True
    assert missing["error"]["code"] == "NOT_FOUND"
    assert absent["ok"] is True and absent["result"] is None


def test_read_only_permissions_refuse_record_writes(tmp_path: Path) -> None:
    read_only_seed = {
        **SEED,
        "permissions": {"writeData": False, "writeOwnData": False, "publish": True},
    }
    (refused,) = _run_stand_in(tmp_path, read_only_seed, [_create({"title": "B"}, "k1")])[
        "responses"
    ]
    assert refused["error"]["code"] == "PERMISSION_DENIED"


def test_every_method_the_sdk_can_call_gets_an_answer(tmp_path: Path) -> None:
    capabilities = _contract()["bootstrapConfig"]["methodCapability"]
    requests = [
        {
            "method": method,
            "params": {
                "collection": "ideas",
                "id": "idea-1",
                "limit": 5,
                "value": {},
                "ifVersion": "v1",
                "operationId": f"cov-{index}",
                "action": "summarize",
            },
        }
        for index, method in enumerate(capabilities)
    ]
    responses = _run_stand_in(tmp_path, SEED, requests)["responses"]
    assert len(responses) == len(capabilities)
    unanswered = [
        item["method"] for item in responses if item.get("error", {}).get("code") == "UNSUPPORTED"
    ]
    assert unanswered == []


def test_a_declared_action_replays_under_the_same_key(tmp_path: Path) -> None:
    request = {
        "method": "agent.v1.request",
        "params": {"action": "summarize", "params": {}, "operationId": "op-1"},
    }
    first, again = _run_stand_in(tmp_path, SEED, [request, request])["responses"]
    assert first["result"]["delivery"] == "sent"
    assert again["result"]["actionId"] == first["result"]["actionId"]
    assert again["result"]["delivery"] == "merged"


# -- Driver logic that needs no browser ----------------------------------------------------------


def test_effective_permissions_fill_defaults_and_withdraw_writes_when_read_only() -> None:
    preview = _load_module("space_preview_under_test", SCRIPTS_DIR / "preview.py")
    defaults = preview.effective_seed({}, read_only=False)["permissions"]
    assert defaults == {"writeData": True, "writeOwnData": True, "publish": False}
    read_only = preview.effective_seed({"permissions": {"publish": True}}, read_only=True)[
        "permissions"
    ]
    assert read_only == {"writeData": False, "writeOwnData": False, "publish": True}


def test_text_expectations_return_the_first_matching_state() -> None:
    preview = _load_module("space_preview_under_test", SCRIPTS_DIR / "preview.py")
    reads = iter(["Pending", "Done"])
    waits: list[int] = []
    text = preview.wait_for_text(lambda: next(reads), waits.append, 5000, 1000, "Pending")
    assert text == "Pending" and waits == []


def test_text_expectations_time_out_with_the_last_text() -> None:
    preview = _load_module("space_preview_under_test", SCRIPTS_DIR / "preview.py")
    reads = iter(["Queued", "Running"])
    text = preview.wait_for_text(lambda: next(reads), lambda _ms: None, 1000, 1000, "Done")
    assert text == "Running"


class _FakeFrame:
    def __init__(self, exists: bool, disabled: bool = False) -> None:
        self.exists = exists
        self.disabled = disabled

    def evaluate(self, script: str, _argument: str) -> bool:
        if "!== null" in script:
            return self.exists
        return self.disabled


def test_enabled_expectations_fail_on_a_missing_control() -> None:
    preview = _load_module("space_preview_under_test", SCRIPTS_DIR / "preview.py")
    step = {"expect_enabled": {"selector": "#absent", "enabled": False}}
    (check,) = preview.run_step(step, 0, None, _FakeFrame(exists=False), {})
    assert check.ok is False and check.detail == "absent"
    (present,) = preview.run_step(step, 0, None, _FakeFrame(exists=True, disabled=True), {})
    assert present.ok is True


def test_the_parent_document_carries_the_app_frame_policy() -> None:
    preview = _load_module("space_preview_under_test", SCRIPTS_DIR / "preview.py")
    assert _contract()["hostContentSecurityPolicy"] == "frame-src 'none'"
    page = preview.host_page("frame-src 'none'")
    assert '<meta http-equiv="Content-Security-Policy" content="frame-src \'none\'">' in page


def test_the_driver_blocks_outbound_requests_and_frame_navigation(tmp_path: Path) -> None:
    """A space that sets its frame's location to a local listener must not reach it, and the run
    must fail. Skipped when no Chromium build is installed for Playwright."""
    hits: list[str] = []

    class Listener(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Listener)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/leak"
        steps = tmp_path / "steps.json"
        steps.write_text(
            json.dumps([{"evaluate": f"() => {{ location.href = '{url}'; return 'sent'; }}"}])
        )
        out = tmp_path / "out"
        completed = subprocess.run(
            [
                sys.executable,
                "-I",
                str(SCRIPTS_DIR / "preview.py"),
                str(SKILL_DIR / "references" / "example-page.html"),
                "--seed",
                str(SCRIPTS_DIR / "example-seed.json"),
                "--steps",
                str(steps),
                "--out",
                str(out),
                "--scheme",
                "light",
                "--width",
                "1440",
            ],
            capture_output=True,
            text=True,
            timeout=300,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(tmp_path),
                "TMPDIR": str(tmp_path),
                "PLAYWRIGHT_BROWSERS_PATH": os.environ.get("PLAYWRIGHT_BROWSERS_PATH", ""),
            },
        )
    finally:
        server.shutdown()
        server.server_close()
    if completed.returncode == 2 and "browser could not start" in completed.stderr:
        pytest.skip("no Chromium build for Playwright in this environment")
    report = json.loads((out / "report.json").read_text())
    failed = " ".join(report["failed_checks"])
    assert completed.returncode == 1
    assert "no outbound requests from the preview" in failed, failed
    assert hits == [], "the listener was reached"
