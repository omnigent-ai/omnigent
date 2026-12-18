"""The Factory Home starter page, run under Node against a fake DOM and manual clock, with the real
SDK runtime and the preview's stand-in host behind it (over a MessageChannel).

Request budgets, pagination, visibility and errors therefore come from the SDK and the host, not
from replacements in the harness."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.spaces.test_space_preview import _context, _render

SKILL_DIR = Path(__file__).resolve().parents[2] / "omnigent" / "resources" / "skills" / "space"
SCRIPTS_DIR = SKILL_DIR / "scripts"
PAGE = SKILL_DIR / "references" / "project-overview-page.html"
HARNESS = Path(__file__).resolve().parent / "project_overview_harness.cjs"

STAGES = [
    {"id": "open", "name": "Open"},
    {"id": "in_progress", "name": "Working"},
    {"id": "review", "name": "Review"},
    {"id": "done", "name": "Done", "outcome": "done"},
]


def _seed(items: list[dict], stages: list[dict] | None = None, **extra: object) -> dict:
    return {
        "capabilities": ["tickets.read"],
        "tickets": {"stages": stages or STAGES, "items": items},
        **extra,
    }


def _ticket(stage: str, title: str, **fields: object) -> dict:
    return {"stageId": stage, "title": title, **fields}


def _run(
    tmp_path: Path,
    seed: dict,
    actions: list | None = None,
    legacy: bool = False,
    page_text: str | None = None,
    failures: list | None = None,
    latency_ms: int = 0,
    host_setup: dict | None = None,
    hold_hello: bool = False,
) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is needed to run the starter page's script")
    assets = _render()
    scenario = {
        "scriptsDir": str(SCRIPTS_DIR),
        "contract": json.loads(assets["frame_contract.json"]),
        "runtime": assets["sdk_runtime.js"],
        "context": _context(seed),
        "seed": seed,
        "page": str(tmp_path / "page.js"),
        "actions": actions or [],
        "legacyHost": legacy,
        "failures": failures or [],
        "latencyMs": latency_ms,
        "hostSetup": host_setup or {},
        "holdHello": hold_hello,
    }
    match = re.search(r"<script>(.*)</script>", page_text or PAGE.read_text(), re.DOTALL)
    assert match is not None
    (tmp_path / "page.js").write_text(match.group(1))
    (tmp_path / "scenario.json").write_text(json.dumps(scenario))
    result = subprocess.run(
        [node, str(HARNESS), str(tmp_path / "scenario.json")],
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    return {step["label"]: step for step in json.loads(result.stdout)}


def test_a_populated_board_shows_counts_sections_and_review_tickets(tmp_path: Path) -> None:
    items = [
        _ticket("in_progress", "Sample task one", needsInput=True),
        _ticket("review", "Sample in review"),
        _ticket("done", "Sample shipped", updatedAgoSeconds=3600),
    ]
    seen = _run(tmp_path, _seed(items))["first"]
    assert seen["tiles"] == ["0 Open", "1 Working", "1 Review", "1 Done"]
    for expected in (
        "Needs you",
        "Sample task one",
        "Question open",
        "Sample in review",
        "Sample shipped",
    ):
        assert expected in seen["text"], expected
    assert not seen["skeleton"]
    assert seen["timers"] == 1  # the next refresh is armed


def test_sections_hold_their_own_tickets_and_show_more_and_fewer_work(tmp_path: Path) -> None:
    items = [
        _ticket("in_progress", f"Work {n}", updatedAgoSeconds=100 * (n + 1)) for n in range(8)
    ]
    items[0]["needsInput"] = True  # also matches "In progress", which skips what is already shown
    items += [
        _ticket("open", "Open question", needsInput=True, updatedAgoSeconds=50),
        _ticket("open", "Open plain", updatedAgoSeconds=60),
        _ticket("done", "Recent done", updatedAgoSeconds=3600),
        _ticket("done", "Old done", updatedAgoSeconds=86400 * 30),
    ]
    seen = _run(tmp_path, _seed(items), [{"click": "Show 1 more"}, {"click": "Show fewer"}])
    needs, progress, opened, shipped = seen["first"]["sectionTexts"]
    assert "Work 0" in needs and "Open question" in needs
    assert "Work 0" not in progress and "Work 1" in progress  # shown above, so skipped here
    assert "Show 1 more" in progress  # seven match; six are shown
    assert "Open question" not in opened and "Open plain" in opened
    assert "Recent done" in shipped and "Old done" not in shipped
    more, fewer = seen["click#0"], seen["click#1"]
    assert more["rows"] == seen["first"]["rows"] + 1 and "Show fewer" in more["text"]
    assert "Show 1 more" in fewer["text"] and fewer["rows"] == seen["first"]["rows"]


def test_the_page_says_so_while_connecting_and_recovers_when_the_host_answers(
    tmp_path: Path,
) -> None:
    result = _run(
        tmp_path,
        _seed([_ticket("in_progress", "Sample task")]),
        [{"wait": 600}, "handshake", {"click": "Try again"}, {"wait": 600}],
        hold_hello=True,
    )
    assert "Connecting" in result["first"]["text"] and result["first"]["reads"] == 0
    failed = result["wait#0"]
    assert "Couldn't connect to Omnigent" in failed["text"] and "Try again" in failed["text"]
    assert (
        "Sample task" in result["wait#3"]["text"]
        and "Couldn't connect" not in result["wait#3"]["text"]
    )


def test_empty_unsupported_empty_project_and_declined_states_render_their_own_page(
    tmp_path: Path,
) -> None:
    quiet = _run(tmp_path, _seed([_ticket("in_progress", "Sample task")]))["first"]
    assert "You're all caught up" in quiet["text"] and "Nothing shipped this week" in quiet["text"]
    empty = _run(tmp_path, _seed([]))["first"]
    assert "Your board is empty" in empty["text"] and "Ask the Lead in chat" in empty["text"]
    assert empty["sections"] == 0
    outside = _run(tmp_path, _seed([_ticket("open", "Sample")], ticketsAvailable=False))["first"]
    assert "Open this on the project's Home tab" in outside["text"]
    assert outside["timers"] == 0
    declined = _run(tmp_path, _seed([_ticket("open", "Sample")], ticketConsent="denied"))["first"]
    assert "needs your OK" in declined["text"] and "Ask again" in declined["text"]
    assert declined["timers"] == 0
    back = _run(
        tmp_path,
        _seed([_ticket("open", "Sample")], ticketConsent="denied"),
        ["hostHide", "hostShow", "hide", "show"],
    )
    assert back["show#3"]["reads"] == back["first"]["reads"], (
        "returning to the tab doesn't ask again"
    )
    assert "needs your OK" in back["show#3"]["text"]
    refused = {"method": "tickets.v1.summary", "code": "INVALID_ARGUMENT", "count": 9}
    terminal = _run(tmp_path, _seed([_ticket("open", "Sample")]), failures=[refused])["first"]
    assert "won't keep trying" in terminal["text"] and "Couldn't reach" not in terminal["text"]
    assert terminal["timers"] == 0  # a failure that would repeat is not retried
    again = _run(
        tmp_path, _seed([_ticket("open", "Sample")]), ["hostHide", "hostShow"], failures=[refused]
    )
    assert again["hostShow#1"]["reads"] == again["first"]["reads"]


def test_a_board_with_nine_queried_stages_loads_within_the_request_budget(tmp_path: Path) -> None:
    stages = [{"id": f"s{n}", "name": f"Stage {n}"} for n in range(8)]
    stages.append({"id": "done", "name": "Done", "outcome": "done"})
    items = [_ticket(f"s{n}", f"Sample ticket {n}") for n in range(8)]
    seed = _seed(items, stages)
    # Every stage is queried, as on a large board.
    page = PAGE.read_text().replace('stages: ["Working", "Review"]', 'stages: "all"')
    assert page != PAGE.read_text()
    seen = _run(tmp_path, seed, page_text=page)["first"]
    assert "Couldn't reach" not in seen["text"] and not seen["skeleton"]
    assert len(seen["tiles"]) == 9
    assert "Sample ticket 0" in seen["text"]
    assert seen["reads"] == 10  # the summary and nine stage lists


def test_a_match_beyond_the_first_page_is_never_reported_as_all_clear(tmp_path: Path) -> None:
    # 51 tickets, newest created first: the only open question is the oldest-created one.
    items = [_ticket("open", f"Sample ticket {n}") for n in range(50)]
    items.append(_ticket("open", "Sample old question", needsInput=True))
    seen = _run(tmp_path, _seed(items), [{"click": "Check older tickets"}])
    first = seen["first"]
    assert "You're all caught up" not in first["text"]
    assert "No match in the 50 tickets read so far" in first["text"]
    assert "Check older tickets" in first["text"]
    after = seen["click#0"]
    assert "Sample old question" in after["text"] and "No match in the" not in after["text"]
    assert after["reads"] > first["reads"]  # one more page read, only because the viewer asked


@pytest.mark.parametrize("stage_id", ["open", "constructor", "__proto__"])
def test_a_refresh_reads_as_deep_as_the_viewer_asked(tmp_path: Path, stage_id: str) -> None:
    # Stage ids come from the project, so inherited property names must work as ids too.
    stages = [{**stage, "id": stage_id} if stage["id"] == "open" else stage for stage in STAGES]
    items = [_ticket(stage_id, f"Sample ticket {n}") for n in range(50)]
    items.append(_ticket(stage_id, "Sample old question", needsInput=True))
    seen = _run(tmp_path, _seed(items, stages), [{"click": "Check older tickets"}, "fire"])
    clicked, refreshed = seen["click#0"], seen["fire#1"]
    assert "Sample old question" in clicked["text"]
    assert "Sample old question" in refreshed["text"], "the older match survives the refresh"
    # The summary, the four stage lists, and the one older page of the open stage.
    assert refreshed["reads"] - clicked["reads"] == 6
    assert refreshed["timers"] == 1


def test_a_refresh_stops_at_five_pages_a_stage_and_offers_the_search_again(tmp_path: Path) -> None:
    items = [_ticket("open", f"Sample ticket {n}") for n in range(250)]
    items.append(_ticket("open", "Sample deep question", needsInput=True))  # on the sixth page
    seen = _run(tmp_path, _seed(items), [{"click": "Check older tickets"}] * 5 + ["fire"])
    deepest, refreshed = seen["click#4"], seen["fire#5"]
    assert "Sample deep question" in deepest["text"]
    # Summary, four stage lists, and four older pages of the open stage: the ceiling.
    assert refreshed["reads"] - deepest["reads"] == 9
    assert "Sample deep question" not in refreshed["text"]
    assert "Check older tickets" in refreshed["text"]


def test_a_failed_stage_read_waits_for_the_others_before_a_retry_can_start(tmp_path: Path) -> None:
    # Two stage reads are held and the third fails: the load must not end, or arm a retry, until
    # the held reads settle, so retries never stack past the pool of three.
    host_setup = {
        "holdNext": {"method": "tickets.v1.list", "count": 2},
        "failures": [{"method": "tickets.v1.list", "code": "UNAVAILABLE", "count": 1}],
    }
    result = _run(
        tmp_path,
        _seed([_ticket("in_progress", "Sample task")]),
        [
            {"wait": 300},
            "fire",
            {"wait": 300},
            {"host": {"hold": False}},
            {"wait": 600},
            "fire",
            {"wait": 600},
        ],
        host_setup=host_setup,
    )
    waiting = result["wait#0"]
    assert waiting["skeleton"] and waiting["timers"] == 0, "no retry while reads are in flight"
    assert result["wait#2"]["listPeak"] <= 3
    assert result["wait#4"]["timers"] == 1  # settled: now the retry is armed
    final = result["wait#6"]
    assert final["listPeak"] <= 3
    assert "Sample task" in final["text"] and "Couldn't" not in final["text"]


def test_a_refresh_that_overlaps_an_older_page_read_keeps_both_results(tmp_path: Path) -> None:
    items = [_ticket("open", f"Sample ticket {n}") for n in range(50)]
    items.append(_ticket("open", "Sample old question", needsInput=True))
    seen = _run(
        tmp_path,
        _seed(items),
        [
            {"host": {"latencyMs": 600}},
            {"click": "Check older tickets"},
            {"host": {"latencyMs": 0}},  # the refresh would now be answered before the older page
            "fire",
            {"wait": 1500},
        ],
    )
    final = seen["wait#4"]
    assert "Sample old question" in final["text"]
    assert "No match in the" not in final["text"]
    assert final["timers"] == 1


def test_a_recently_updated_old_ticket_beyond_the_first_page_can_be_found(tmp_path: Path) -> None:
    items = [
        _ticket("done", f"Sample finished {n}", updatedAgoSeconds=86400 * 30) for n in range(50)
    ]
    items.append(_ticket("done", "Sample old but touched today", updatedAgoSeconds=60))
    seen = _run(tmp_path, _seed(items), [{"click": "Check older tickets"}])
    assert "Nothing shipped this week" not in seen["first"]["text"]
    assert "Sample old but touched today" in seen["click#0"]["text"]


def test_a_read_refused_while_hidden_waits_quietly_then_loads(tmp_path: Path) -> None:
    unavailable = {"method": "tickets.v1.summary", "code": "UNAVAILABLE", "count": 2}
    result = _run(
        tmp_path,
        _seed([_ticket("in_progress", "Sample task")]),
        ["fire", "fire"],
        legacy=True,
        failures=[unavailable],
    )
    for label in ("first", "fire#0"):  # still waiting: the skeleton, no error, no content yet
        assert result[label]["skeleton"] and "Sample task" not in result[label]["text"]
        assert "Couldn't" not in result[label]["text"]
    assert not result["fire#1"]["skeleton"] and "Sample task" in result["fire#1"]["text"]
    assert result["first"]["timers"] == 1  # a failed or finished first read arms the next one


def test_repeated_failures_say_the_board_could_not_be_reached_without_naming_a_cause(
    tmp_path: Path,
) -> None:
    failing = {"method": "tickets.v1.summary", "code": "UNAVAILABLE", "count": 9}
    result = _run(
        tmp_path,
        _seed([_ticket("open", "Sample")]),
        ["fire", "fire", "fire"],
        legacy=True,
        failures=[failing],
    )
    final = result["fire#2"]
    assert "Couldn't reach the board" in final["text"] and "Try again" in final["text"]
    assert "Home tab" not in final["text"] and "hidden" not in final["text"]
    assert final["timers"] == 1
    assert final["delays"] == [2000, 4000, 8000, 15000]  # the retry backoff, in order


def test_with_the_visibility_api_a_hidden_page_reads_nothing_and_a_shown_one_reads_again(
    tmp_path: Path,
) -> None:
    result = _run(
        tmp_path,
        _seed([_ticket("in_progress", "Sample task")]),
        [
            "hostHide",
            "fire",
            {"host": {"hidden": False}},
            "fire",
        ],
    )
    first = result["first"]
    assert "Sample task" in first["text"] and first["reads"] >= 2
    hidden = result["hostHide#0"]
    assert hidden["reads"] == first["reads"] and hidden["text"] == first["text"]
    quiet = result["fire#1"]
    assert (
        quiet["reads"] == first["reads"]
        and quiet["timers"] == 0
        and "Couldn't" not in quiet["text"]
    )
    shown = result["host#2"]
    assert shown["reads"] > first["reads"], "showing the page reads again"
    assert "Sample task" in shown["text"] and shown["timers"] == 1


def test_hiding_the_page_during_the_first_read_is_quiet_and_recovers_when_shown(
    tmp_path: Path,
) -> None:
    result = _run(
        tmp_path,
        _seed([_ticket("in_progress", "Sample task")]),
        ["hostHide", {"wait": 800}, "hostShow", {"wait": 1500}],
        latency_ms=300,
    )
    assert result["first"]["skeleton"]  # the first read is still pending
    refused = result["wait#1"]  # answered while hidden: refused, no error, nothing scheduled
    assert refused["skeleton"] and "Couldn't" not in refused["text"] and refused["timers"] == 0
    shown = result["wait#3"]
    assert "Sample task" in shown["text"] and "Couldn't" not in shown["text"]
    assert shown["timers"] == 1


def test_hiding_during_an_older_page_read_is_no_failure_and_a_real_failure_clears_on_refresh(
    tmp_path: Path,
) -> None:
    items = [_ticket("open", f"Sample ticket {n}") for n in range(50)]
    items.append(_ticket("open", "Sample old question", needsInput=True))
    hidden = _run(
        tmp_path,
        _seed(items),
        [
            {"host": {"latencyMs": 300}},
            {"click": "Check older tickets"},
            "hostHide",
            {"wait": 800},
            "hostShow",
            {"wait": 1500},
            {"click": "Check older tickets"},
            {"wait": 1500},
        ],
    )
    refused = hidden["wait#3"]
    assert "Couldn't load, try again" not in refused["text"]
    assert "Check older tickets" in refused["text"]
    assert "Sample old question" in hidden["wait#7"]["text"]
    broken = {"method": "tickets.v1.list", "code": "UNAVAILABLE", "count": 1}
    failed = _run(
        tmp_path,
        _seed(items),
        [{"host": {"failures": [broken]}}, {"click": "Check older tickets"}, "fire"],
    )
    assert "Couldn't load, try again" in failed["click#1"]["text"]
    assert "Couldn't load, try again" not in failed["fire#2"]["text"]
    refused = {"method": "tickets.v1.list", "code": "INVALID_ARGUMENT", "count": 1}
    terminal = _run(
        tmp_path,
        _seed(items),
        [{"host": {"failures": [refused]}}, {"click": "Check older tickets"}],
    )["click#1"]
    assert (
        "won't keep trying" in terminal["text"]
        and "Couldn't load, try again" not in terminal["text"]
    )
    later = _run(
        tmp_path,
        _seed(items),
        [{"host": {"failures": [refused]}}, {"click": "Check older tickets"}, "fire"],
    )
    assert later["fire#2"]["reads"] == later["click#1"]["reads"], (
        "no refresh after a terminal error"
    )
    assert later["fire#2"]["timers"] == 0


def test_a_summary_that_arrives_after_the_page_is_hidden_starts_no_more_reads(
    tmp_path: Path,
) -> None:
    items = [_ticket("in_progress", "Sample task")]
    result = _run(
        tmp_path,
        _seed(items),
        ["hide", {"wait": 800}, "show", {"wait": 800}],
        legacy=True,  # the document is the only visibility source; the host stays active
        latency_ms=300,
    )
    assert result["first"]["skeleton"] and result["first"]["reads"] == 1
    paused = result["wait#1"]
    assert paused["reads"] == 1, "the summary answered, but no stage read started while hidden"
    assert paused["skeleton"] and "Couldn't" not in paused["text"] and paused["timers"] == 0
    shown = result["wait#3"]
    assert "Sample task" in shown["text"] and shown["reads"] > 1


def test_a_page_hidden_from_the_start_waits_without_an_error_and_reads_when_shown(
    tmp_path: Path,
) -> None:
    result = _run(
        tmp_path,
        _seed([_ticket("in_progress", "Sample task")], hidden=True),
        [{"host": {"hidden": False}}],
    )
    assert result["first"]["skeleton"] and result["first"]["reads"] == 0
    assert "Couldn't" not in result["first"]["text"]
    assert "Sample task" in result["host#0"]["text"]


def test_without_the_visibility_api_a_failed_read_recovers_when_the_document_is_shown(
    tmp_path: Path,
) -> None:
    failing = {"method": "tickets.v1.summary", "code": "UNAVAILABLE", "count": 1}
    result = _run(
        tmp_path,
        _seed([_ticket("in_progress", "Sample task")]),
        ["hide", "show"],
        legacy=True,
        failures=[failing],
    )
    assert "Sample task" in result["show#1"]["text"]
