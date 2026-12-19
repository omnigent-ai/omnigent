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
    match = re.search(r"<script>(.*)</script>", PAGE.read_text(), re.DOTALL)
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


def test_a_populated_board_holds_each_ticket_in_its_section_and_show_more_and_fewer_work(
    tmp_path: Path,
) -> None:
    items = [
        _ticket("in_progress", f"Work {n}", updatedAgoSeconds=100 * (n + 1)) for n in range(8)
    ]
    items[0]["needsInput"] = True  # also matches "In progress", which skips what is already shown
    items += [
        _ticket(
            "review", "Sample in review", updatedAgoSeconds=150
        ),  # Factory's default Review stage
        _ticket("open", "Open question", needsInput=True, updatedAgoSeconds=50),
        _ticket("open", "Open plain", updatedAgoSeconds=60),
        _ticket("done", "Recent done", updatedAgoSeconds=3600),
        _ticket("done", "Old done", updatedAgoSeconds=86400 * 30),
    ]
    seen = _run(tmp_path, _seed(items), [{"click": "Show 2 more"}, {"click": "Show fewer"}])
    first = seen["first"]
    assert first["tiles"] == ["2 Open", "8 Working", "1 Review", "2 Done"]
    assert not first["skeleton"] and first["timers"] == 1  # loaded; the next refresh is armed
    needs, progress, opened, shipped = first["sectionTexts"]
    assert "Work 0" in needs and "Open question" in needs and "Question open" in needs
    assert "Work 0" not in progress and "Work 1" in progress  # shown above, so skipped here
    assert "Sample in review" in progress  # the Review stage counts as in progress
    assert "Show 2 more" in progress  # eight match; six are shown
    assert "Open question" not in opened and "Open plain" in opened
    assert "Recent done" in shipped and "Old done" not in shipped
    more, fewer = seen["click#0"], seen["click#1"]
    assert more["rows"] == first["rows"] + 2 and "Show fewer" in more["text"]
    assert "Show 2 more" in fewer["text"] and fewer["rows"] == first["rows"]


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
    # The default sections already query all nine stages, as on a large board.
    seen = _run(tmp_path, seed)["first"]
    assert "Couldn't reach" not in seen["text"] and not seen["skeleton"]
    assert len(seen["tiles"]) == 9
    assert seen["reads"] == 10  # the summary and nine stage lists


def test_a_stage_with_more_than_one_page_is_never_reported_as_all_clear(tmp_path: Path) -> None:
    # 51 tickets: the only open question is the oldest-created one, beyond the 50 that are read.
    items = [_ticket("open", f"Sample ticket {n}") for n in range(50)]
    items.append(_ticket("open", "Sample old question", needsInput=True))
    seen = _run(tmp_path, _seed(items))["first"]
    needs, progress, opened, shipped = seen["sectionTexts"]
    for text in (needs, opened):  # the sections that read the stage with more behind it
        assert "Only the newest 50 tickets per stage are checked here." in text
        assert "The Board has the rest." in text
    assert "all caught up" not in needs and "Needs you 0+" in needs  # the + says it was partial
    assert "Open 50+" in opened
    assert "Nothing in progress" in progress and "Nothing shipped" in shipped  # complete reads
    assert "Check older" not in seen["text"] and seen["reads"] == 5  # one page per stage, no more
    # A section whose stages are all complete still says it is complete.
    complete = _run(tmp_path, _seed([_ticket("in_progress", "Sample task")]))["first"]
    assert (
        "You're all caught up" in complete["text"] and "Board has the rest" not in complete["text"]
    )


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


def test_a_read_interrupted_by_hiding_is_dropped_and_retried_with_the_last_board_kept(
    tmp_path: Path,
) -> None:
    items = [
        _ticket("in_progress", "Old board task"),
        _ticket("done", "Sample shipped", updatedAgoSeconds=3600),  # the last stage read
    ]
    interrupted = {"stages": STAGES, "items": [_ticket("in_progress", "Interrupted task")]}
    fresh = {
        "stages": STAGES,
        "items": [
            _ticket("in_progress", "Fresh task"),
            _ticket("done", "Fresh shipped", updatedAgoSeconds=60),
        ],
    }
    result = _run(
        tmp_path,
        _seed(items),
        [
            {"host": {"latencyMs": 300}},
            {"host": {"tickets": interrupted}},  # what the dropped read will be answered with
            "fire",  # a refresh starts: its summary and first three stage reads are in flight
            {"wait": 400},
            "hide",
            {"wait": 700},  # the stage reads answer with the interrupted data while hidden
            {"host": {"tickets": fresh}},
            "show",
            {"wait": 2500},
        ],
    )
    for step in result.values():  # the interrupted values are never published, at any point
        assert "Interrupted" not in step["text"]
    before = result["first"]
    assert "Old board task" in before["text"]
    hidden = result["wait#5"]
    assert hidden["text"] == before["text"], "nothing partial was published; the last board stays"
    assert not hidden["skeleton"] and hidden["timers"] == 0
    final = result["wait#8"]
    assert "Fresh task" in final["text"] and "Fresh shipped" in final["text"]
    assert "Old board task" not in final["text"] and "Couldn't" not in final["text"]
    assert final["reads"] >= hidden["reads"] + 5, "showing the page started a fresh whole read"
    assert final["timers"] == 1

    # Hidden and shown again while stage reads are pending: the read that overlapped the hide is
    # dropped once it settles, and a fresh whole read starts by itself, with no timer fired.
    quick = _run(
        tmp_path,
        _seed(items),
        [{"host": {"latencyMs": 300}}, "fire", {"wait": 400}, "hide", "show", {"wait": 2500}],
    )
    pending = quick["show#4"]
    assert pending["text"] == quick["first"]["text"] and "Couldn't" not in pending["text"]
    settled = quick["wait#5"]
    # The dropped read starts four requests (five if a stage read began before the hide); the
    # fresh whole read is five more.
    assert settled["reads"] >= quick["first"]["reads"] + 9, (
        "the dropped read and a fresh whole one"
    )
    assert "Sample shipped" in settled["text"] and "Couldn't" not in settled["text"]
    assert not settled["skeleton"] and settled["timers"] == 1


def test_a_transient_failure_after_a_good_board_keeps_it_with_a_notice_that_clears(
    tmp_path: Path,
) -> None:
    failing = {"method": "tickets.v1.summary", "code": "UNAVAILABLE", "count": 3}
    result = _run(
        tmp_path,
        _seed([_ticket("in_progress", "Sample task")]),
        [{"host": {"failures": [failing]}}, "fire", "fire", "fire", "fire"],
    )
    for label in ("fire#1", "fire#2", "fire#3"):
        assert "Sample task" in result[label]["text"], "the last board stays on screen"
    assert (
        "Couldn't refresh the board" not in result["fire#2"]["text"]
    )  # still within the quiet tries
    assert "Couldn't refresh the board" in result["fire#3"]["text"]
    assert "Couldn't refresh the board" not in result["fire#4"]["text"]
    assert "Sample task" in result["fire#4"]["text"]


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
