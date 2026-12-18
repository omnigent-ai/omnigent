"""The Factory Home starter page, run under Node against a small fake DOM and a fake SDK client.

The page's states (populated, empty project, empty section, quiet retry, error by code, shown
again) are checked on the rendered text and on which timers the page arms."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from omnigent.spec.skill_sources import framework_skills
from omnigent.spec.types import AgentSpec, ToolGroupsConfig

SKILL_DIR = Path(__file__).resolve().parents[2] / "omnigent" / "resources" / "skills" / "space"
PAGE = SKILL_DIR / "references" / "project-overview-page.html"
KIT_CSS = (
    Path(__file__).resolve().parents[2] / "web" / "src" / "spaces" / "sdk" / "spaceDesignKit.ts"
)

HARNESS = Path(__file__).resolve().parent / "project_overview_harness.cjs"

STAGES = [
    {"id": "open", "name": "Open", "count": 1},
    {"id": "working", "name": "Working", "count": 2},
    {"id": "done", "name": "Done", "outcome": "done", "count": 1},
]


def _page_script() -> str:
    match = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.DOTALL)
    assert match is not None
    return match.group(1)


def _run(tmp_path: Path, scenario: dict) -> dict[str, dict]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is needed to run the starter page's script")
    (tmp_path / "page.js").write_text(_page_script())
    (tmp_path / "scenario.json").write_text(json.dumps(scenario))
    result = subprocess.run(
        [node, str(HARNESS), "page.js", "scenario.json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return {step["label"]: step for step in json.loads(result.stdout)}


def test_a_populated_board_shows_counts_and_the_configured_sections(tmp_path: Path) -> None:
    items = [
        {"stageId": "working", "title": "Sample task one", "needsInput": True},
        {"stageId": "working", "title": "Sample task two"},
        {"stageId": "done", "title": "Sample shipped", "ago": 3600},
    ]
    seen = _run(tmp_path, {"reads": [{"stages": STAGES}], "items": items})["first"]
    assert seen["tiles"] == 3
    assert seen["sections"] >= 4
    for expected in (
        "Needs you",
        "In progress",
        "Shipped this week",
        "Sample task one",
        "Question open",
    ):
        assert expected in seen["text"], expected
    assert not seen["skeleton"]
    assert seen["timers"] == 1  # the next refresh is armed


def test_an_empty_section_says_so_and_never_leaves_a_bare_heading(tmp_path: Path) -> None:
    items = [{"stageId": "working", "title": "Sample task"}]
    seen = _run(tmp_path, {"reads": [{"stages": STAGES}], "items": items})["first"]
    assert "You're all caught up" in seen["text"]
    assert "Nothing shipped this week" in seen["text"]


def test_an_empty_project_shows_the_first_run_guide(tmp_path: Path) -> None:
    empty = [{**stage, "count": 0} for stage in STAGES]
    seen = _run(tmp_path, {"reads": [{"stages": empty}]})["first"]
    assert "Your board is empty" in seen["text"]
    assert "Ask the Lead in chat" in seen["text"]
    assert seen["sections"] == 0


def test_a_read_refused_while_hidden_waits_quietly_then_loads(tmp_path: Path) -> None:
    unavailable = {"error": "UNAVAILABLE"}
    result = _run(
        tmp_path,
        {
            "reads": [unavailable, unavailable, {"stages": STAGES}],
            "items": [{"stageId": "working", "title": "Sample task"}],
            "actions": ["fire", "fire"],
        },
    )
    assert result["first"]["skeleton"] and "Couldn't" not in result["first"]["text"]
    assert result["fire#0"]["skeleton"] and "Couldn't" not in result["fire#0"]["text"]
    assert "Sample task" in result["fire#1"]["text"]
    assert result["first"]["timers"] == 1  # a failed first read still retries


def test_repeated_failures_say_the_board_could_not_be_reached_without_naming_a_cause(
    tmp_path: Path,
) -> None:
    seen = _run(
        tmp_path,
        {"reads": [{"error": "network"}], "actions": ["fire", "fire"]},
    )
    final = seen["fire#1"]
    assert "Couldn't reach the board" in final["text"]
    assert "Try again" in final["text"]
    assert "Home tab" not in final["text"]
    assert final["timers"] == 1


def test_a_declined_prompt_offers_to_ask_again_and_stops_polling(tmp_path: Path) -> None:
    seen = _run(tmp_path, {"reads": [{"error": "PERMISSION_DENIED"}]})["first"]
    assert "needs your OK" in seen["text"] and "Ask again" in seen["text"]
    assert seen["timers"] == 0


def test_a_page_outside_a_project_home_explains_itself(tmp_path: Path) -> None:
    seen = _run(tmp_path, {"reads": [{"stages": STAGES}], "canRead": False})["first"]
    assert "Open this on the project's Home tab" in seen["text"]
    assert seen["timers"] == 0


def test_showing_the_page_again_reads_after_a_failure(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        {
            "reads": [{"error": "UNAVAILABLE"}, {"stages": STAGES}],
            "items": [{"stageId": "working", "title": "Sample task"}],
            "actions": ["hide", "show"],
        },
    )
    assert result["first"]["skeleton"]
    assert "Sample task" in result["show#1"]["text"]


def test_with_the_visibility_api_a_hidden_page_reads_nothing_and_a_shown_one_reads_at_once(
    tmp_path: Path,
) -> None:
    result = _run(
        tmp_path,
        {
            "visibilityApi": True,
            "reads": [{"stages": STAGES}],
            "items": [{"stageId": "working", "title": "Sample task"}],
            "actions": ["hostHide", "fire", "hostShow"],
        },
    )
    assert result["first"]["timers"] == 1
    assert result["hostHide#0"]["timers"] == 1  # armed before hiding; it fires and stays quiet
    quiet = result["fire#1"]
    assert quiet["timers"] == 0 and "Couldn't" not in quiet["text"]
    assert result["reads"]["count"] == 1  # nothing was read while hidden
    assert result["hostShow#2"]["timers"] == 1  # shown: read again, refresh armed


def test_a_page_hidden_from_the_start_waits_without_an_error_and_reads_when_shown(
    tmp_path: Path,
) -> None:
    result = _run(
        tmp_path,
        {
            "visibilityApi": True,
            "startHidden": True,
            "reads": [{"stages": STAGES}],
            "items": [{"stageId": "working", "title": "Sample task"}],
            "actions": ["hostShow"],
        },
    )
    assert result["first"]["skeleton"] and result["first"]["timers"] == 0
    assert "Couldn't" not in result["first"]["text"]
    assert result["reads"]["count"] == 1  # the only read happened on show
    assert "Sample task" in result["hostShow#0"]["text"]


def test_without_the_visibility_api_the_page_falls_back_to_the_backoff(tmp_path: Path) -> None:
    result = _run(
        tmp_path,
        {
            "reads": [{"error": "UNAVAILABLE"}, {"stages": STAGES}],
            "items": [{"stageId": "working", "title": "Sample task"}],
            "actions": ["fire"],
        },
    )
    assert result["first"]["timers"] == 1
    assert "Sample task" in result["fire#0"]["text"]


def test_the_starter_page_uses_only_design_kit_classes_beyond_its_own() -> None:
    kit = set(re.findall(r"\.(omni-[a-z_-]+)", KIT_CSS.read_text()))
    page = PAGE.read_text()
    used = set(re.findall(r"\bomni-[a-z_-]+", " ".join(re.findall(r'class="([^"]*)"', page))))
    used |= set(re.findall(r"\bomni-(?:button|badge)(?:--[a-z]+)?", page))
    assert '<body class="omni-page">' in page
    assert {name.rstrip("-") for name in used} <= kit


def test_the_starter_page_is_listed_by_load_skill() -> None:
    from omnigent.tools.builtins.load_skill import list_skill_resources

    spec = AgentSpec(spec_version=1, tool_groups=ToolGroupsConfig(journal=False, memory=False))
    [skill] = [item for item in framework_skills(spec) if item.name == "space"]
    assert "references/project-overview-page.html" in set(list_skill_resources(skill))
