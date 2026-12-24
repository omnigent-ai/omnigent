"""The space skill's local preview: generated SDK copies extract from the web sources, the checkout
keeps them out of the tree, and the stand-in host behaves like the SDK's host over a MessagePort.
Packaging and the build are covered in tests/test_setup_space_preview_build.py."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType

import pytest

from omnigent.spec.skill_sources import framework_skills
from omnigent.spec.types import AgentSpec, SkillSpec, ToolGroupsConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = REPO_ROOT / "omnigent" / "resources" / "skills" / "space"
SCRIPTS_DIR = SKILL_DIR / "scripts"
SPACES_WEB = REPO_ROOT / "web" / "src" / "spaces"
HARNESS = Path(__file__).resolve().parent / "fake_host_harness.cjs"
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
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def _preview() -> ModuleType:
    return _load_module("space_preview_under_test", SCRIPTS_DIR / "preview.py")


def _render() -> dict[str, str]:
    if not SPACES_WEB.is_dir():
        pytest.skip("web/src/spaces is not in this checkout")
    assets = _load_module("space_preview_assets_under_test", SCRIPTS_DIR / "preview_assets.py")
    return assets.render_assets(SPACES_WEB)


def _contract() -> dict:
    return json.loads(_render()["frame_contract.json"])


def _space_skill() -> SkillSpec:
    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(journal=False, memory=False))
    [skill] = [item for item in framework_skills(spec) if item.name == "space"]
    return skill


# -- Source and resource contracts -------------------------------------------------------------


def test_extraction_succeeds_on_the_current_web_sources() -> None:
    # Fails only when the TypeScript stops having the structure the extractor reads.
    assets = _render()
    assert set(assets) == GENERATED
    assert "(function (config)" in assets["sdk_runtime.js"]
    assert ":root {" in assets["design_kit.css"] and "--omni-bg" in assets["design_kit.css"]
    contract = json.loads(assets["frame_contract.json"])
    assert contract["sandbox"] == "allow-scripts"
    assert "connect-src 'none'" in contract["contentSecurityPolicy"]
    assert contract["hostContentSecurityPolicy"] == "frame-src 'none'"
    bootstrap = contract["bootstrapConfig"]
    assert bootstrap["protocol"] == 1
    assert bootstrap["limits"]["maxMessageBytes"] > 0
    assert "data.v1.get" in bootstrap["methodCapability"]
    assert len(bootstrap["themeTokens"]) > 15


def test_load_skill_lists_every_hand_written_driver_file() -> None:
    # load_skill lists only root files and references/, scripts/, assets/ (load_skill.py).
    skill = _space_skill()
    from omnigent.tools.builtins.load_skill import list_skill_resources

    listed = set(list_skill_resources(skill))
    expected = {f"scripts/{name}" for name in HAND_WRITTEN}
    assert expected <= listed, expected - listed
    assert "scripts/preview.py" in listed


def test_the_palette_covers_exactly_the_theme_tokens_the_host_sends() -> None:
    names = set(_contract()["bootstrapConfig"]["themeTokens"])
    palette = json.loads((SCRIPTS_DIR / "palette.json").read_text())
    derived = {"--omni-font", "--omni-ui-font-size", "--omni-scheme"}
    for scheme in ("light", "dark"):
        tokens = set(palette[scheme])
        assert tokens <= names, tokens - names
        assert names - tokens - derived == set(), names - tokens - derived


def test_the_frame_document_matches_the_app_frame_policy() -> None:
    preview = _preview()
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
    # The parent document carries the app's navigation restriction, separate from the child CSP.
    assert contract["hostContentSecurityPolicy"] == "frame-src 'none'"
    host = preview.host_page("frame-src 'none'")
    assert '<meta http-equiv="Content-Security-Policy" content="frame-src \'none\'">' in host


def test_the_driver_module_imports_without_playwright() -> None:
    # Run in a process where Playwright cannot be imported, so the check does not depend on
    # what this environment has installed.
    code = (
        "import importlib.util, sys\n"
        "sys.modules['playwright'] = None\n"
        "driver = " + repr(str(SCRIPTS_DIR / "preview.py")) + "\n"
        "spec = importlib.util.spec_from_file_location('driver', driver)\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "assert callable(module.main)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, timeout=60
    )
    assert completed.returncode == 0, completed.stderr


# -- The stand-in host, over a MessagePort under Node (no browser) -------------------------------

SEED = {
    "collections": {"ideas": [{"id": "idea-1", "value": {"title": "A"}}]},
    "actions": {"summarize": {"outcome": "done", "summary": "S", "delayMs": 10}},
    "permissions": {"writeData": True, "writeOwnData": True, "publish": True},
}


def _context(seed: dict) -> dict:
    """The SDK's init context, built by the driver's own ``build_context``."""
    preview = _preview()
    palette = json.loads((SCRIPTS_DIR / "palette.json").read_text())
    palette.pop("_note", None)
    return preview.build_context(preview.effective_seed(seed, read_only=False), "light", palette)


def _run_stand_in(
    tmp_path: Path, seed: dict, requests: list[dict], failures: list[dict] | None = None
) -> dict:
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


def _create(value: dict, key: str, collection: str = "ideas") -> dict:
    return {
        "method": "data.v1.create",
        "params": {"collection": collection, "value": value, "operationId": key},
    }


def _list(collection: str = "ideas", **extra: object) -> dict:
    return {"method": "data.v1.list", "params": {"collection": collection, "limit": 10, **extra}}


def test_a_fault_configured_before_mount_hits_the_first_call_after_connect(tmp_path: Path) -> None:
    failures = [{"method": "data.v1.list", "code": "UNAVAILABLE", "count": 1}]
    outcome = _run_stand_in(tmp_path, SEED, [_list(), _list()], failures)
    assert outcome["connected"] is True
    assert outcome["init"]["permissions"] == SEED["permissions"]
    first, second = outcome["responses"]
    assert first["error"]["code"] == "UNAVAILABLE"
    assert second["ok"] is True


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
    # Every method gets a real answer: a success or an error the host chose, never silence.
    silent = [item["method"] for item in responses if item["answered"] is not True]
    assert silent == []
    assert all("ok" in item for item in responses)
    unsupported = [
        item["method"] for item in responses if item.get("error", {}).get("code") == "UNSUPPORTED"
    ]
    assert unsupported == []


# -- Driver logic that needs no browser ----------------------------------------------------------


def test_distinct_idempotency_keys_with_a_shared_prefix_create_distinct_records(
    tmp_path: Path,
) -> None:
    requests = [
        _create({"title": "B"}, "add-idea-1"),
        _create({"title": "C"}, "add-idea-2"),
        _create({"title": "B"}, "add-idea-1"),  # the same request again: a replay, not a record
        _create({"title": "B"}, "add-idea-1", collection="other"),  # same key, other collection
        # Object keys in another order, at every depth, are the same request: a replay.
        _create({"title": "N", "meta": {"a": 1, "b": {"x": 1, "y": 2}}}, "nested-1"),
        _create({"meta": {"b": {"y": 2, "x": 1}, "a": 1}, "title": "N"}, "nested-1"),
        # A genuinely changed nested value under the same key is a conflict.
        _create({"title": "N", "meta": {"a": 1, "b": {"x": 1, "y": 3}}}, "nested-1"),
        _list(limit=10),
        _list(collection="other", limit=10),
    ]
    (
        first,
        second,
        replay,
        cross,
        nested,
        reordered,
        changed,
        listing,
        other,
    ) = _run_stand_in(tmp_path, SEED, requests)["responses"]
    assert first["ok"] and second["ok"], (first, second)
    assert first["result"]["id"] != second["result"]["id"]
    assert replay["result"]["id"] == first["result"]["id"]
    # The server ties a receipt to its request: the same key in another collection is a conflict.
    assert cross["error"]["code"] == "CONFLICT"
    assert nested["ok"] is True
    assert reordered["ok"] is True and reordered["result"]["id"] == nested["result"]["id"]
    assert changed["error"]["code"] == "CONFLICT"
    assert len(listing["result"]["items"]) == 4
    assert other["result"]["items"] == []


def test_an_applied_but_lost_create_is_not_duplicated_by_a_same_key_retry(tmp_path: Path) -> None:
    failures = [
        {"method": "data.v1.create", "code": "UNAVAILABLE", "count": 1, "appliedButLost": True}
    ]
    lost, retry, listing = _run_stand_in(
        tmp_path,
        SEED,
        [_create({"title": "B"}, "k1"), _create({"title": "B"}, "k1"), _list()],
        failures,
    )["responses"]
    assert lost["error"]["code"] == "UNAVAILABLE" and lost["error"]["mayHaveApplied"] is True
    assert retry["ok"] is True
    assert [item["value"]["title"] for item in listing["result"]["items"]] == ["A", "B"]


def test_prototype_colliding_keys_succeed_and_are_stored(tmp_path: Path) -> None:
    # "constructor" and "valueOf" are valid SDK keys (alphanumeric first) and inherited names.
    requests = [
        _create({"title": "one"}, "constructor", collection="constructor"),
        _create({"title": "two"}, "valueOf", collection="constructor"),
        {
            "method": "agent.v1.request",
            "params": {"action": "constructor", "params": {}, "operationId": "toString"},
        },
    ]
    outcome = _run_stand_in(tmp_path, SEED, requests)
    first, second, undeclared = outcome["responses"]
    assert first["ok"] and second["ok"], (first, second)
    assert undeclared["error"]["code"] == "INVALID_ARGUMENT"
    assert [record["value"]["title"] for record in outcome["state"]["constructor"]] == [
        "one",
        "two",
    ]


def test_cached_and_live_reads_page_the_same_way_at_the_boundary(tmp_path: Path) -> None:
    records = [{"id": f"idea-{number}", "value": {"title": str(number)}} for number in range(101)]
    seed = {**SEED, "collections": {"ideas": records}, "cachedCollections": ["ideas"]}
    outcome = _run_stand_in(
        tmp_path,
        seed,
        [_list(limit=100), _list(limit=100, cursor="100")],
    )
    cached = next(
        item for item in outcome["init"]["cachedReads"] if item["params"]["collection"] == "ideas"
    )
    live_first, live_second = outcome["responses"]
    assert cached["result"]["nextCursor"] == live_first["result"]["nextCursor"] == "100"
    assert [item["id"] for item in cached["result"]["items"]] == [
        item["id"] for item in live_first["result"]["items"]
    ]
    assert len(live_first["result"]["items"]) == 100
    assert [item["id"] for item in live_second["result"]["items"]] == ["idea-100"]
    assert live_second["result"]["nextCursor"] is None


def test_a_cached_watch_with_a_requested_limit_is_served_at_that_limit(tmp_path: Path) -> None:
    # A seed entry names its limit; the SDK matches a cached read by the limit the watch asks for.
    records = [{"id": f"idea-{number}", "value": {"title": str(number)}} for number in range(25)]
    seed = {
        **SEED,
        "collections": {"ideas": records},
        "cachedCollections": [{"collection": "ideas", "limit": 20}],
    }
    outcome = _run_stand_in(tmp_path, seed, [_list(limit=20), _list(limit=20, cursor="20")])
    cached = next(
        item for item in outcome["init"]["cachedReads"] if item["params"]["collection"] == "ideas"
    )
    live_first, live_second = outcome["responses"]
    assert cached["params"]["limit"] == 20
    assert cached["result"]["nextCursor"] == live_first["result"]["nextCursor"] == "20"
    assert [item["id"] for item in cached["result"]["items"]] == [
        item["id"] for item in live_first["result"]["items"]
    ]
    assert [item["id"] for item in live_second["result"]["items"]] == [
        f"idea-{number}" for number in range(20, 25)
    ]


def test_stale_versions_missing_records_and_a_delete_reach_the_expected_state(
    tmp_path: Path,
) -> None:
    # The seeded record is at version v1. Each successful write moves it to the next version.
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
        {
            "method": "data.v1.delete",
            "params": {
                "collection": "ideas",
                "id": "idea-1",
                "ifVersion": "v2",
                "operationId": "d1",
            },
        },
        _list(limit=10),
        {"method": "data.v1.get", "params": {"collection": "ideas", "id": "idea-1"}},
        {"method": "data.v1.changes", "params": {"since": "0"}},
    ]
    stale, fresh, missing, absent, deleted, listing, gone, changes = _run_stand_in(
        tmp_path, SEED, requests
    )["responses"]
    assert stale["error"]["code"] == "CONFLICT"
    assert fresh["ok"] is True and fresh["result"]["version"] == "v2"
    assert missing["error"]["code"] == "NOT_FOUND"
    assert absent["ok"] is True and absent["result"] is None
    assert deleted["result"] == {"id": "idea-1", "version": "v3", "deleted": True}
    assert listing["result"]["items"] == []
    assert gone["result"] is None
    assert "ideas" in changes["result"]["changed"]


def test_read_only_effective_permissions_refuse_writes_and_keep_the_records(
    tmp_path: Path,
) -> None:
    # The driver's effective seed is the one the SDK context and the host both use.
    preview = _preview()
    assert preview.effective_seed({}, read_only=False)["permissions"] == {
        "writeData": True,
        "writeOwnData": True,
        "publish": False,
    }
    effective = preview.effective_seed({"permissions": {"publish": True}}, read_only=True)
    assert effective["permissions"] == {"writeData": False, "writeOwnData": False, "publish": True}
    seeded = {**SEED, **effective}
    refused, listing = _run_stand_in(tmp_path, seeded, [_create({"title": "B"}, "k1"), _list()])[
        "responses"
    ]
    assert refused["error"]["code"] == "PERMISSION_DENIED"
    assert [item["value"]["title"] for item in listing["result"]["items"]] == ["A"]


def test_a_declared_action_replays_its_original_receipt_under_the_same_key(tmp_path: Path) -> None:
    def action(params: dict, key: str = "op-1") -> dict:
        return {
            "method": "agent.v1.request",
            "params": {"action": "summarize", "params": params, "operationId": key},
        }

    nested = {"text": {"a": 1, "b": {"x": 1, "y": 2}}}
    reordered = {"text": {"b": {"y": 2, "x": 1}, "a": 1}}
    changed = {"text": {"a": 1, "b": {"x": 1, "y": 3}}}
    first, again, reorder, different = _run_stand_in(
        tmp_path, SEED, [action(nested), action(nested), action(reordered), action(changed)]
    )["responses"]
    assert first["result"]["delivery"] == "sent"
    # sdk.md: a retried request gets the first receipt, not a new one.
    assert again["result"] == first["result"]
    # Key order is not part of the request: a reordered retry replays the same receipt.
    assert reorder["result"] == first["result"]
    # A changed nested value under the same operation ID is a conflict.
    assert different["error"]["code"] == "CONFLICT"


def test_a_setup_error_is_one_clear_message_with_exit_2(tmp_path: Path) -> None:
    """A missing file, malformed JSON or a non-numeric width exits 2 with one message, with no
    traceback and no output directory. A failed check exits 1."""
    page = SKILL_DIR / "references" / "example-page.html"
    bad_json = tmp_path / "seed.json"
    bad_json.write_text("{not json")
    cases = [
        (
            [str(tmp_path / "missing.html")],
            "cannot read the page file",
        ),
        ([str(page), "--seed", str(bad_json)], "is not valid JSON"),
        ([str(page), "--width", "abc"], "whole numbers"),
    ]
    for arguments, message in cases:
        out = tmp_path / "out"
        completed = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(SCRIPTS_DIR / "preview.py"),
                *arguments,
                "--out",
                str(out),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 2, (arguments, completed.stderr)
        assert message in completed.stderr, (arguments, completed.stderr)
        assert "Traceback" not in completed.stderr
        assert not out.exists()


def test_a_malformed_failure_rule_is_refused_before_any_browser_work(tmp_path: Path) -> None:
    preview = _preview()
    out = tmp_path / "out"
    for rule, message in [
        ("data.v1.list:UNAVAILABLE:many", "whole number"),
        ("data.v1.list:UNAVAILABLE:0", "at least 1"),
        ("data.v1.list", "METHOD:CODE"),
    ]:
        completed = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(SCRIPTS_DIR / "preview.py"),
                str(SKILL_DIR / "references" / "example-page.html"),
                "--out",
                str(out),
                "--fail",
                rule,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert completed.returncode == 2, (rule, completed.stderr)
        assert message in completed.stderr, (rule, completed.stderr)
        assert "Traceback" not in completed.stderr
        assert "browser" not in completed.stderr.lower(), completed.stderr
        assert not out.exists()
    assert preview.parse_failures(["data.v1.list:UNAVAILABLE:3"])[0]["count"] == 3


@pytest.mark.parametrize(
    "flags",
    [["--scheme", ","], ["--width", " , "]],
    ids=["comma-only-scheme", "blank-width"],
)
def test_an_empty_render_matrix_is_refused_before_any_browser_work(
    tmp_path: Path, flags: list[str]
) -> None:
    # An empty selection would run no renderings and still report success; it exits 2 instead,
    # and it creates no output directory.
    out = tmp_path / "out"
    completed = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(SCRIPTS_DIR / "preview.py"),
            str(SKILL_DIR / "references" / "example-page.html"),
            "--out",
            str(out),
            *flags,
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 2, completed.stderr
    assert "need at least one value" in completed.stderr
    assert not out.exists()


def test_the_stand_in_refuses_a_zero_failure_count(tmp_path: Path) -> None:
    # The stand-in must not turn 0 into one failure: it fails with its own diagnostic.
    with pytest.raises(subprocess.CalledProcessError) as error:
        _run_stand_in(
            tmp_path,
            SEED,
            [_list()],
            [{"method": "data.v1.list", "code": "UNAVAILABLE", "count": 0}],
        )
    assert "a failure rule count must be at least 1" in error.value.stderr


def test_a_screenshot_name_must_be_a_plain_word(tmp_path: Path) -> None:
    preview = _preview()

    class RecordingPage:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def screenshot(self, path: str, full_page: bool) -> None:
            self.calls.append(path)

    page = RecordingPage()
    ctx = {"out": tmp_path, "label": "light-1440", "shots": [], "sync_height": lambda: None}
    (refused,) = preview.run_step({"screenshot": "../escape"}, 0, page, None, ctx)
    assert refused.ok is False and page.calls == [] and ctx["shots"] == []
    assert preview.run_step({"screenshot": "after-add"}, 1, page, None, ctx) == []
    expected = str(tmp_path / "light-1440-after-add.png")
    assert page.calls == [expected] and ctx["shots"] == [expected]


class _RecordingPage:
    """Stands in for the page: records each evaluate and screenshot call."""

    def __init__(self) -> None:
        self.evaluations: list[object] = []
        self.screenshots: list[str] = []

    def evaluate(self, _script: str, argument: object) -> None:
        self.evaluations.append(argument)

    def screenshot(self, path: str, full_page: bool) -> None:
        self.screenshots.append(path)


@pytest.mark.parametrize("surface", ["cli", "host-step"])
@pytest.mark.parametrize("count", [0, -1])
def test_a_failure_count_below_one_is_refused_on_every_surface(surface: str, count: int) -> None:
    preview = _preview()
    if surface == "cli":
        with pytest.raises(preview.PreviewError, match="at least 1"):
            preview.parse_failures([f"data.v1.list:UNAVAILABLE:{count}"])
        return
    page = _RecordingPage()

    def host_eval(settings: dict) -> None:
        preview.apply_host_settings(page, settings, {"height": False})

    step = {
        "host": {"failures": [{"method": "data.v1.list", "code": "UNAVAILABLE", "count": count}]}
    }
    with pytest.raises(preview.PreviewError, match="at least 1"):
        preview.run_step(step, 0, page, None, {"host_eval": host_eval})
    assert page.evaluations == []


def test_an_explicit_height_stays_until_auto_is_requested() -> None:
    preview = _preview()
    page = _RecordingPage()
    pin = {"height": False}
    preview.apply_host_settings(page, {"height": 200}, pin)
    assert pin["height"] is True and page.evaluations == [{"height": 200}]
    preview.apply_host_settings(page, {"height": "auto"}, pin)
    assert pin["height"] is False
    with pytest.raises(preview.PreviewError, match="pixels"):
        preview.apply_host_settings(page, {"height": "tall"}, pin)


def test_the_probe_report_is_recognized_only_inside_its_window() -> None:
    preview = _preview()
    refusal = {"category": "policy_blocked", "detail": "connect-src"}
    assert preview.probe_report_arrived([refusal], window_start=0) is True
    assert preview.probe_report_arrived([refusal], window_start=1) is False
    assert preview.probe_report_arrived([{"category": "script_error"}], window_start=0) is False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a\\`b", "a`b"),
        ("cost \\$5", "cost $5"),
        ("back\\\\slash", "back\\slash"),
        ("plain text", "plain text"),
    ],
    ids=["backtick", "dollar", "backslash", "plain"],
)
def test_template_literals_accept_the_supported_escapes(raw: str, expected: str) -> None:
    assets = _load_module("space_preview_assets_under_test", SCRIPTS_DIR / "preview_assets.py")
    source = "export const NAME = `" + raw + "`;\n"
    assert assets._template_literal(source, "NAME", "source.ts") == expected


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("value ${token}", "interpolation"),
        ("tab\\there", "unsupported escape"),
    ],
    ids=["interpolation", "unsupported-escape"],
)
def test_template_literals_reject_what_they_cannot_reproduce(raw: str, message: str) -> None:
    assets = _load_module("space_preview_assets_under_test", SCRIPTS_DIR / "preview_assets.py")
    with pytest.raises(ValueError, match=message):
        assets._template_literal("export const NAME = `" + raw + "`;\n", "NAME", "source.ts")


def _hold_scenario(
    tmp_path: Path, steps: list[dict], seed: dict | None = None, contract: dict | None = None
) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is needed to run the stand-in host harness")
    scenario = {
        "scriptsDir": str(SCRIPTS_DIR),
        "contract": contract if contract is not None else _contract(),
        "seed": seed or SEED,
        "context": _context(seed or SEED),
        "failures": [],
        "steps": steps,
        "settleMs": 200,
    }
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario))
    completed = subprocess.run(
        [node, str(HARNESS), str(path)], capture_output=True, text=True, timeout=60, check=True
    )
    return json.loads(completed.stdout)


def _listing() -> dict:
    return {"request": {"method": "data.v1.list", "params": {"collection": "ideas", "limit": 10}}}


def test_release_resumes_normal_replies_and_a_later_request_is_answered_at_once(
    tmp_path: Path,
) -> None:
    steps = [{"control": "hold"}, _listing(), {"control": "release"}, _listing()]
    held, after = _hold_scenario(tmp_path, steps)["responses"]
    assert held["answered"] is True and held["ok"] is True
    assert after["answered"] is True and after["ok"] is True


def test_keep_holding_releases_only_the_held_answers(tmp_path: Path) -> None:
    steps = [{"control": "hold"}, _listing(), {"control": "releaseKeepHolding"}, _listing()]
    first, second = _hold_scenario(tmp_path, steps)["responses"]
    assert first["answered"] is True
    assert second["answered"] is False


def test_a_cancelled_held_request_is_never_answered(tmp_path: Path) -> None:
    steps = [
        {"control": "hold"},
        _listing(),
        {"control": "cancel", "request": 0},
        {"control": "release"},
        _listing(),
    ]
    cancelled, after = _hold_scenario(tmp_path, steps)["responses"]
    assert cancelled["answered"] is False
    assert after["answered"] is True


def test_terminal_action_progress_reports_the_finished_action(tmp_path: Path) -> None:
    action = {
        "request": {
            "method": "agent.v1.request",
            "params": {"action": "summarize", "params": {}, "operationId": "terminal-1"},
        }
    }
    # One known and one unknown ID: the unknown one answers not_found, in request order.
    progress = {
        "request": {
            "method": "agent.v1.progress",
            "params": {"actionIds": ["action-1", "unknown-9"]},
        }
    }
    _, shown = _hold_scenario(tmp_path, [action, {"control": "wait", "ms": 80}, progress])[
        "responses"
    ]
    assert shown["answered"] is True
    items = shown["result"]["items"]
    assert [(item["id"], item["status"]) for item in items] == [
        ("action-1", "done"),
        ("unknown-9", "not_found"),
    ]
    assert items[1]["action"] is None and items[1]["requestedAt"] is None


def test_a_live_theme_change_reaches_the_frame_as_a_ui_theme_event(tmp_path: Path) -> None:
    theme = {"colorScheme": "dark", "tokens": {"--omni-bg": "#111113"}}
    outcome = _hold_scenario(tmp_path, [{"control": "theme", "theme": theme}])
    (event,) = outcome["events"]
    assert event["kind"] == "event" and event["event"] == "ui.theme"
    assert event["theme"] == theme


def test_text_expectations_return_the_first_matching_state() -> None:
    preview = _preview()
    reads = iter(["Pending", "Done"])
    waits: list[int] = []
    assert (
        preview.wait_for_text(lambda: next(reads), waits.append, 5000, 1000, "Pending")
        == "Pending"
    )
    assert waits == []


def test_count_expectations_pass_once_a_watch_has_filled_the_list() -> None:
    preview = _preview()

    class CountingFrame:
        def __init__(self) -> None:
            self.reads = iter([0, 0, 2])

        def evaluate(self, _script: str, _argument: str) -> int:
            return next(self.reads)

    waits: list[int] = []
    step = {"expect_count": {"selector": "#list li", "min": 2}}
    (check,) = preview.run_step(
        step, 0, type("P", (), {"wait_for_timeout": waits.append})(), CountingFrame(), {}
    )
    assert check.ok is True and check.detail == "2"
    assert waits == [250, 250]


class _Clock:
    """A clock the waits advance, so a bound is checked without real time passing."""

    def __init__(self) -> None:
        self.now = 0.0
        self.waits: list[int] = []

    def __call__(self) -> float:
        return self.now

    def wait(self, milliseconds: int) -> None:
        self.waits.append(milliseconds)
        self.now += milliseconds / 1000


def test_text_expectations_time_out_with_the_last_text() -> None:
    preview = _preview()
    clock = _Clock()
    reads = iter(["Queued", "Running", "Running", "Running", "Running", "Running"])
    text = preview.wait_for_text(lambda: next(reads), clock.wait, 1000, 250, "Done", clock=clock)
    assert text == "Running"
    # Four waits of 250 ms make the 1000 ms bound, however many reads there were.
    assert clock.waits == [250, 250, 250, 250]


def test_text_expectations_with_a_zero_interval_are_refused_before_any_read() -> None:
    preview = _preview()
    reads: list[str] = []
    step = {"expect_text": {"selector": "#status", "contains": "Done", "interval_ms": 0}}

    class Frame:
        def evaluate(self, _script: str, _argument: str) -> str:
            reads.append("read")
            return "Running"

    with pytest.raises(preview.PreviewError, match="interval_ms must be a positive"):
        preview.run_step(
            step, 0, type("P", (), {"wait_for_timeout": lambda _ms: None})(), Frame(), {}
        )
    assert reads == []


def test_count_expectations_refuse_a_zero_interval_and_bound_an_unsatisfied_wait() -> None:
    preview = _preview()
    clock = _Clock()

    class EmptyFrame:
        def __init__(self) -> None:
            self.reads = 0

        def evaluate(self, _script: str, _argument: str) -> int:
            self.reads += 1
            return 0

    page = type("P", (), {"wait_for_timeout": clock.wait})()
    frame = EmptyFrame()
    # An unsatisfied count with a bounded timeout ends, and its check fails with the last count.
    step = {
        "expect_count": {"selector": "#list li", "min": 2, "timeout_ms": 500, "interval_ms": 100}
    }
    (check,) = preview.run_step(step, 0, page, frame, {"clock": clock})
    assert check.ok is False and check.detail == "0"
    assert clock.waits == [100, 100, 100, 100, 100]
    # A zero interval is refused, and the frame is never read.
    frame = EmptyFrame()
    zero = {"expect_count": {"selector": "#list li", "min": 2, "interval_ms": 0}}
    with pytest.raises(preview.PreviewError, match="interval_ms must be a positive"):
        preview.run_step(zero, 0, page, frame, {"clock": clock})
    assert frame.reads == 0


def test_console_errors_after_the_probe_boundary_count_unless_expected() -> None:
    preview = _preview()
    token = "probe0123abcd"
    probe_refusal = f"Fetch API cannot load https://preview.invalid/ping?probe={token}. Refused"
    application = "Application request failed: Failed to fetch"
    before = "TypeError: earlier application error"
    # The probe's own refusal is exempt; an application failure in the same window still counts.
    assert preview.unexpected_console_errors([before, probe_refusal, application], token) == [
        before,
        application,
    ]
    assert preview.unexpected_console_errors([probe_refusal], token) == []
    # A refusal for another URL, with the same wording, is an application error.
    other = "Fetch API cannot load https://app.invalid/x. Refused to connect"
    assert preview.unexpected_console_errors([other], token) == [other]


def test_frame_reports_in_the_probe_window_exempt_only_the_probes_own_refusal() -> None:
    preview = _preview()
    refusal = {"category": "policy_blocked", "detail": "connect-src"}
    script = {"category": "script_error", "detail": "TypeError"}
    # Reports before the window, the probe's refusal, then an application connect-src refusal.
    reports = [script, refusal, {"category": "policy_blocked", "detail": "connect-src"}]
    assert preview.unexpected_reports(reports, window_start=1, window_end=2) == [
        script,
        {"category": "policy_blocked", "detail": "connect-src"},
    ]
    # Without a probe window, nothing is exempt.
    assert preview.unexpected_reports([refusal], window_start=0, window_end=0) == [refusal]


class _FakeFrame:
    def __init__(self, exists: bool, disabled: bool = False) -> None:
        self.exists = exists
        self.disabled = disabled

    def evaluate(self, script: str, _argument: str) -> bool:
        if "!== null" in script:
            return self.exists
        return self.disabled


def test_enabled_expectations_fail_on_a_missing_control() -> None:
    preview = _preview()
    step = {"expect_enabled": {"selector": "#absent", "enabled": False}}
    (check,) = preview.run_step(step, 0, None, _FakeFrame(exists=False), {})
    assert check.ok is False and check.detail == "absent"
    (present,) = preview.run_step(step, 0, None, _FakeFrame(exists=True, disabled=True), {})
    assert present.ok is True


# -- Browser lane: containment, skipped only when Chromium is not installed ----------------------


BROWSER_TESTS_ENV = "OMNIGENT_TEST_PREVIEW_BROWSER"


def test_the_driver_contains_a_space_that_navigates_its_frame_out(tmp_path: Path) -> None:
    """A space that sets its frame's location to a local listener must not reach it, and the run
    fails. Either the parent policy or the request guard may stop it first.

    Opt-in: runs only when OMNIGENT_TEST_PREVIEW_BROWSER=1 (as the Node toolchain check needs its
    own env vars). It skips when Python Playwright or a Chromium build is missing. The browser
    cache is the user's own, so Playwright's default resolution applies."""
    if os.environ.get(BROWSER_TESTS_ENV) != "1":
        pytest.skip(f"set {BROWSER_TESTS_ENV}=1 to run the browser containment check")
    pytest.importorskip("playwright.sync_api", reason="Python Playwright is not installed")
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
            env={**os.environ, "TMPDIR": str(tmp_path)},
        )
    finally:
        server.shutdown()
        server.server_close()
    if completed.returncode == 2 and _preview().BROWSER_UNAVAILABLE in completed.stderr:
        pytest.skip("Chromium is not installed for Playwright in this environment")
    assert "Traceback" not in completed.stderr, completed.stderr
    assert hits == [], "the listener was reached"
    assert completed.returncode == 1, completed.stderr
    report = json.loads((out / "report.json").read_text())
    failed = " ".join(report["failed_checks"])
    assert any(
        marker in failed
        for marker in (
            "no outbound requests from the preview",
            "the space did not navigate its frame",
            "no frame script errors, CSP violations or navigation reports",
        )
    ), failed


def test_seeded_tickets_are_counted_paged_and_refused_while_hidden(tmp_path: Path) -> None:
    seed = {
        "capabilities": ["tickets.read"],
        "tickets": {
            "stages": [
                {"id": "open", "name": "Open"},
                {"id": "in_progress", "name": "Working"},
                {"id": "review", "name": "Review"},
                {"id": "done", "name": "Done", "outcome": "done"},
            ],
            "items": [
                {"stageId": "open", "title": "First open"},
                {"stageId": "open", "title": "Second open"},
                {"stageId": "in_progress", "title": "First run"},
                {"stageId": "in_progress", "title": "Second run"},
                {"stageId": "review", "title": "Review"},
                {"stageId": "done", "title": "First completed"},
                {"stageId": "done", "title": "Second completed"},
            ]
            + [{"stageId": "in_progress", "title": f"Run {number:02}"} for number in range(3, 21)],
        },
    }
    node_steps = [
        {"request": {"method": "tickets.v1.summary"}},
        {
            "request": {
                "method": "tickets.v1.list",
                "params": {"stageId": "in_progress", "limit": 1},
            }
        },
        {
            "request": {
                "method": "tickets.v1.list",
                "params": {"stageId": "in_progress", "limit": 1, "cursor": "1"},
            }
        },
        {"request": {"method": "tickets.v1.list"}},
        {"request": {"method": "tickets.v1.list", "params": {"cursor": "20"}}},
        {"control": "hidden", "hidden": True},
        {"request": {"method": "tickets.v1.summary"}},
        {"control": "hidden", "hidden": False},
        {"request": {"method": "tickets.v1.summary"}},
    ]
    outcome = _hold_scenario(tmp_path, node_steps, seed)
    assert outcome["init"]["ticketsAvailable"] is True
    summary, page, next_page, default_page, continuation, refused, shown = outcome["responses"]
    counts = {stage["id"]: stage["count"] for stage in summary["result"]["stages"]}
    assert counts == {"open": 2, "in_progress": 20, "review": 1, "done": 2}
    assert len(page["result"]["items"]) == 1 and page["result"]["nextCursor"] == "1"
    first, second = page["result"]["items"][0], next_page["result"]["items"][0]
    assert (first["stageId"], first["title"]) == ("in_progress", "First run")
    assert (second["stageId"], second["title"]) == ("in_progress", "Second run")
    assert first["id"] != second["id"]
    assert next_page["result"]["nextCursor"] == "2"
    assert len(default_page["result"]["items"]) == 20
    assert default_page["result"]["nextCursor"] == "20"
    assert len(continuation["result"]["items"]) == 5
    assert continuation["result"]["nextCursor"] is None
    items = default_page["result"]["items"] + continuation["result"]["items"]
    assert [(item["stageId"], item["title"]) for item in items] == [
        (item["stageId"], item["title"]) for item in seed["tickets"]["items"]
    ]
    assert refused["error"]["code"] == "UNAVAILABLE"
    assert shown["result"]["stages"]
    assert any(event.get("event") == "ui.visibility" for event in outcome["events"])

    # Exercise the same generated contract with different limits: neither is a host constant.
    contract = _contract()
    contract["bootstrapConfig"]["limits"].update(defaultTicketListLimit=7, maxTicketListLimit=10)
    limited = _hold_scenario(
        tmp_path,
        [
            {"request": {"method": "tickets.v1.list"}},
            {"request": {"method": "tickets.v1.list", "params": {"limit": 10}}},
            {"request": {"method": "tickets.v1.list", "params": {"limit": 11}}},
            {"request": {"method": "tickets.v1.list", "params": {"limit": 0}}},
            {"request": {"method": "tickets.v1.list", "params": {"limit": 1.5}}},
            {"request": {"method": "tickets.v1.list", "params": {"limit": "10"}}},
        ],
        seed,
        contract,
    )["responses"]
    assert [len(response["result"]["items"]) for response in limited[:2]] == [7, 10]
    assert [response["result"]["nextCursor"] for response in limited[:2]] == ["7", "10"]
    assert all(response["error"]["code"] == "INVALID_ARGUMENT" for response in limited[2:])
