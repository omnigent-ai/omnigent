"""Tests for the host-wide Chrome browser state file."""

from __future__ import annotations

import json
import stat
import threading
from pathlib import Path

import pytest

from omnigent.runner.chrome_browser_state import (
    CLOSING_TAB_OWNER,
    MAX_TAB_REQUEST_SESSIONS,
    MAX_TAB_REQUESTS,
    SETUP_RUNNING,
    ChromeBrowserSetup,
    ChromeBrowserState,
    ChromeTabRequests,
    ChromeTabRequestsFile,
    forget_tab_requests,
    host_chrome_turned_off,
    read_state,
    read_tab_requests,
    record_host_chrome_turned_off,
    state_file_path,
    tab_requests_path,
    update_state,
    update_tab_requests,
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


def test_the_oldest_answers_are_dropped_first_across_saves(tmp_path: Path) -> None:
    state_file = state_file_path(tmp_path)

    def answer(request_id: str, tab_id: str | None) -> None:
        def change(requests: ChromeTabRequestsFile) -> None:
            session = requests.sessions.get("session-a", ChromeTabRequests())
            requests.sessions["session-a"] = session.with_answer(request_id, tab_id)

        update_tab_requests(state_file, change)

    # Ids whose order sorts the other way to the order they were answered in, saved each time.
    for index in reversed(range(MAX_TAB_REQUESTS + 5)):
        answer(f"r{index:03d}", None if index % 2 else f"TAB{index}")

    # A later answer replaces a request's earlier one, and moves it to the newest.
    answer("r050", "TAB-again")

    session = read_tab_requests(state_file).sessions["session-a"]
    assert [each.request_id for each in session.answers].count("r050") == 1
    assert session.answers[-1].request_id == "r050"
    assert session.opened["r050"] == "TAB-again"
    assert session.answered("r050")
    assert not session.answered("r999")
    assert len(session.answers) == MAX_TAB_REQUESTS
    # The five answered first are the ones gone; the newest stays.
    kept = {each.request_id for each in session.answers}
    assert not kept & {f"r{index:03d}" for index in range(MAX_TAB_REQUESTS, MAX_TAB_REQUESTS + 5)}
    assert session.opened["r000"] == "TAB0"


def test_an_older_runner_rewriting_the_state_keeps_the_request_answers(tmp_path: Path) -> None:
    state_file = state_file_path(tmp_path)
    update_tab_requests(
        state_file,
        lambda requests: requests.sessions.update(
            {"session-a": ChromeTabRequests().with_answer("r1", "TAB1")}
        ),
    )

    # An older runner knows only the state file's own fields, and rewrites all of it.
    write_state(state_file, ChromeBrowserState(tabs={"session-b": ["TAB2"]}))

    assert read_tab_requests(state_file).sessions["session-a"].opened == {"r1": "TAB1"}


def test_the_request_file_keeps_the_sessions_answered_most_recently() -> None:
    requests = ChromeTabRequestsFile()
    for index in range(MAX_TAB_REQUEST_SESSIONS + 3):
        requests.sessions[f"session-{index}"] = ChromeTabRequests(answered_at=float(index))
    # Answered last, though its id sorts first.
    requests.sessions["session-0"] = ChromeTabRequests(answered_at=1e9)

    requests.keep_recent_sessions()

    assert len(requests.sessions) == MAX_TAB_REQUEST_SESSIONS
    assert "session-0" in requests.sessions
    assert not {"session-1", "session-2", "session-3"} & requests.sessions.keys()


def test_an_unreadable_request_file_is_not_read_as_empty_nor_written_over_but_can_be_emptied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_file = tmp_path / "state.json"
    answered = ChromeTabRequests().with_answer("r1", "t1")
    update_tab_requests(state_file, lambda requests: requests.sessions.update(s=answered))
    requests_file = tab_requests_path(state_file)
    real_read_text = Path.read_text

    def unreadable(self: Path, *args: object, **kwargs: object) -> str:
        if self == requests_file:
            raise PermissionError("the disk is busy")
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(OSError):
        read_tab_requests(state_file)
    with pytest.raises(OSError):
        update_tab_requests(state_file, lambda requests: requests.sessions.clear())
    monkeypatch.undo()
    assert read_tab_requests(state_file).sessions["s"].opened == {"r1": "t1"}

    # As when Chrome restarts: every answer goes, unreadable or not.
    monkeypatch.setattr(Path, "read_text", unreadable)
    forget_tab_requests(state_file)
    monkeypatch.undo()
    assert read_tab_requests(state_file).sessions == {}


@pytest.mark.parametrize("contents", [b"not json", b"\xff\xfe not text"], ids=["json", "text"])
def test_a_request_file_with_invalid_contents_reads_as_empty(
    tmp_path: Path, contents: bytes
) -> None:
    state_file = tmp_path / "state.json"
    tab_requests_path(state_file).write_bytes(contents)

    assert read_tab_requests(state_file) == ChromeTabRequestsFile()
