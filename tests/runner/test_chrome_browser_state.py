"""Tests for the host-wide Chrome browser state file."""

from __future__ import annotations

import json
import stat
import threading
from pathlib import Path

import pytest

from omnigent.runner.chrome_browser_state import (
    CLOSING_TAB_OWNER,
    MAX_TAB_REQUESTS,
    SETUP_RUNNING,
    ChromeBrowserSetup,
    ChromeBrowserState,
    ChromeTabRequests,
    host_chrome_turned_off,
    read_state,
    record_host_chrome_turned_off,
    state_file_path,
    update_state,
    write_state,
)


def test_state_file_path_is_under_chrome_browser_dir(tmp_path: Path) -> None:
    assert state_file_path(tmp_path) == tmp_path / "chrome-browser" / "state.json"


def test_round_trip_keeps_every_field(tmp_path: Path) -> None:
    path = state_file_path(tmp_path)
    state = ChromeBrowserState(
        port=45123,
        profile_directory="Profile 1",
        setup_completed_at="2026-12-01T10:00:00Z",
        setup=ChromeBrowserSetup(
            state=SETUP_RUNNING, started_by_session="session-a", message="Signing in"
        ),
        launch_error=None,
        tabs={"session-a": ["TAB1", "TAB2"]},
        closing_tabs=["TAB3"],
        session_runners={"session-a": "runner-1"},
        tab_requests={"session-a": ChromeTabRequests(opened={"r1": "TAB1"}, failed=["r2"])},
    )

    write_state(path, state)

    assert read_state(path) == state
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".state.json.")]


@pytest.mark.parametrize(
    "contents",
    [None, "", "{not json", "[]", '{"port": "not a number"}', '{"tabs": {"s": "TAB"}}'],
    ids=["missing", "empty", "malformed", "array", "bad-port", "bad-tabs"],
)
def test_unusable_file_reads_as_empty_state(tmp_path: Path, contents: str | None) -> None:
    path = tmp_path / "state.json"
    if contents is not None:
        path.write_text(contents)

    assert read_state(path) == ChromeBrowserState()


def test_unknown_fields_and_setup_states_are_kept_readable(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"port": 9, "future_field": 1, "setup": {"state": "new"}}))

    state = read_state(path)

    assert state.port == 9
    assert state.setup.state == "new"


def test_tab_owner_finds_the_owning_session() -> None:
    state = ChromeBrowserState(tabs={"a": ["T1"], "b": ["T2", "T3"]}, closing_tabs=["T4"])

    assert state.tab_owner("T3") == "b"
    assert state.tab_owner("T4") == CLOSING_TAB_OWNER
    assert state.tab_owner("T9") is None


def test_update_state_creates_the_file_and_returns_what_it_wrote(tmp_path: Path) -> None:
    path = state_file_path(tmp_path)

    written = update_state(path, lambda state: setattr(state, "port", 45123))

    assert written.port == 45123
    assert read_state(path).port == 45123


def test_concurrent_updates_do_not_lose_changes(tmp_path: Path) -> None:
    path = state_file_path(tmp_path)
    write_state(path, ChromeBrowserState(port=1))

    def add_tab(session_id: str) -> None:
        def append_tab(state: ChromeBrowserState) -> None:
            tabs = state.tabs.setdefault(session_id, [])
            tabs.append(f"TAB{len(tabs)}")

        for _ in range(20):
            update_state(path, append_tab)

    threads = [threading.Thread(target=add_tab, args=(f"s{n}",)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    state = read_state(path)
    assert state.port == 1
    assert {session: len(tabs) for session, tabs in state.tabs.items()} == {
        f"s{n}": 20 for n in range(4)
    }


def test_turning_host_chrome_off_survives_any_runners_rewrite_of_the_state(
    tmp_path: Path,
) -> None:
    """The marker isn't in the state file, which runners, older ones too, rewrite whole."""
    path = tmp_path / "state.json"
    write_state(path, ChromeBrowserState(port=45123, tabs={"session-a": ["TAB1"]}))
    assert not host_chrome_turned_off(path)
    assert not host_chrome_turned_off(None)

    record_host_chrome_turned_off(path, True)
    # A runner's ownership update after the disable, and one written by an older schema.
    update_state(path, lambda state: state.tabs.update({"session-b": ["TAB2"]}))
    path.write_text(json.dumps({"port": 45123, "tabs": {}}), encoding="utf-8")
    assert host_chrome_turned_off(path)
    assert read_state(path).port == 45123

    record_host_chrome_turned_off(path, False)
    assert not host_chrome_turned_off(path)
    record_host_chrome_turned_off(path, False)


def test_a_request_answer_replaces_its_earlier_one_and_old_answers_are_dropped() -> None:
    requests = ChromeTabRequests().with_answer("r1", None).with_answer("r1", "TAB1")
    assert requests == ChromeTabRequests(opened={"r1": "TAB1"})
    assert requests.answered("r1")
    assert not requests.answered("r2")

    for index in range(MAX_TAB_REQUESTS + 5):
        requests = requests.with_answer(f"o{index}", f"TAB{index}").with_answer(f"f{index}", None)

    assert len(requests.opened) == len(requests.failed) == MAX_TAB_REQUESTS
    assert "r1" not in requests.opened
    assert requests.failed[-1] == f"f{MAX_TAB_REQUESTS + 4}"
