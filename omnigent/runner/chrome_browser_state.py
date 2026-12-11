"""Host-wide state file for the host-owned Chrome browser.

The host writes ``<data_dir>/chrome-browser/state.json``; runners read it to
learn the Chrome's port, profile and setup state, and record which session
owns which tabs. Every change goes through :func:`update_state`, which holds a
lock file so the host and several runners can each read, change and write the
file without losing each other's changes. Readers never see a partial file:
writes go to a temporary file that replaces the old one.

A missing or unreadable file reads as the empty state, so a runner started
before the host's first write, or against a file from a newer version, still
works.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Final

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, ValidationError

_logger = logging.getLogger(__name__)

CHROME_BROWSER_STATE_FILE_ENV: Final[str] = "OMNIGENT_CHROME_BROWSER_STATE_FILE"

CHROME_BROWSER_DIR_NAME: Final[str] = "chrome-browser"
STATE_FILE_NAME: Final[str] = "state.json"
# Beside the state file, present while host-owned Chrome is turned off. A file of its own, as
# runners rewrite the state file and older ones drop unknown fields. Like the state file it is
# the profile's, so hosts sharing a data folder share it; see docs/chrome-browser.md.
TURNED_OFF_FILE_NAME: Final[str] = "turned-off"
# Beside the state file: how each session's new-tab requests ended. A file of its own for the
# same reason, as an older runner rewriting the state file would drop them.
TAB_REQUESTS_FILE_NAME: Final[str] = "tab-requests.json"

# Values of ChromeBrowserSetup.state. Kept as plain strings so an older reader
# accepts a state a newer host adds.
SETUP_IDLE: Final[str] = "idle"
SETUP_RUNNING: Final[str] = "setting_up"
SETUP_FAILED: Final[str] = "setup_failed"

_LOCK_TIMEOUT_S: Final[float] = 10.0

# What ChromeBrowserState.tab_owner returns for a tab being closed: no session can claim it.
CLOSING_TAB_OWNER: Final[str] = "<closing>"

# Answered new-tab requests kept per session; a viewer asks again only for requests a lost
# connection left unanswered, which are recent.
MAX_TAB_REQUESTS: Final[int] = 100
# Sessions whose answers the request file keeps, the most recently answered: an older host never
# clears a stopped session's. A session dropped here gets a new tabs generation, which its viewers
# take as its tabs lost, so keep this well above the sessions a host shows at once.
MAX_TAB_REQUEST_SESSIONS: Final[int] = 200


class ChromeBrowserSetup(BaseModel):
    """The host's profile-setup progress, as runners show it in the tab."""

    model_config = ConfigDict(extra="ignore")

    state: str = SETUP_IDLE
    # Session that started the running or last failed setup.
    started_by_session: str | None = None
    # Fixed, user-facing reason or progress text; never a page URL.
    message: str | None = None
    # The running setup finishes when its window closes, so the tab says to close it.
    close_when_done: bool = False


class TabRequestAnswer(BaseModel):
    """How one new-tab request ended."""

    model_config = ConfigDict(extra="ignore")

    request_id: str
    # The tab (DevTools target id) it opened; None when none did.
    tab_id: str | None = None


class ChromeTabRequests(BaseModel):
    """How a session's new-tab requests ended, by the viewer's request id."""

    model_config = ConfigDict(extra="ignore")

    # Oldest first, which decides what is dropped: a list, as saving sorts an object's keys.
    answers: list[TabRequestAnswer] = Field(default_factory=list)
    # When the latest answer came (seconds since the epoch), which decides which sessions stay.
    answered_at: float = 0.0
    # Names this generation of the session's tabs. Forgotten with the answers when the host
    # drops the session's tabs, as on a Stop or a Chrome restart, so a new one tells viewers
    # their tabs were lost rather than closed.
    generation: str | None = None

    @property
    def opened(self) -> dict[str, str]:
        """Request id -> the tab it opened."""
        return {a.request_id: a.tab_id for a in self.answers if a.tab_id is not None}

    @property
    def failed(self) -> list[str]:
        """Requests no tab opened for."""
        return [a.request_id for a in self.answers if a.tab_id is None]

    def answered(self, request_id: str) -> bool:
        """Whether *request_id* has ended, either way."""
        return any(a.request_id == request_id for a in self.answers)

    def with_answer(self, request_id: str, tab_id: str | None) -> ChromeTabRequests:
        """These requests with *request_id* opened as *tab_id*, or failed when it is None."""
        kept = [a for a in self.answers if a.request_id != request_id]
        kept.append(TabRequestAnswer(request_id=request_id, tab_id=tab_id))
        return ChromeTabRequests(
            answers=kept[-MAX_TAB_REQUESTS:], answered_at=time.time(), generation=self.generation
        )

    def with_generation(self) -> ChromeTabRequests:
        """These requests, named a generation if they have none yet."""
        if self.generation is not None:
            return self
        return self.model_copy(update={"generation": uuid.uuid4().hex, "answered_at": time.time()})


class ChromeTabRequestsFile(BaseModel):
    """Contents of ``tab-requests.json``."""

    model_config = ConfigDict(extra="ignore")

    # Session id -> how its viewers' new-tab requests ended. Dropped with the session's tabs:
    # a request whose tab is gone with them is opened again when asked again.
    sessions: dict[str, ChromeTabRequests] = Field(default_factory=dict)

    def keep_recent_sessions(self) -> None:
        """Keep only the :data:`MAX_TAB_REQUEST_SESSIONS` sessions answered most recently."""
        if len(self.sessions) <= MAX_TAB_REQUEST_SESSIONS:
            return
        recent = sorted(self.sessions, key=lambda session: self.sessions[session].answered_at)
        for session in recent[: len(self.sessions) - MAX_TAB_REQUEST_SESSIONS]:
            del self.sessions[session]


class ChromeBrowserState(BaseModel):
    """Contents of ``state.json``."""

    model_config = ConfigDict(extra="ignore")

    # Loopback DevTools port, chosen once and reused on every launch.
    port: int | None = None
    # Chrome profile folder name inside the user-data folder, e.g. "Profile 1",
    # recorded once setup has moved the account into it.
    profile_directory: str | None = None
    # ISO-8601 UTC time setup last finished.
    setup_completed_at: str | None = None
    setup: ChromeBrowserSetup = Field(default_factory=ChromeBrowserSetup)
    # Why the host could not start Chrome, for the tab to show; None when running.
    launch_error: str | None = None
    # Session id -> ids of the Chrome tabs (DevTools target ids) it owns.
    tabs: dict[str, list[str]] = Field(default_factory=dict)
    # Tabs of ended sessions whose close Chrome hasn't confirmed yet.
    closing_tabs: list[str] = Field(default_factory=list)
    # Session id -> the runner that last showed its tabs, which may serve several sessions.
    session_runners: dict[str, str] = Field(default_factory=dict)

    def tab_owner(self, target_id: str) -> str | None:
        """Return the session that owns *target_id*, :data:`CLOSING_TAB_OWNER`, or None."""
        if target_id in self.closing_tabs:
            return CLOSING_TAB_OWNER
        for session_id, target_ids in self.tabs.items():
            if target_id in target_ids:
                return session_id
        return None


def chrome_browser_dir(data_dir: Path) -> Path:
    """Return ``<data_dir>/chrome-browser``."""
    return data_dir / CHROME_BROWSER_DIR_NAME


def state_file_path(data_dir: Path) -> Path:
    """Return ``<data_dir>/chrome-browser/state.json``."""
    return chrome_browser_dir(data_dir) / STATE_FILE_NAME


def read_state(path: Path) -> ChromeBrowserState:
    """Read *path*; a missing, unreadable or invalid file reads as empty."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ChromeBrowserState()
    except OSError as exc:
        _logger.warning("Cannot read Chrome browser state file %s: %s", path, exc)
        return ChromeBrowserState()
    try:
        return ChromeBrowserState.model_validate_json(raw)
    except ValidationError:
        _logger.warning("Ignoring invalid Chrome browser state file %s", path)
        return ChromeBrowserState()


def write_state(path: Path, state: ChromeBrowserState) -> None:
    """Replace *path* with *state* atomically, readable only by its owner.

    Callers that change existing state should use :func:`update_state`, which
    also holds the lock.
    """
    _write_model(path, state)


def _write_model(path: Path, model: BaseModel) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(model.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


def update_state(path: Path, change: Callable[[ChromeBrowserState], None]) -> ChromeBrowserState:
    """Read *path*, apply *change* to the state in place, and write it back.

    Holds ``<path>.lock`` for the whole read-change-write so concurrent writers
    don't drop each other's changes. Returns the state as written.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=_LOCK_TIMEOUT_S):
        state = read_state(path)
        change(state)
        write_state(path, state)
        return state


def tab_requests_path(state_file: Path) -> Path:
    """Return the new-tab request file beside *state_file*."""
    return state_file.parent / TAB_REQUESTS_FILE_NAME


def read_tab_requests(state_file: Path) -> ChromeTabRequestsFile:
    """Read the request file beside *state_file*; missing or invalid reads as empty.

    :raises OSError: The file is there but can't be read now. Unlike the state file's, its
        answers can't be read as none: a request asked again would open a second tab.
    """
    path = tab_requests_path(state_file)
    try:
        return ChromeTabRequestsFile.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ChromeTabRequestsFile()
    except (UnicodeDecodeError, ValidationError) as exc:
        _logger.warning("Ignoring invalid Chrome browser tab requests %s: %s", path, exc)
        return ChromeTabRequestsFile()


def update_tab_requests(
    state_file: Path, change: Callable[[ChromeTabRequestsFile], None]
) -> ChromeTabRequestsFile:
    """Read the request file beside *state_file*, apply *change* in place, and write it back.

    :raises OSError: The file can't be read now; it is left as it is.
    """
    path = tab_requests_path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=_LOCK_TIMEOUT_S):
        requests = read_tab_requests(state_file)
        change(requests)
        _write_model(path, requests)
        return requests


def forget_tab_requests(state_file: Path) -> None:
    """Empty the request file beside *state_file*, as when every tab it names is gone.

    Written without reading it, so a file that can't be read is emptied too.
    """
    path = tab_requests_path(state_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(str(path) + ".lock", timeout=_LOCK_TIMEOUT_S):
        _write_model(path, ChromeTabRequestsFile())


def host_chrome_turned_off(state_file: Path | None) -> bool:
    """Whether the host turned off the Chrome whose state file is *state_file*.

    A runner checks this before each use of the host-owned Chrome, since the
    address it was started with stays in its environment after Chrome stops.
    """
    return state_file is not None and (state_file.parent / TURNED_OFF_FILE_NAME).exists()


def record_host_chrome_turned_off(state_file: Path, turned_off: bool) -> None:
    """Record that the host turned its Chrome off, or is starting it again.

    :raises OSError: The marker couldn't be written or removed.
    """
    marker = state_file.parent / TURNED_OFF_FILE_NAME
    if turned_off:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    else:
        marker.unlink(missing_ok=True)
