"""Live view of a Chrome reachable from the runner over the DevTools protocol.

The runner's operator points ``OMNIGENT_CHROME_BROWSER_CDP_URL`` at a Chrome
started with ``--remote-debugging-port`` on the runner's own machine. A viewer
attaches over a WebSocket and gets that Chrome's page as a stream of JPEG
frames, and sends back pointer, keyboard and navigation messages.

Wire protocol, viewer side:

- Binary, runner to viewer: one frame, see :func:`encode_frame`.
- Text JSON, runner to viewer: ``ready``, ``state``, ``notice``, ``profile``. A
  ``notice`` about a ``select_tab``, ``new_tab`` or ``close_tab`` the runner
  couldn't carry out says so in ``failed_tab_action``, with the tab's ``tab_id``.
- Text JSON, viewer to runner: ``frame_ack``, ``resize``, ``mouse``, ``key``,
  ``text``, ``navigate``, ``back``, ``forward``, ``reload``, ``select_tab``,
  ``new_tab``, ``close_tab``. ``resize`` gives the page's size in CSS pixels
  and, optionally, the viewer's ``device_scale_factor``, which caps frames at
  that many pixels per CSS pixel.

``ready`` carries ``tab_controls: true`` so a viewer knows this runner opens and
closes tabs; an older runner omits it and ignores those messages.

A ``new_tab`` may carry a ``request_id``. The runner records how each such request
ended, for the session, and lists them in ``ready`` and every ``state``:
``opened_requests`` maps a request id to the tab it opened, ``failed_requests``
lists the ones no tab opened for. A request asked again with the same id opens no
second tab, so a viewer that lost its connection before hearing the answer just
asks again. ``ready`` carries ``tab_requests: true`` once a runner does this.

A read-only viewer gets frames and state. Of what it sends, only ``frame_ack``
and ``resize`` are used, and its ``resize`` only caps its own frames, never the
page's size.

When the host owns Chrome it also sets ``OMNIGENT_CHROME_BROWSER_STATE_FILE``,
and each session works in its own tabs, recorded in that file: a session
claims the tabs no session owns when it attaches, opens a blank tab when it
has none, and gets the tabs its own tabs open. It lists, opens and closes only
its own tabs. Without a state file every viewer sees every tab.

The session's agent drives the same tabs (``chrome_browser_agent``): it acts in
the tab the session's viewer shows, and while it does, the viewer's input to
that tab is dropped so the two don't interleave.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Protocol
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import FastAPI, Query, WebSocket

from omnigent.runner.chrome_browser_profile import (
    ChromeBrowserProfileSetup,
    ProfileStateReader,
    ProfileStatus,
    configured_profile_setup,
    profile_status,
)
from omnigent.runner.chrome_browser_state import (
    CHROME_BROWSER_STATE_FILE_ENV,
    CLOSING_TAB_OWNER,
    SETUP_RUNNING,
    ChromeBrowserState,
    ChromeTabRequests,
    ChromeTabRequestsFile,
    host_chrome_turned_off,
    read_state,
    read_tab_requests,
    tab_requests_path,
    update_state,
    update_tab_requests,
)
from omnigent.runner.identity import RUNNER_ID_ENV_VAR

_logger = logging.getLogger(__name__)

CHROME_BROWSER_CDP_URL_ENV: Final[str] = "OMNIGENT_CHROME_BROWSER_CDP_URL"

# Application close codes; the web pane stops on "not configured" and retries the rest.
WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED: Final[int] = 4404
WS_CLOSE_CHROME_BROWSER_PAGE_GONE: Final[int] = 4405
WS_CLOSE_CHROME_BROWSER_UNREACHABLE: Final[int] = 4502
# The host is signing its Chrome profile in; the pane retries until setup ends.
WS_CLOSE_CHROME_BROWSER_SETTING_UP: Final[int] = 4409

_LOOPBACK_HOSTS: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})
_DISCOVERY_TIMEOUT_S: Final[float] = 5.0
_COMMAND_TIMEOUT_S: Final[float] = 10.0
# Chrome sends screencast frames base64-encoded inside one JSON message.
_CDP_MAX_MESSAGE_BYTES: Final[int] = 64 * 1024 * 1024

_JPEG_QUALITY: Final[int] = 70
# At 2x a JPEG artefact covers a quarter of the screen area, so dense frames compress harder.
_DENSE_JPEG_QUALITY: Final[int] = 50
# Queued after a screencast starts; frames ahead of it belong to the screencast it replaced.
_SCREENCAST_STARTED_EVENT: Final[str] = "omnigent.screencastStarted"
# A screencast change Chrome refused outside a viewer's request is retried this often.
_RECONCILE_RETRY_S: Final[float] = 0.5
_RECONCILE_RETRIES: Final[int] = 3
# Frames a viewer may hold unacknowledged before newer ones replace the waiting one.
_MAX_FRAMES_IN_FLIGHT: Final[int] = 2
_FRAME_ACK_TIMEOUT_S: Final[float] = 2.0
# How often an attached viewer re-checks the host's Chrome browser state file.
_PROFILE_STATE_POLL_S: Final[float] = 1.0

_MIN_VIEWPORT: Final[int] = 200
_MAX_VIEWPORT_WIDTH: Final[int] = 3840
_MAX_VIEWPORT_HEIGHT: Final[int] = 2160
# Pixels per CSS pixel a viewer may ask frames to carry.
_MIN_DEVICE_SCALE_FACTOR: Final[float] = 1.0
# The host launches headless Chrome at this scale; a screencast never exceeds Chrome's own.
MAX_DEVICE_SCALE_FACTOR: Final[float] = 2.0
# Pixels per frame, a 4K screen's worth; a larger pane gets a lower density.
_MAX_FRAME_PIXELS: Final[int] = 3840 * 2160
_MAX_COORDINATE: Final[float] = 100_000.0
_MAX_KEY_FIELD_CHARS: Final[int] = 64
_MAX_INSERT_TEXT_CHARS: Final[int] = 64 * 1024
_MAX_URL_CHARS: Final[int] = 8192
# New tabs to try when other sessions keep claiming them first.
_CREATE_TAB_ATTEMPTS: Final[int] = 3
# How often a quiet viewer rereads its session's tabs, which other viewers may change.
_OWNERSHIP_SYNC_S: Final[float] = 2.0

_MOUSE_EVENT_TYPES: Final[Mapping[str, str]] = {
    "move": "mouseMoved",
    "down": "mousePressed",
    "up": "mouseReleased",
    "wheel": "mouseWheel",
}
_MOUSE_BUTTONS: Final[frozenset[str]] = frozenset({"none", "left", "middle", "right"})
# Pages a viewer never follows: Chrome's own UI and extension pages.
_HIDDEN_TAB_URL_PREFIXES: Final[tuple[str, ...]] = ("devtools://", "chrome-extension://")
_NAVIGABLE_SCHEMES: Final[frozenset[str]] = frozenset({"http", "https"})
# Chrome's answer to attaching to a page that policy blocks from debugging.
_ATTACH_NOT_ALLOWED: Final[str] = "Not allowed"
_WEB_ADDRESSES_ONLY: Final[str] = "Only http and https addresses can be opened."
# Viewer messages whose failure notice names the action, so a viewer can tell it apart.
_TAB_ACTIONS: Final[frozenset[str]] = frozenset({"select_tab", "new_tab", "close_tab"})
_REQUEST_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Sessions whose new-tab answers this runner keeps when the host doesn't own Chrome.
_MAX_REMEMBERED_SESSIONS: Final[int] = 200
# Viewer input an agent action would interleave with; resize and tab picks still go through.
_AGENT_EXCLUSIVE_CONTROLS: Final[frozenset[str]] = frozenset(
    {"mouse", "key", "text", "navigate", "back", "forward", "reload"}
)
_AGENT_BUSY_NOTICE: Final[str] = "The agent is using this tab; your input was ignored."
_AGENT_BUSY_NOTICE_INTERVAL_S: Final[float] = 3.0

# Per session, the tab its viewer shows now, so the agent acts where the user looks.
_shown_tabs: dict[str, str] = {}
# Tabs an agent action is driving right now, and how many actions are driving each.
_agent_busy_tabs: dict[str, int] = {}


def shown_tab(session_id: str) -> str | None:
    """The tab a viewer of *session_id* in this runner shows, if one is attached."""
    return _shown_tabs.get(session_id)


@contextlib.contextmanager
def agent_driving_tab(target_id: str) -> Iterator[None]:
    """Mark *target_id* as driven by an agent action, so viewer input there is dropped."""
    _agent_busy_tabs[target_id] = _agent_busy_tabs.get(target_id, 0) + 1
    try:
        yield
    finally:
        remaining = _agent_busy_tabs.pop(target_id, 1) - 1
        if remaining > 0:
            _agent_busy_tabs[target_id] = remaining


# Per tab, the viewers showing it in this runner, so an agent action can take over their input.
_viewers_by_tab: dict[str, set[ChromeBrowserSession]] = {}


# Per session, its viewers in this runner, the one that last picked a tab last.
_session_viewers: dict[str, list[ChromeBrowserSession]] = {}


def _show_tab(session_id: str, viewer: ChromeBrowserSession, target_id: str) -> None:
    viewers = _session_viewers.setdefault(session_id, [])
    if viewer in viewers:
        viewers.remove(viewer)
    viewers.append(viewer)
    _shown_tabs[session_id] = target_id


def _leave_session(session_id: str, viewer: ChromeBrowserSession) -> None:
    """A viewer left: the session's shown tab is the remaining viewer's that picked last."""
    viewers = _session_viewers.get(session_id, [])
    if viewer in viewers:
        viewers.remove(viewer)
    remaining = [v for v in viewers if v.shown_target is not None]
    if remaining:
        _shown_tabs[session_id] = str(remaining[-1].shown_target)
    else:
        _shown_tabs.pop(session_id, None)
        _session_viewers.pop(session_id, None)


def _leave_tab(target_id: str, viewer: ChromeBrowserSession) -> None:
    viewers = _viewers_by_tab.get(target_id)
    if viewers is not None:
        viewers.discard(viewer)
        if not viewers:
            del _viewers_by_tab[target_id]


async def release_viewer_input(target_id: str) -> None:
    """Release keys and buttons the tab's viewers hold, before an agent sends input there."""
    for viewer in list(_viewers_by_tab.get(target_id, ())):
        await viewer.release_held_input()


def agent_is_driving_tab(target_id: str | None) -> bool:
    """Whether an agent action is driving *target_id* right now."""
    return target_id is not None and target_id in _agent_busy_tabs


class ChromeBrowserError(Exception):
    """A Chrome browser problem that should close the viewer with *close_code*."""

    def __init__(self, message: str, *, close_code: int) -> None:
        super().__init__(message)
        self.close_code = close_code


class CdpCommandError(Exception):
    """Chrome refused one command; the connection itself is still usable."""


@dataclass(frozen=True)
class _FailedTabAction:
    """A tab action the runner couldn't carry out, as its notice names it."""

    action: str
    tab_id: str | None = None

    @classmethod
    def of(cls, kind: object, payload: Mapping[str, Any]) -> _FailedTabAction | None:
        """The action a viewer message asks for, when it is a tab action."""
        if not isinstance(kind, str) or kind not in _TAB_ACTIONS:
            return None
        tab_id = payload.get("id")
        return cls(kind, tab_id if isinstance(tab_id, str) else None)


def _request_id(value: object) -> str | None:
    """*value* when it is a usable new-tab request id, else ``None``."""
    return value if isinstance(value, str) and _REQUEST_ID.fullmatch(value) else None


class TabRequestLedger(Protocol):
    """Where a session's answered new-tab requests are kept, across its viewers' connections."""

    @property
    def scope(self) -> str:
        """The session, and Chrome, the requests are for."""
        ...

    async def read(self) -> ChromeTabRequests: ...

    async def record(self, request_id: str, tab_id: str | None) -> ChromeTabRequests:
        """Record that *request_id* opened *tab_id*, or failed when it is None."""
        ...

    async def generation(self) -> str | None:
        """The session's tabs' generation, named (and so written) now if it has none; see
        ChromeTabRequests."""
        ...


class MemoryTabRequests:
    """Answered requests kept by this runner, when the host doesn't own Chrome."""

    def __init__(self, scope: str = "") -> None:
        self._scope = scope
        self._requests = ChromeTabRequests()

    @property
    def scope(self) -> str:
        return self._scope

    async def read(self) -> ChromeTabRequests:
        return self._requests

    async def record(self, request_id: str, tab_id: str | None) -> ChromeTabRequests:
        self._requests = self._requests.with_answer(request_id, tab_id)
        return self._requests

    async def generation(self) -> str | None:
        self._requests = self._requests.with_generation()
        return self._requests.generation


# Kept across a session's connections, as a viewer asks again after a lost one.
_remembered_tab_requests: dict[str, MemoryTabRequests] = {}
# Requests being carried out by this runner, by ledger scope, each set once it ends: one asked
# again meanwhile, as on a reconnect, waits for it, then answers or opens it itself.
_tab_requests_in_flight: dict[tuple[str, str], asyncio.Event] = {}
# Answers this runner couldn't record, by ledger scope, kept and tried again so a retry of the
# request still finds them.
_unrecorded_tab_requests: dict[str, ChromeTabRequests] = {}


def remembered_tab_requests(session_id: str | None, browser_url: str) -> MemoryTabRequests:
    """The answered requests this runner keeps for *session_id* in the Chrome at *browser_url*.

    The browser endpoint names one run of Chrome, so a restarted Chrome, whose tabs are all new,
    starts with no answers, as host-owned Chrome's do.
    """
    scope = f"{browser_url}\n{session_id or ''}"
    ledger = _remembered_tab_requests.pop(scope, None) or MemoryTabRequests(scope)
    # Most recently used last, so the oldest session is the one forgotten.
    _remembered_tab_requests[scope] = ledger
    while len(_remembered_tab_requests) > _MAX_REMEMBERED_SESSIONS:
        del _remembered_tab_requests[next(iter(_remembered_tab_requests))]
    return ledger


class ViewerSocket(Protocol):
    """The part of a FastAPI ``WebSocket`` the bridge uses."""

    async def receive(self) -> Mapping[str, Any]: ...

    async def send_text(self, data: str) -> None: ...

    async def send_bytes(self, data: bytes) -> None: ...

    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


class CdpTransport(Protocol):
    """A connected DevTools WebSocket."""

    async def send(self, message: str) -> None: ...

    async def recv(self) -> str | bytes: ...

    async def close(self) -> None: ...


def configured_cdp_url(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the operator's DevTools endpoint, or ``None`` when unset or blank."""
    value = (environ if environ is not None else os.environ).get(CHROME_BROWSER_CDP_URL_ENV, "")
    return value.strip() or None


def configured_state_file(environ: Mapping[str, str] | None = None) -> Path | None:
    """Return the host's Chrome browser state file, or ``None`` when Chrome isn't host-owned."""
    value = (environ if environ is not None else os.environ).get(CHROME_BROWSER_STATE_FILE_ENV, "")
    return Path(value.strip()) if value.strip() else None


@dataclass(frozen=True)
class TabOwnership:
    """Which session a viewer belongs to, and where tab owners are recorded."""

    session_id: str
    state_file: Path
    # The runner showing the tabs, so the host can close them when it stops.
    runner_id: str | None = None
    # The request file as last read, with its signature: viewers reread it every couple of
    # seconds, and it changes far less often.
    _requests_seen: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    async def recorded(self) -> set[str]:
        """The tabs recorded for this session right now."""
        state = await asyncio.to_thread(read_state, self.state_file)
        return set(state.tabs.get(self.session_id, []))

    async def claim(
        self, targets: list[Mapping[str, Any]], *, recorded_before: set[str] | None = None
    ) -> set[str]:
        """
        Record this session's tabs among *targets* and return their ids.

        Keeps the session's recorded tabs that still exist, and takes every page
        no session owns yet: one opened from a known tab, however many pop-ups
        deep, goes to that tab's session, the rest to this one.

        :param recorded_before: The session's record read before *targets* was
            listed. Only those tabs are dropped when *targets* lacks them; a tab
            recorded since is newer than the list. ``None`` treats every
            recorded tab as older.
        """
        pages = {
            str(target.get("targetId")): target
            for target in targets
            if target.get("type") == "page" and target.get("targetId")
        }
        owned: set[str] = set()

        def change(state: ChromeBrowserState) -> None:
            mine = [
                tab
                for tab in state.tabs.get(self.session_id, [])
                if tab in pages or (recorded_before is not None and tab not in recorded_before)
            ]
            assigned: dict[str, str] = {}

            def owner(target_id: str) -> str | None:
                if target_id in mine:
                    return self.session_id
                return assigned.get(target_id) or state.tab_owner(target_id)

            unowned = [target_id for target_id in pages if owner(target_id) is None]
            # Follow opener chains to a fixed point, so enumeration order doesn't matter.
            progressed = True
            while progressed:
                progressed = False
                for target_id in list(unowned):
                    opener_owner = owner(str(pages[target_id].get("openerId") or ""))
                    if opener_owner is not None:
                        assigned[target_id] = opener_owner
                        unowned.remove(target_id)
                        progressed = True
            # What's left has no known opener; its pop-ups follow it to this session.
            for target_id in unowned:
                assigned[target_id] = self.session_id
            for target_id, session_id in assigned.items():
                if session_id == self.session_id:
                    mine.append(target_id)
                elif session_id == CLOSING_TAB_OWNER:
                    # A pop-up of a tab being closed goes with it.
                    state.closing_tabs.append(target_id)
                else:
                    state.tabs[session_id].append(target_id)
            if self.runner_id is not None:
                state.session_runners[self.session_id] = self.runner_id
            if mine:
                state.tabs[self.session_id] = mine
            else:
                state.tabs.pop(self.session_id, None)
            owned.update(mine)

        await asyncio.to_thread(update_state, self.state_file, change)
        return owned

    async def add(self, target_id: str) -> bool:
        """Record *target_id* as this session's unless another session has it."""
        added = False

        def change(state: ChromeBrowserState) -> None:
            nonlocal added
            owner = state.tab_owner(target_id)
            if owner is None:
                state.tabs.setdefault(self.session_id, []).append(target_id)
            added = owner in {None, self.session_id}

        await asyncio.to_thread(update_state, self.state_file, change)
        return added

    async def remove(self, target_id: str) -> None:
        """Drop *target_id* from this session's record."""

        def change(state: ChromeBrowserState) -> None:
            tabs = state.tabs.get(self.session_id)
            if tabs is None or target_id not in tabs:
                return
            tabs.remove(target_id)
            if not tabs:
                del state.tabs[self.session_id]

        await asyncio.to_thread(update_state, self.state_file, change)

    @property
    def scope(self) -> str:
        return self.session_id

    async def read(self) -> ChromeTabRequests:
        """This session's answered new-tab requests, as recorded beside the state file."""
        requests = await asyncio.to_thread(self._read_requests_file)
        return requests.sessions.get(self.session_id, ChromeTabRequests())

    def _read_requests_file(self) -> ChromeTabRequestsFile:
        path = tab_requests_path(self.state_file)
        try:
            stat = path.stat()
            # Writes replace the file, so a new one has a new inode as well as a new time.
            signature: tuple[int, int, int] | None = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            signature = None
        except OSError as error:
            return self._last_good_requests(error)
        seen = self._requests_seen
        if "file" in seen and seen.get("signature") == signature:
            return seen["file"]
        try:
            requests = read_tab_requests(self.state_file)
        except OSError as error:
            # Not kept under this signature, so the next read tries the file again.
            return self._last_good_requests(error)
        seen.update(signature=signature, file=requests)
        return requests

    def _last_good_requests(self, error: OSError) -> ChromeTabRequestsFile:
        """The request file as last read, while a passing filesystem *error* hides it.

        Never none in its place, which would open a request's tab a second time.

        :raises OSError: *error*, when nothing has been read yet.
        """
        if "file" in self._requests_seen:
            return self._requests_seen["file"]
        raise error

    async def record(self, request_id: str, tab_id: str | None) -> ChromeTabRequests:
        """Record how *request_id* ended; returns the session's requests."""
        recorded = ChromeTabRequests()

        def change(requests: ChromeTabRequestsFile) -> None:
            nonlocal recorded
            previous = requests.sessions.get(self.session_id, ChromeTabRequests())
            recorded = previous.with_answer(request_id, tab_id)
            requests.sessions[self.session_id] = recorded
            requests.keep_recent_sessions()

        self._wrote(await asyncio.to_thread(update_tab_requests, self.state_file, change))
        return recorded

    async def generation(self) -> str | None:
        """This session's tabs' generation, as recorded beside the state file."""
        # Named once per generation and read on every connection, so read without the lock.
        known = (await self.read()).generation
        if known is not None:
            return known

        def change(requests: ChromeTabRequestsFile) -> None:
            # Another connection may have named it since the read.
            previous = requests.sessions.get(self.session_id, ChromeTabRequests())
            requests.sessions[self.session_id] = previous.with_generation()
            requests.keep_recent_sessions()

        written = await asyncio.to_thread(update_tab_requests, self.state_file, change)
        self._wrote(written)
        return written.sessions.get(self.session_id, ChromeTabRequests()).generation

    def _wrote(self, requests: ChromeTabRequestsFile) -> None:
        """Keep what was just written as the request file last read, should the file then be
        hidden; its signature is left unknown, so the next read still looks at the file."""
        self._requests_seen.update(signature=object(), file=requests)

    async def launch_error(self) -> str | None:
        """Why the host couldn't start Chrome, if it said."""
        return (await asyncio.to_thread(read_state, self.state_file)).launch_error


def validate_cdp_url(raw_url: str) -> str:
    """
    Check that *raw_url* names a DevTools endpoint on this machine.

    The DevTools protocol has no authentication, so only loopback is accepted.

    :param raw_url: ``http://127.0.0.1:9222`` or a ``ws://`` browser endpoint.
    :returns: The URL, trimmed.
    :raises ChromeBrowserError: If the scheme or host is not allowed.
    """
    url = raw_url.strip()
    parts = urlsplit(url)
    if parts.scheme not in {"http", "ws"} or parts.username or parts.password:
        raise ChromeBrowserError(
            "Chrome browser endpoint must be an http:// or ws:// URL",
            close_code=WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED,
        )
    if (parts.hostname or "").lower() not in _LOOPBACK_HOSTS:
        raise ChromeBrowserError(
            "Chrome browser endpoint must be on localhost",
            close_code=WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED,
        )
    return url


def browser_websocket_url(cdp_url: str, advertised_url: str) -> str:
    """
    Combine the path Chrome advertises with the address the runner reaches it at.

    Chrome reports its own listening address, which differs from the
    configured one when the port is forwarded.
    """
    configured = urlsplit(cdp_url)
    advertised = urlsplit(advertised_url)
    return urlunsplit(("ws", configured.netloc, advertised.path, advertised.query, ""))


async def resolve_browser_websocket_url(
    cdp_url: str, *, http_client: httpx.AsyncClient | None = None
) -> str:
    """
    Resolve the configured endpoint to Chrome's browser-level WebSocket URL.

    :param cdp_url: A URL accepted by :func:`validate_cdp_url`.
    :param http_client: Client for the discovery request; tests inject one.
    :returns: A ``ws://`` URL on the configured host and port.
    :raises ChromeBrowserError: If Chrome does not answer the discovery request.
    """
    if urlsplit(cdp_url).scheme == "ws":
        return cdp_url
    discovery_url = cdp_url.rstrip("/") + "/json/version"
    try:
        if http_client is None:
            # trust_env=False: a proxy must never see a loopback DevTools request.
            async with httpx.AsyncClient(timeout=_DISCOVERY_TIMEOUT_S, trust_env=False) as client:
                response = await client.get(discovery_url)
        else:
            response = await http_client.get(discovery_url)
        response.raise_for_status()
        advertised_url = response.json()["webSocketDebuggerUrl"]
        if not isinstance(advertised_url, str):
            raise TypeError("webSocketDebuggerUrl is not a string")
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        raise ChromeBrowserError(
            "Chrome browser is not reachable",
            close_code=WS_CLOSE_CHROME_BROWSER_UNREACHABLE,
        ) from exc
    return browser_websocket_url(cdp_url, advertised_url)


def encode_frame(sequence: int, width: int, height: int, jpeg: bytes) -> bytes:
    """
    Pack one frame: a 4-byte big-endian header length, a JSON header, the JPEG.

    :param sequence: The number the viewer echoes in its ``frame_ack``.
    :param width: Page width in CSS pixels, which pointer coordinates use.
    :param height: Page height in CSS pixels.
    :param jpeg: The encoded image.
    """
    header = json.dumps(
        {"seq": sequence, "width": width, "height": height}, separators=(",", ":")
    ).encode()
    return len(header).to_bytes(4, "big") + header + jpeg


def _number(value: object, *, limit: float = _MAX_COORDINATE) -> float | None:
    """Return *value* as a finite number within ``±limit``, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if value != value or abs(value) > limit:
        return None
    return float(value)


def _small_int(value: object, *, maximum: int) -> int:
    """Return *value* as an integer in ``0..maximum``, or 0 when it is not one."""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if 0 <= value <= maximum else 0


def _short_text(value: object) -> str:
    """Return *value* when it is a short string, else an empty string."""
    return value if isinstance(value, str) and len(value) <= _MAX_KEY_FIELD_CHARS else ""


def mouse_event_params(message: Mapping[str, Any]) -> dict[str, Any] | None:
    """
    Translate a viewer ``mouse`` message to ``Input.dispatchMouseEvent`` params.

    :returns: The params, or ``None`` when the message is malformed.
    """
    event_type = _MOUSE_EVENT_TYPES.get(str(message.get("event")))
    x = _number(message.get("x"))
    y = _number(message.get("y"))
    button = message.get("button", "none")
    if event_type is None or x is None or y is None or button not in _MOUSE_BUTTONS:
        return None
    params: dict[str, Any] = {
        "type": event_type,
        "x": x,
        "y": y,
        "button": button,
        "buttons": _small_int(message.get("buttons"), maximum=31),
        "modifiers": _small_int(message.get("modifiers"), maximum=15),
    }
    if event_type in {"mousePressed", "mouseReleased"}:
        params["clickCount"] = _small_int(message.get("click_count"), maximum=3) or 1
    if event_type == "mouseWheel":
        params["deltaX"] = _number(message.get("delta_x")) or 0.0
        params["deltaY"] = _number(message.get("delta_y")) or 0.0
    return params


def key_event_params(message: Mapping[str, Any]) -> dict[str, Any] | None:
    """
    Translate a viewer ``key`` message to ``Input.dispatchKeyEvent`` params.

    :returns: The params, or ``None`` when the message is malformed.
    """
    event = message.get("event")
    if event not in {"down", "up"}:
        return None
    text = _short_text(message.get("text"))
    if event == "up":
        event_type = "keyUp"
    else:
        # Only a key press that carries text inserts a character.
        event_type = "keyDown" if text else "rawKeyDown"
    params: dict[str, Any] = {
        "type": event_type,
        "key": _short_text(message.get("key")),
        "code": _short_text(message.get("code")),
        "windowsVirtualKeyCode": _small_int(message.get("key_code"), maximum=255),
        "modifiers": _small_int(message.get("modifiers"), maximum=15),
    }
    if event_type == "keyDown":
        params["text"] = text
    return params


def clamp_viewport(width: object, height: object) -> tuple[int, int] | None:
    """Return a viewport size within Chrome-friendly bounds, or ``None`` if malformed."""
    w = _number(width)
    h = _number(height)
    if w is None or h is None:
        return None
    return (
        max(_MIN_VIEWPORT, min(_MAX_VIEWPORT_WIDTH, round(w))),
        max(_MIN_VIEWPORT, min(_MAX_VIEWPORT_HEIGHT, round(h))),
    )


def clamp_device_scale_factor(value: object, viewport: tuple[int, int]) -> float | None:
    """
    Return the pixel density to cap frames of *viewport* at.

    :returns: ``None`` when *value* is missing or malformed; frames are then uncapped.
    """
    requested = _number(value)
    if requested is None or requested <= 0:
        return None
    width, height = viewport
    densest_within_budget = (_MAX_FRAME_PIXELS / (width * height)) ** 0.5
    capped = min(requested, MAX_DEVICE_SCALE_FACTOR, densest_within_budget)
    # Rounded down, so frames never exceed the budget.
    return max(_MIN_DEVICE_SCALE_FACTOR, math.floor(capped * 100) / 100)


def frame_cap(viewport: tuple[int, int], device_scale_factor: float) -> tuple[int, int]:
    """The largest frame, in pixels, for a *viewport* in CSS pixels at *device_scale_factor*."""
    width, height = viewport
    return math.floor(width * device_scale_factor), math.floor(height * device_scale_factor)


def screencast_jpeg_quality(frame_density: float) -> int:
    """The JPEG quality for frames with *frame_density* pixels per CSS pixel."""
    density_range = MAX_DEVICE_SCALE_FACTOR - _MIN_DEVICE_SCALE_FACTOR
    progress = min(max(frame_density - _MIN_DEVICE_SCALE_FACTOR, 0.0) / density_range, 1.0)
    return round(_JPEG_QUALITY - progress * (_JPEG_QUALITY - _DENSE_JPEG_QUALITY))


def jpeg_density(jpeg: bytes, css_width: float) -> float | None:
    """Pixels per CSS pixel of a frame *css_width* wide, or ``None`` if *jpeg* won't parse."""
    from PIL import Image, UnidentifiedImageError

    if css_width <= 0:
        return None
    try:
        # Reads the header only.
        pixel_width, _height = Image.open(io.BytesIO(jpeg)).size
    except (UnidentifiedImageError, OSError, ValueError):
        return None
    return pixel_width / css_width


def navigable_url(value: object) -> str | None:
    """Return *value* when a viewer may navigate to it: an http(s) URL."""
    if not isinstance(value, str) or len(value) > _MAX_URL_CHARS:
        return None
    parts = urlsplit(value.strip())
    if parts.scheme not in _NAVIGABLE_SCHEMES or not parts.netloc:
        return None
    return value.strip()


def is_viewable_tab(target: Mapping[str, Any]) -> bool:
    """Whether a DevTools target is a page a viewer can follow."""
    url = str(target.get("url", ""))
    return target.get("type") == "page" and not url.startswith(_HIDDEN_TAB_URL_PREFIXES)


class CdpConnection:
    """One DevTools connection: numbered commands, and events on a queue."""

    def __init__(self, transport: CdpTransport) -> None:
        self._transport = transport
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.events: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        try:
            while True:
                message = json.loads(await self._transport.recv())
                message_id = message.get("id")
                if message_id is None:
                    self.events.put_nowait(message)
                    continue
                future = self._pending.pop(message_id, None)
                if future is None or future.done():
                    continue
                if "error" in message:
                    future.set_exception(CdpCommandError(str(message["error"].get("message"))))
                else:
                    future.set_result(message.get("result", {}))
        except Exception:  # noqa: BLE001 - any transport failure ends the connection
            pass
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(ConnectionError("DevTools connection closed"))
            self._pending.clear()
            # Wake the event consumer so it notices the connection is gone.
            self.events.put_nowait(None)

    async def _write(
        self,
        message_id: int,
        method: str,
        params: Mapping[str, Any] | None,
        session_id: str | None,
    ) -> None:
        message: dict[str, Any] = {"id": message_id, "method": method}
        if params:
            message["params"] = dict(params)
        if session_id:
            message["sessionId"] = session_id
        await self._transport.send(json.dumps(message, separators=(",", ":")))

    def _allocate_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def command(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Send a command and wait for its result."""
        message_id = self._allocate_id()
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        # Registered before writing so a fast reply always finds its future.
        self._pending[message_id] = future
        try:
            await self._write(message_id, method, params, session_id)
            return await asyncio.wait_for(future, timeout=_COMMAND_TIMEOUT_S)
        finally:
            self._pending.pop(message_id, None)

    async def notify(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        session_id: str | None = None,
    ) -> None:
        """Send a command without waiting; its reply is discarded."""
        await self._write(self._allocate_id(), method, params, session_id)

    async def close(self) -> None:
        """Close the transport and stop reading."""
        self._reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._reader
        with contextlib.suppress(Exception):
            await self._transport.close()


@dataclass
class _ViewerFrames:
    """Paces frames to one viewer so a slow link sees the current page, not a backlog."""

    in_flight: dict[int, float] = field(default_factory=dict)
    waiting: bytes | None = None
    waiting_sequence: int = 0
    sequence: int = 0

    def next_sequence(self) -> int:
        self.sequence += 1
        return self.sequence

    def can_send(self, now: float) -> bool:
        # An ack that never arrives must not stall the stream.
        self.in_flight = {
            seq: sent for seq, sent in self.in_flight.items() if now - sent < _FRAME_ACK_TIMEOUT_S
        }
        return len(self.in_flight) < _MAX_FRAMES_IN_FLIGHT


async def _wait_before_retry(attempt: int) -> None:
    await asyncio.sleep(_RECONCILE_RETRY_S * attempt)


@dataclass(frozen=True)
class _ScreencastSettings:
    """What a screencast is started with; it keeps the page size it started at."""

    page_size: tuple[int, int] | None
    max_size: tuple[int, int] | None
    quality: int


class ChromeBrowserSession:
    """Bridges one viewer WebSocket to one page of the remote Chrome."""

    def __init__(
        self,
        viewer: ViewerSocket,
        cdp: CdpConnection,
        *,
        read_only: bool,
        ownership: TabOwnership | None = None,
        profile_setup: ChromeBrowserProfileSetup | None = None,
        profile_state: ProfileStateReader | None = None,
        tab_requests: TabRequestLedger | None = None,
    ) -> None:
        self._viewer = viewer
        self._cdp = cdp
        self._read_only = read_only
        self._ownership = ownership
        # This session's tabs; unused without ownership, where every tab is shown.
        self._owned: set[str] = set()
        self._profile_setup = profile_setup
        self._profile_state = profile_state or ProfileStateReader(None)
        self._page_url = ""
        self._profile_status: ProfileStatus | None = None
        self._frames = _ViewerFrames()
        self._send_lock = asyncio.Lock()
        self._tabs: dict[str, dict[str, Any]] = {}
        # Tabs Chrome refused to attach to, with the URL they showed then.
        self._refused: dict[str, str] = {}
        # Tabs open in Chrome that no viewer is shown, such as DevTools or an extension's page.
        self._hidden: set[str] = set()
        # Tabs this viewer asked Chrome to close; gone from the viewer's list at once.
        self._closing: set[str] = set()
        self._target_id: str | None = None
        self._session_id: str | None = None
        self._main_frame_id: str | None = None
        # The session being set up for a tab switch; its frames are shown already.
        self._incoming_session_id: str | None = None
        self._loading = False
        # Desired: the latest writable viewer's page size, this viewer's density and the frame
        # size it caps (None when it sends none), and the density of the last frame measured.
        self._viewport: tuple[int, int] | None = None
        self._device_scale_factor: float | None = None
        self._frame_cap: tuple[int, int] | None = None
        self._frame_density: float | None = None
        # Applied: what Chrome last accepted for the shown tab. Only _reconcile and tab setup
        # set these, under _reconcile_lock, so no stop can follow a newer start.
        self._applied_viewport: tuple[int, int] | None = None
        self._applied_screencast: _ScreencastSettings | None = None
        self._reconcile_lock = asyncio.Lock()
        self._reconcile_retry: asyncio.Task[None] | None = None
        # Successful screencast starts. Chrome sends a replaced screencast's last frames before
        # replying to the next start, so frames count once the latest start's marker arrives.
        self._screencast_starts = 0
        self._measured_start = 0
        # The host's record when it owns Chrome, as other viewers and runners share it.
        self._tab_requests: TabRequestLedger = tab_requests or ownership or MemoryTabRequests()
        self._request_answers = ChromeTabRequests()
        # A state report failed and none went out since, so the viewer's view is stale.
        self._state_unsent = False
        # A close of the shown tab is underway. One showing the next tab without it would read
        # as the close having gone through, before Chrome could still refuse it, so state waits.
        self._closing_shown = False
        # Held for a viewer's tab action and for leaving a tab closed elsewhere, which run on
        # different tasks: two switches at once could load a requested page into the wrong tab.
        self._tab_switch_lock = asyncio.Lock()
        # Requests waiting for another connection's open of them to end.
        self._waiting_requests: set[asyncio.Task[None]] = set()
        self._agent_notice_at = float("-inf")
        # Keys and buttons the viewer pressed and hasn't released, with each one's release.
        self._viewer_held: dict[str, tuple[str, dict[str, Any]]] = {}

    async def run(self) -> None:
        """Serve the viewer until either side goes away."""
        await self._cdp.command("Target.setDiscoverTargets", {"discover": True})
        # Read first: a tab this session records after the list is newer than it.
        recorded = await self._ownership.recorded() if self._ownership is not None else None
        targets = (await self._cdp.command("Target.getTargets")).get("targetInfos", [])
        for target in targets:
            self._note_tab(target)
        if self._ownership is not None:
            self._owned = await self._ownership.claim(targets, recorded_before=recorded)
        self._request_answers = await self._read_answers()
        generation = await self._tabs_generation()
        await self._attach_first_usable()
        # Only once a page is shown, so a viewer can't mistake a failing attach for a stream.
        await self._send_json(
            {
                "type": "ready",
                "read_only": self._read_only,
                "tab_controls": True,
                "tab_requests": True,
                **({"tabs_generation": generation} if generation is not None else {}),
                **self._request_answers_message(),
            }
        )

        events = asyncio.create_task(self._pump_events())
        inputs = asyncio.create_task(self._pump_viewer())
        profile = asyncio.create_task(self._watch_profile_state())
        owned = asyncio.create_task(self._watch_owned())
        try:
            done, _pending = await asyncio.wait(
                {events, inputs, profile, owned}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                task.result()
        finally:
            for task in (events, inputs, profile, owned, self._reconcile_retry):
                if task is None:
                    continue
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            # Last, as the viewer's input could still start one while the others were ending.
            for task in list(self._waiting_requests):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            if self._target_id is not None:
                _leave_tab(self._target_id, self)
            if self._ownership is not None:
                _leave_session(self._ownership.session_id, self)

    async def _tabs_generation(self) -> str | None:
        """The session's tabs' generation, which a viewer tells a Stop or restart by; None when
        it can't be read, which a viewer takes as no such loss."""
        try:
            return await self._tab_requests.generation()
        except Exception as exc:  # noqa: BLE001 - the stream still works without it
            _logger.warning("Couldn't read the Chrome browser tabs' generation: %s", exc)
            return None

    @property
    def shown_target(self) -> str | None:
        """The tab this viewer shows."""
        return self._target_id

    def _note_tab(self, target: Mapping[str, Any]) -> None:
        target_id = str(target.get("targetId", ""))
        if not target_id:
            return
        refused_url = self._refused.get(target_id)
        if refused_url is not None and str(target.get("url", "")) != refused_url:
            # Chrome may allow the tab once it shows another page.
            del self._refused[target_id]
        if is_viewable_tab(target) and target_id not in self._refused:
            self._tabs[target_id] = {
                "id": target_id,
                "title": str(target.get("title", "")),
                "url": str(target.get("url", "")),
            }
            self._hidden.discard(target_id)
        else:
            self._tabs.pop(target_id, None)
            if target_id not in self._refused:
                self._hidden.add(target_id)

    async def _sync_owned(self) -> bool:
        """Take in tabs other viewers of this session recorded; True if one is shown."""
        if self._ownership is None:
            return False
        added = await self._ownership.recorded() - self._owned
        self._owned |= added
        return bool(added & self._tabs.keys())

    def _shown_tab_ids(self) -> list[str]:
        """The tabs this viewer may pick: its session's, or all without ownership."""
        return [
            target_id
            for target_id in self._tabs
            if target_id not in self._closing
            and (self._ownership is None or target_id in self._owned)
        ]

    async def _pickable_tab(self, tab_id: object) -> str | None:
        """*tab_id* when it names one of the tabs this viewer may pick, else ``None``."""
        await self._sync_owned()
        return tab_id if isinstance(tab_id, str) and tab_id in self._shown_tab_ids() else None

    async def _attach_first_usable(self) -> None:
        """Show the first tab Chrome lets the bridge attach to, or a new blank one."""
        for target_id in self._shown_tab_ids():
            if await self._attach(target_id):
                return
        created_id = await self._create_own_tab()
        if not await self._attach(created_id):
            raise ChromeBrowserError(
                "Chrome refused to show any tab", close_code=WS_CLOSE_CHROME_BROWSER_UNREACHABLE
            )

    async def _create_own_tab(self) -> str:
        created_id = await create_session_tab(
            self._cdp, self._ownership, on_created=self._list_created_tab
        )
        if self._ownership is not None:
            self._owned.add(created_id)
        return created_id

    def _list_created_tab(self, created_id: str) -> None:
        # Listed now, so the state sent on attach has it before Chrome announces it.
        if created_id not in self._tabs:
            self._note_tab({"targetId": created_id, "type": "page", "url": "about:blank"})

    async def _adopt_opened_tab(self, target: Mapping[str, Any]) -> None:
        """Take a tab one of this session's tabs opened, such as a pop-up."""
        target_id = str(target.get("targetId", ""))
        if (
            self._ownership is None
            or target.get("type") != "page"
            or not target_id
            or target_id in self._owned
            or target.get("openerId") not in self._owned
        ):
            return
        if await self._ownership.add(target_id):
            self._owned.add(target_id)

    def _refuse(self, target_id: str) -> None:
        # Managed-profile policy can block debugging a page, such as a force-installed
        # extension's New Tab page; such a tab is skipped until it shows another page.
        tab = self._tabs.pop(target_id, None)
        self._refused[target_id] = str(tab.get("url", "")) if tab else ""
        _logger.info("Chrome refused to attach to a tab; skipping it")

    async def _attach(self, target_id: str) -> bool:
        """
        Move the stream to *target_id*.

        :returns: ``False`` when policy blocks attaching; the current tab stays shown.
        :raises CdpCommandError: When the attach fails for another reason.
        """
        session_id = await attach_to_tab(self._cdp, target_id)
        if session_id is None:
            self._refuse(target_id)
            return False
        async with self._reconcile_lock:
            # Set the new tab up fully before switching, so a failure leaves the current one shown.
            self._incoming_session_id = session_id
            try:
                main_frame_id, applied_viewport, applied_screencast = await self._set_up_page(
                    target_id, session_id
                )
            except Exception:
                with contextlib.suppress(Exception):
                    await self._detach(session_id)
                if self._target_id is not None:
                    # Setup brought the new tab to the front; put the shown one back.
                    with contextlib.suppress(Exception):
                        await self._cdp.command(
                            "Target.activateTarget", {"targetId": self._target_id}
                        )
                raise
            finally:
                self._incoming_session_id = None
            previous_session_id = self._session_id
            previous_target = self._target_id
            self._target_id = target_id
            self._session_id = session_id
            self._main_frame_id = main_frame_id
            self._loading = False
            self._applied_viewport = applied_viewport
            self._applied_screencast = applied_screencast
        if previous_session_id is not None:
            with contextlib.suppress(Exception):
                await self._detach(previous_session_id)
        if self._ownership is not None:
            _show_tab(self._ownership.session_id, self, target_id)
        if previous_target is not None:
            _leave_tab(previous_target, self)
        _viewers_by_tab.setdefault(target_id, set()).add(self)
        await self._send_state()
        return True

    async def _set_up_page(
        self, target_id: str, session_id: str
    ) -> tuple[str | None, tuple[int, int] | None, _ScreencastSettings]:
        """
        Enable, size and start screencasting the page; the caller holds _reconcile_lock.

        :returns: Its main frame id, the size it got, and what its screencast started with.
        """
        await self._cdp.command("Page.enable", session_id=session_id)
        frame_tree = await self._cdp.command("Page.getFrameTree", session_id=session_id)
        # Chrome only paints, and so only screencasts, the tab in front.
        with contextlib.suppress(Exception):
            await self._cdp.command("Target.activateTarget", {"targetId": target_id})
        applied_viewport = self._viewport
        if applied_viewport is not None:
            await self._apply_viewport(applied_viewport, session_id)
        settings = self._desired_screencast()
        await self._start_screencast(settings, session_id)
        return (
            frame_tree.get("frameTree", {}).get("frame", {}).get("id"),
            applied_viewport,
            settings,
        )

    async def _detach(self, session_id: str) -> None:
        await self._cdp.command("Target.detachFromTarget", {"sessionId": session_id})

    def _desired_screencast(self) -> _ScreencastSettings:
        density = self._frame_density or self._device_scale_factor or _MIN_DEVICE_SCALE_FACTOR
        return _ScreencastSettings(
            self._viewport, self._frame_cap, screencast_jpeg_quality(density)
        )

    async def _start_screencast(self, settings: _ScreencastSettings, session_id: str) -> None:
        params: dict[str, Any] = {
            "format": "jpeg",
            "quality": settings.quality,
            "everyNthFrame": 1,
        }
        if settings.max_size is not None:
            # Chrome captures at its own scale; a less dense viewer gets smaller frames.
            params["maxWidth"], params["maxHeight"] = settings.max_size
        await self._cdp.command("Page.startScreencast", params, session_id=session_id)
        self._screencast_starts += 1
        self._cdp.events.put_nowait(
            {"method": _SCREENCAST_STARTED_EVENT, "start": self._screencast_starts}
        )

    async def _reconcile(self) -> None:
        """Send Chrome what differs between the desired and applied settings of the shown tab."""
        async with self._reconcile_lock:
            if self._session_id is None:
                return
            # One snapshot: a resize arriving meanwhile is the next reconcile's to apply.
            desired = self._desired_screencast()
            viewport = desired.page_size
            if viewport is not None and viewport != self._applied_viewport:
                await self._apply_viewport(viewport, self._session_id)
                self._applied_viewport = viewport
            if desired == self._applied_screencast:
                return
            # Chrome may stop the screencast even when its reply is lost.
            self._applied_screencast = None
            # A running screencast keeps the frame size it started with.
            with contextlib.suppress(CdpCommandError):
                await self._page("Page.stopScreencast")
            # A page being replaced refuses the start; a retry or the next navigation starts it.
            await self._start_screencast(desired, self._session_id)
            self._applied_screencast = desired

    async def _reconcile_or_retry(self) -> None:
        """Reconcile for Chrome's own events; no viewer waits on these, so retry instead."""
        try:
            await self._reconcile()
        except (CdpCommandError, TimeoutError) as exc:
            _logger.warning("Chrome browser didn't take the stream's settings (%s); retrying", exc)
            if self._reconcile_retry is None or self._reconcile_retry.done():
                self._reconcile_retry = asyncio.create_task(self._retry_reconcile())

    async def _retry_reconcile(self) -> None:
        for attempt in range(1, _RECONCILE_RETRIES + 1):
            await _wait_before_retry(attempt)
            try:
                await self._reconcile()
                return
            except (CdpCommandError, TimeoutError) as exc:
                _logger.warning("Chrome browser stream retry %d failed: %s", attempt, exc)
        _logger.warning("Chrome browser didn't take the stream's settings; giving up")
        # The viewer's next resize or reload tries again.
        await self._send_notice(
            "The browser could not apply the requested view settings. Reload to try again."
        )

    async def _forget_page_size(self) -> None:
        """
        Treat the page size and screencast as unapplied after a main-frame navigation.

        A new renderer may start without the emulated size, and a screencast started on it
        before the size is applied again keeps the size it started at; restarting costs one
        stop and start per navigation.
        """
        async with self._reconcile_lock:
            self._applied_viewport = None
            self._applied_screencast = None

    def _measuring_frames(self, session_id: str) -> bool:
        """Whether a frame shows the shown tab's current screencast, so its density counts."""
        return (
            session_id == self._session_id
            and self._applied_screencast == self._desired_screencast()
            and self._measured_start == self._screencast_starts
        )

    async def _page(self, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return await self._cdp.command(method, params, session_id=self._session_id)

    async def _page_notify(self, method: str, params: Mapping[str, Any]) -> None:
        await self._cdp.notify(method, params, session_id=self._session_id)

    async def _apply_viewport(self, viewport: tuple[int, int], session_id: str) -> None:
        width, height = viewport
        await self._cdp.command(
            "Emulation.setDeviceMetricsOverride",
            # deviceScaleFactor 0 keeps Chrome's own scale; each viewer caps its frames instead.
            {"width": width, "height": height, "deviceScaleFactor": 0, "mobile": False},
            session_id=session_id,
        )

    async def _send_json(self, payload: Mapping[str, Any]) -> None:
        async with self._send_lock:
            await self._viewer.send_text(json.dumps(payload, separators=(",", ":")))

    def _live_answers(self) -> ChromeTabRequests:
        """The answers that still hold: a request's tab must still be open.

        An answer can outlive its tab, as when a host too old to know of the answers stops the
        session or restarts Chrome; such a request is opened again when asked again.
        """
        return ChromeTabRequests(
            answers=[
                answer
                for answer in self._request_answers.answers
                if answer.tab_id is None
                or answer.tab_id in self._tabs
                or answer.tab_id in self._refused
                or answer.tab_id in self._hidden
            ]
        )

    def _request_answers_message(self) -> dict[str, Any]:
        answers = self._live_answers()
        return {"opened_requests": answers.opened, "failed_requests": answers.failed}

    async def _send_state(self) -> bool:
        """Send the shown tab's state; False when it couldn't be read, for a later try."""
        if self._closing_shown:
            # Sent once the close is done, either way.
            self._state_unsent = True
            return False
        try:
            history = await self._page("Page.getNavigationHistory")
        except (CdpCommandError, TimeoutError):
            # The page is between documents, or slow to say; its next event sends state, else
            # the ownership clock does. A report failing after an action took effect mustn't
            # read as the action failing.
            self._state_unsent = True
            return False
        self._state_unsent = False
        entries = history.get("entries", [])
        index = history.get("currentIndex", 0)
        current = entries[index] if 0 <= index < len(entries) else {}
        self._page_url = str(current.get("url", ""))
        await self._send_json(
            {
                "type": "state",
                "url": current.get("url", ""),
                "title": current.get("title", ""),
                "can_go_back": index > 0,
                "can_go_forward": index < len(entries) - 1,
                "loading": self._loading,
                "tab_id": self._target_id,
                "tabs": [self._tabs[target_id] for target_id in self._shown_tab_ids()],
                **self._request_answers_message(),
            }
        )
        await self._report_profile()
        return True

    async def _report_profile(self) -> None:
        """Send a ``profile`` message when the page or the host's setup state changed it."""
        state, _changed = self._profile_state.read()
        status = profile_status(self._page_url, self._profile_setup, state)
        if status == self._profile_status:
            return
        if self._profile_status is not None or status.status != "ready":
            _logger.info("Chrome browser profile status is %s", status.status)
        self._profile_status = status
        await self._send_json(status.to_message())

    async def _watch_profile_state(self) -> None:
        """Pick up the host's setup state while attached; re-reads only on change."""
        while True:
            await asyncio.sleep(_PROFILE_STATE_POLL_S)
            _state, changed = self._profile_state.read()
            if changed:
                # read() above consumed the change; report from the cached state.
                await self._report_profile()

    async def _watch_owned(self) -> None:
        """Pick up tabs other viewers or agents record for this session, on a clock.

        A page streaming frames keeps the event pump busy, so waiting for a quiet
        moment would never pick them up.
        """
        # A tab picked up stays to publish until a state report goes out: no other event may
        # come to send one.
        unpublished = False
        while True:
            await asyncio.sleep(_OWNERSHIP_SYNC_S)
            try:
                unpublished = await self._sync_owned() or unpublished
                # Another viewer of the session may have answered a request this one made.
                answers = await self._read_answers()
                # By the answers alone: an answer kept unrecorded is stamped afresh on each read.
                if answers.answers != self._request_answers.answers:
                    self._request_answers = answers
                    unpublished = True
                if unpublished or self._state_unsent:
                    unpublished = not await self._send_state()
            # OSError: the host's files, as the request file, can't be read for now.
            except (CdpCommandError, TimeoutError, OSError) as exc:
                _logger.debug("Chrome browser tab sync failed: %s", exc)

    async def _pump_events(self) -> None:
        while True:
            event = await self._cdp.events.get()
            if event is None:
                raise ChromeBrowserError(
                    "Chrome browser disconnected",
                    close_code=WS_CLOSE_CHROME_BROWSER_UNREACHABLE,
                )
            try:
                await self._handle_event(event)
            except (CdpCommandError, TimeoutError) as exc:
                _logger.debug("Chrome browser event %s failed: %s", event.get("method"), exc)

    async def _handle_event(self, event: Mapping[str, Any]) -> None:
        method = event.get("method")
        params = event.get("params", {})
        if method == _SCREENCAST_STARTED_EVENT:
            # Frames count once the latest start's marker is consumed, not an earlier one's.
            self._measured_start = event.get("start", 0)
            return
        if method in {"Target.targetCreated", "Target.targetInfoChanged"}:
            target = params.get("targetInfo", {})
            self._note_tab(target)
            await self._sync_owned()
            await self._adopt_opened_tab(target)
            await self._send_state()
            return
        if method == "Target.targetDestroyed":
            target_id = str(params.get("targetId", ""))
            order = self._shown_tab_ids()
            self._tabs.pop(target_id, None)
            self._refused.pop(target_id, None)
            self._hidden.discard(target_id)
            self._closing.discard(target_id)
            if self._ownership is not None and target_id in self._owned:
                self._owned.discard(target_id)
                await self._ownership.remove(target_id)
            if target_id == self._target_id:
                # Closed elsewhere, as by another viewer of the session: the stream moves to a
                # neighbor, as a close from here does, rather than reconnecting to the first tab.
                async with self._tab_switch_lock:
                    if target_id != self._target_id:
                        # A tab action moved the stream off it meanwhile.
                        await self._send_state()
                        return
                    if not await self._show_neighbor_of(target_id, order):
                        raise ChromeBrowserError(
                            "the page was closed", close_code=WS_CLOSE_CHROME_BROWSER_PAGE_GONE
                        )
                return
            await self._send_state()
            return
        event_session_id = event.get("sessionId")
        if event_session_id is None:
            return
        if method == "Page.screencastFrame":
            if event_session_id in {self._session_id, self._incoming_session_id}:
                await self._handle_frame(params, str(event_session_id))
            return
        if event_session_id != self._session_id:
            return
        if method in {"Page.frameStartedLoading", "Page.frameStoppedLoading"}:
            if params.get("frameId") == self._main_frame_id:
                self._loading = method == "Page.frameStartedLoading"
                await self._send_state()
        elif method == "Page.frameNavigated":
            if params.get("frame", {}).get("id") == self._main_frame_id:
                await self._forget_page_size()
                await self._reconcile_or_retry()
                await self._send_state()
        elif method == "Page.navigatedWithinDocument":
            await self._send_state()
        elif method == "Page.javascriptDialogOpening":
            await self._handle_dialog(params)

    async def _handle_frame(self, params: Mapping[str, Any], session_id: str) -> None:
        # Acknowledge at once; the viewer, not Chrome, is what gets paced.
        await self._cdp.notify(
            "Page.screencastFrameAck",
            {"sessionId": params.get("sessionId")},
            session_id=session_id,
        )
        metadata = params.get("metadata", {})
        sequence = self._frames.next_sequence()
        jpeg = base64.b64decode(params.get("data", ""))
        frame = encode_frame(
            sequence,
            round(metadata.get("deviceWidth", 0)),
            round(metadata.get("deviceHeight", 0)),
            jpeg,
        )
        if self._frames.can_send(time.monotonic()):
            # Anything still queued is older than this frame.
            self._frames.waiting = None
            await self._send_frame(sequence, frame)
        else:
            self._frames.waiting = frame
            self._frames.waiting_sequence = sequence
        if self._measuring_frames(session_id):
            await self._match_quality_to_frames(jpeg, _number(metadata.get("deviceWidth")) or 0)

    async def _match_quality_to_frames(self, jpeg: bytes, css_width: float) -> None:
        # Chrome may send fewer pixels than asked for, e.g. one not launched at a high scale.
        density = jpeg_density(jpeg, css_width)
        if density is None:
            return
        self._frame_density = density
        if self._desired_screencast() != self._applied_screencast:
            await self._reconcile_or_retry()

    async def _send_frame(self, sequence: int, frame: bytes) -> None:
        self._frames.in_flight[sequence] = time.monotonic()
        async with self._send_lock:
            await self._viewer.send_bytes(frame)

    async def _handle_dialog(self, params: Mapping[str, Any]) -> None:
        # A screencast cannot show a dialog, and an open one blocks the page.
        kind = params.get("type")
        accept = kind in {"alert", "beforeunload"}
        await self._page("Page.handleJavaScriptDialog", {"accept": accept})
        await self._send_json(
            {
                "type": "notice",
                "message": (
                    f"The page opened a dialog ({kind}), which was "
                    f"{'accepted' if accept else 'dismissed'}."
                ),
            }
        )

    async def _pump_viewer(self) -> None:
        while True:
            message = await self._viewer.receive()
            if message.get("type") == "websocket.disconnect":
                return
            text = message.get("text")
            if text is None:
                continue
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            if isinstance(payload, dict):
                await self._handle_viewer_message(payload)

    async def _handle_viewer_message(self, payload: Mapping[str, Any]) -> None:
        kind = payload.get("type")
        if kind == "frame_ack":
            self._frames.in_flight.pop(_small_int(payload.get("seq"), maximum=2**53), None)
            if self._frames.waiting is not None and self._frames.can_send(time.monotonic()):
                frame, sequence = self._frames.waiting, self._frames.waiting_sequence
                self._frames.waiting = None
                await self._send_frame(sequence, frame)
            return
        # A read-only viewer may still size its own frames, but not the page.
        if self._read_only and kind != "resize":
            return
        if kind in _AGENT_EXCLUSIVE_CONTROLS and agent_is_driving_tab(self._target_id):
            await self._note_agent_busy(kind, payload)
            return
        failed = _FailedTabAction.of(kind, payload)
        try:
            if failed is None:
                await self._handle_control(kind, payload)
            else:
                async with self._tab_switch_lock:
                    await self._handle_control(kind, payload)
        except CdpCommandError:
            # Chrome refuses commands while a page is being replaced; the viewer can retry.
            await self._send_notice("The browser didn't accept that. Try again.", failed)
        except TimeoutError:
            # A slow page answers a navigation late; the stream keeps going meanwhile.
            await self._send_notice("The browser is taking a while to respond.", failed)

    async def _note_agent_busy(self, kind: object, payload: Mapping[str, Any]) -> None:
        """Tell the viewer, now and then, that its input lost to the agent's action."""
        if kind == "mouse" and payload.get("event") != "down":
            # Pointer moves are constant; only a press is worth a notice.
            return
        now = time.monotonic()
        if now - self._agent_notice_at < _AGENT_BUSY_NOTICE_INTERVAL_S:
            return
        self._agent_notice_at = now
        await self._send_json({"type": "notice", "message": _AGENT_BUSY_NOTICE})

    def _track_held(self, method: str, params: Mapping[str, Any]) -> None:
        """Remember the viewer's pressed keys and buttons, with the input releasing each."""
        event_type = params.get("type")
        if method == "Input.dispatchMouseEvent" and params.get("button") not in {None, "none"}:
            held = f"mouse:{params['button']}"
            if event_type == "mousePressed":
                release = {**params, "type": "mouseReleased", "buttons": 0, "clickCount": 1}
                self._viewer_held[held] = (method, release)
            elif event_type == "mouseReleased":
                self._viewer_held.pop(held, None)
        elif method == "Input.dispatchKeyEvent":
            held = f"key:{params.get('code') or params.get('key')}"
            if event_type in {"keyDown", "rawKeyDown"}:
                release = {
                    key: params[key]
                    for key in ("key", "code", "windowsVirtualKeyCode")
                    if key in params
                }
                self._viewer_held[held] = (method, {"type": "keyUp", **release, "modifiers": 0})
            elif event_type == "keyUp":
                self._viewer_held.pop(held, None)

    async def release_held_input(self) -> None:
        """Release what the viewer holds down, so an agent action starts with nothing held."""
        held, self._viewer_held = self._viewer_held, {}
        for method, params in held.values():
            with contextlib.suppress(CdpCommandError, ConnectionError, TimeoutError):
                await self._page(method, params)

    async def _handle_control(self, kind: object, payload: Mapping[str, Any]) -> None:
        if kind == "mouse":
            params = mouse_event_params(payload)
            if params is not None:
                self._track_held("Input.dispatchMouseEvent", params)
                await self._page_notify("Input.dispatchMouseEvent", params)
        elif kind == "key":
            params = key_event_params(payload)
            if params is not None:
                self._track_held("Input.dispatchKeyEvent", params)
                await self._page_notify("Input.dispatchKeyEvent", params)
        elif kind == "text":
            text = payload.get("text")
            if isinstance(text, str) and 0 < len(text) <= _MAX_INSERT_TEXT_CHARS:
                await self._page_notify("Input.insertText", {"text": text})
        elif kind == "resize":
            await self._resize(payload)
        elif kind == "navigate":
            url = navigable_url(payload.get("url"))
            if url is None:
                await self._send_notice(_WEB_ADDRESSES_ONLY)
            else:
                await self._page("Page.navigate", {"url": url})
        elif kind in {"back", "forward"}:
            await self._step_history(-1 if kind == "back" else 1)
        elif kind == "reload":
            await self._page("Page.reload")
        elif kind == "select_tab":
            tab_id = await self._pickable_tab(payload.get("id"))
            if tab_id is not None and tab_id != self._target_id:
                if not await self._attach(tab_id):
                    await self._send_refused_notice(_FailedTabAction("select_tab", tab_id))
        elif kind == "new_tab":
            await self._open_requested_tab(
                payload.get("url"), _request_id(payload.get("request_id"))
            )
        elif kind == "close_tab":
            await self._close_tab(payload.get("id"))

    async def _send_notice(self, message: str, failed: _FailedTabAction | None = None) -> None:
        notice: dict[str, Any] = {"type": "notice", "message": message}
        if failed is not None:
            notice["failed_tab_action"] = failed.action
            if failed.tab_id is not None:
                notice["tab_id"] = failed.tab_id
        await self._send_json(notice)

    async def _send_refused_notice(self, failed: _FailedTabAction) -> None:
        await self._send_notice("Chrome doesn't allow showing that tab.", failed)
        await self._send_state()

    async def _open_requested_tab(self, raw_url: object, request_id: str | None) -> None:
        """Open the tab a viewer asked for, once per *request_id*, and say how it went."""
        if request_id is None:
            await self._open_new_tab(raw_url, None)
            return
        key = (self._tab_requests.scope, request_id)
        opening = _tab_requests_in_flight.get(key)
        if opening is not None:
            # Another connection of the session is opening it, and its answer is shared. Cut
            # short before showing a tab, it leaves none, so this one asks again once it ends,
            # without holding up its viewer's input meanwhile.
            task = asyncio.create_task(self._ask_again_once_ended(opening, raw_url, request_id))
            self._waiting_requests.add(task)
            task.add_done_callback(self._waiting_requests.discard)
            return
        # Reserved before reading, so another connection can't finish it in between.
        done = _tab_requests_in_flight[key] = asyncio.Event()
        try:
            self._request_answers = await self._read_answers()
            if await self._still_answered(request_id):
                # Asked again after a lost connection: the answer goes out again.
                await self._send_state()
                return
            await self._open_new_tab(raw_url, request_id)
        finally:
            del _tab_requests_in_flight[key]
            done.set()

    async def _ask_again_once_ended(
        self, opening: asyncio.Event, raw_url: object, request_id: str
    ) -> None:
        """Take *request_id* up again once another connection's open of it ends, either way."""
        await opening.wait()
        try:
            # As the viewer's message, so it takes the tab-switch lock and failures send notices.
            await self._handle_viewer_message(
                {"type": "new_tab", "url": raw_url, "request_id": request_id}
            )
        except Exception as exc:  # noqa: BLE001 - its viewer's next connection asks again
            # A viewer leaving cancels this task, so what reaches here failed otherwise.
            _logger.warning("Chrome browser couldn't take up a new-tab request again: %s", exc)

    async def _answer_request(self, request_id: str | None, tab_id: str | None) -> None:
        """Record how *request_id* ended; kept and recorded later if the record fails now."""
        if request_id is None:
            return
        self._request_answers = self._request_answers.with_answer(request_id, tab_id)
        # Kept for every connection before the write, which the viewer leaving can cut short:
        # a retry on another connection then still finds it, rather than opening a second tab.
        scope = self._tab_requests.scope
        unrecorded = _unrecorded_tab_requests.get(scope, ChromeTabRequests())
        _unrecorded_tab_requests[scope] = unrecorded.with_answer(request_id, tab_id)
        try:
            self._request_answers = await self._tab_requests.record(request_id, tab_id)
        except Exception as exc:  # noqa: BLE001 - kept above, and recorded on a later read
            _logger.warning("Couldn't record a Chrome browser tab request yet: %s", exc)
            return
        current = _unrecorded_tab_requests.get(scope)
        if current is None:
            return
        still = [answer for answer in current.answers if answer.request_id != request_id]
        if still:
            _unrecorded_tab_requests[scope] = ChromeTabRequests(
                answers=still, answered_at=current.answered_at
            )
        else:
            del _unrecorded_tab_requests[scope]

    async def _read_answers(self) -> ChromeTabRequests:
        """The session's answers: those recorded, and any not recorded yet, tried again now."""
        scope = self._tab_requests.scope
        answers = await self._tab_requests.read()
        unrecorded = _unrecorded_tab_requests.get(scope)
        if unrecorded is None:
            return answers
        # Left in place while recording, so another connection reading meanwhile still has them.
        recorded: set[str] = set()
        for answer in unrecorded.answers:
            if answers.answered(answer.request_id):
                recorded.add(answer.request_id)
                continue
            try:
                answers = await self._tab_requests.record(answer.request_id, answer.tab_id)
            except Exception:  # noqa: BLE001 - tried again on the next read
                continue
            recorded.add(answer.request_id)
        # Answers kept while this read recorded others stay too.
        current = _unrecorded_tab_requests.get(scope, ChromeTabRequests())
        still = [answer for answer in current.answers if answer.request_id not in recorded]
        if still:
            _unrecorded_tab_requests[scope] = ChromeTabRequests(
                answers=still, answered_at=current.answered_at
            )
        else:
            _unrecorded_tab_requests.pop(scope, None)
        for answer in still:
            if not answers.answered(answer.request_id):
                answers = answers.with_answer(answer.request_id, answer.tab_id)
        return answers

    async def _still_answered(self, request_id: str) -> bool:
        """Whether *request_id*'s answer holds: failed, or its tab still open in Chrome.

        A tab this connection hasn't heard of yet, as one another connection opened just now,
        is looked up in Chrome rather than taken as gone.
        """
        if not self._request_answers.answered(request_id):
            return False
        tab_id = self._request_answers.opened.get(request_id)
        if (
            tab_id is None
            or tab_id in self._tabs
            or tab_id in self._refused
            or tab_id in self._hidden
        ):
            return True
        targets = (await self._cdp.command("Target.getTargets")).get("targetInfos", [])
        found = next((t for t in targets if str(t.get("targetId", "")) == tab_id), None)
        if found is None:
            return False
        self._note_tab(found)
        await self._sync_owned()
        return True

    async def _open_new_tab(self, raw_url: object, request_id: str | None) -> None:
        """Open a tab of this session's, blank or at *raw_url*, and show it."""
        url = None
        if raw_url is not None:
            url = navigable_url(raw_url)
            if url is None:
                await self._answer_request(request_id, None)
                await self._send_notice(_WEB_ADDRESSES_ONLY, _FailedTabAction("new_tab"))
                await self._send_state()
                return
        shown_before = self._target_id
        try:
            shown = await self._show_new_tab()
        except BaseException as exc:
            # Shown already when only reporting its state failed, or when the open was cut short,
            # as when the viewer just left: it still gets its page, then its answer, so asking
            # again opens no second tab.
            opened = self._target_id if self._target_id != shown_before else None
            if opened is None and not isinstance(exc, Exception):
                # Cut short before any tab was shown: left unanswered, so asking again opens it.
                raise
            if opened is not None:
                with contextlib.suppress(Exception):
                    await self._load_page_in_new_tab(url)
            await self._answer_request(request_id, opened)
            # The answer goes out with the next state, even if no event comes to send one.
            self._state_unsent = True
            raise
        if not shown:
            await self._answer_request(request_id, None)
            await self._send_refused_notice(_FailedTabAction("new_tab"))
            return
        # Nothing else switches tabs meanwhile (the switch lock), so the shown tab is the new one.
        created = self._target_id
        # Loaded before the answer, so a tab answered as opened has its page or a notice.
        try:
            problem = await self._load_page_in_new_tab(url)
        finally:
            await self._answer_request(request_id, created)
        if problem is not None:
            # The tab is open and shown; only loading its page failed.
            await self._send_notice(problem)
        if request_id is not None:
            await self._send_state()

    async def _load_page_in_new_tab(self, url: str | None) -> str | None:
        """Load *url* in the tab just opened, once it is this session's; returns why it didn't.

        Not before: another session may claim a new tab first, and must not see the address.
        """
        if url is None:
            return None
        try:
            await self._page("Page.navigate", {"url": url})
        except CdpCommandError:
            return "The browser didn't open that page. Try again."
        except TimeoutError:
            return "The browser is taking a while to respond."
        return None

    async def _show_new_tab(self) -> bool:
        """Open a blank tab of this session's and show it; False when Chrome won't show it.

        :raises CdpCommandError: When other sessions keep claiming the new tabs; the
            shown tab stays as it is.
        """
        try:
            created_id = await self._create_own_tab()
        except ChromeBrowserError as exc:
            # Fatal while a viewer attaches; during its action the shown tab is still fine.
            raise CdpCommandError(str(exc)) from exc
        try:
            if await self._attach(created_id):
                return True
        except BaseException:
            # Once the stream moved to it, only reporting its state failed; it stays open. Before
            # that, even cut short, nothing shows it, so it goes.
            if self._target_id != created_id:
                await self._close_quietly(created_id)
            raise
        # A tab no viewer can show would stay open until the runner stops.
        await self._close_quietly(created_id)
        return False

    async def _close_quietly(self, target_id: str) -> None:
        with contextlib.suppress(CdpCommandError, TimeoutError):
            await self._cdp.command("Target.closeTarget", {"targetId": target_id})

    async def _close_tab(self, raw_id: object) -> None:
        """Close one of this session's tabs; closing the shown one shows a neighbor first.

        A burst of closes, such as Close all tabs, arrives before Chrome reports the
        earlier ones gone, so a tab being closed is never picked as the next one.
        """
        tab_id = await self._pickable_tab(raw_id)
        if tab_id is None:
            return
        order = self._shown_tab_ids()
        self._closing.add(tab_id)
        self._closing_shown = tab_id == self._target_id
        try:
            if self._closing_shown:
                await self._show_instead_of(tab_id, order)
            await self._cdp.command("Target.closeTarget", {"targetId": tab_id})
        except Exception:
            # The tab stays open, so it goes back on the viewer's list.
            self._closing.discard(tab_id)
            self._closing_shown = False
            with contextlib.suppress(Exception):
                await self._send_state()
            raise
        finally:
            self._closing_shown = False
        await self._send_state()

    async def _show_instead_of(self, closing_id: str, order: list[str]) -> None:
        """Move the stream off *closing_id*: to a neighbor, else a new blank tab.

        :raises CdpCommandError: When Chrome won't show even a new blank tab; the
            stream stays on *closing_id*.
        """
        if await self._show_neighbor_of(closing_id, order):
            return
        if not await self._show_new_tab():
            raise CdpCommandError("Chrome refused the new tab")

    async def _show_neighbor_of(self, closing_id: str, order: list[str]) -> bool:
        """Show the tab before *closing_id* in *order*, else after it, as Browser pages do.

        :returns: False when no other tab of the viewer's could be shown.
        """
        index = order.index(closing_id) if closing_id in order else len(order)
        for target_id in [*reversed(order[:index]), *order[index + 1 :]]:
            if target_id not in self._shown_tab_ids():
                continue
            try:
                if await self._attach(target_id):
                    return True
            except (CdpCommandError, TimeoutError):
                # E.g. the tab closed meanwhile; the next one may still do.
                continue
        return False

    async def _resize(self, payload: Mapping[str, Any]) -> None:
        viewport = clamp_viewport(payload.get("width"), payload.get("height"))
        if viewport is None:
            return
        scale = clamp_device_scale_factor(payload.get("device_scale_factor"), viewport)
        if scale != self._device_scale_factor:
            # Until a new frame is measured, the viewer's density is the guess.
            self._frame_density = None
        self._device_scale_factor = scale
        self._frame_cap = None if scale is None else frame_cap(viewport, scale)
        if not self._read_only:
            self._viewport = viewport
        # Anything Chrome refused earlier is tried again here too.
        await self._reconcile()

    async def _step_history(self, offset: int) -> None:
        history = await self._page("Page.getNavigationHistory")
        entries = history.get("entries", [])
        index = history.get("currentIndex", 0) + offset
        if 0 <= index < len(entries):
            await self._page("Page.navigateToHistoryEntry", {"entryId": entries[index]["id"]})


async def attach_to_tab(cdp: CdpConnection, target_id: str) -> str | None:
    """
    Attach a DevTools session to *target_id*.

    :returns: The session id, or ``None`` when policy blocks debugging the page.
    :raises CdpCommandError: When the attach fails for another reason.
    """
    try:
        attached = await cdp.command(
            "Target.attachToTarget", {"targetId": target_id, "flatten": True}
        )
    except CdpCommandError as exc:
        if str(exc) != _ATTACH_NOT_ALLOWED:
            raise
        return None
    return str(attached["sessionId"])


async def create_session_tab(
    cdp: CdpConnection,
    ownership: TabOwnership | None,
    *,
    on_created: Callable[[str], None] | None = None,
) -> str:
    """
    Open a blank tab, in its own window when sessions share Chrome, and record it.

    Another session may claim a new tab before it is recorded for this one;
    that tab stays theirs and another is opened.

    :param on_created: Called with each tab Chrome opens, before it is claimed.
    :returns: The new tab's target id.
    """
    params: dict[str, Any] = {"url": "about:blank"}
    if ownership is not None:
        # Chrome paints only the front tab of a window, so sessions sharing one freeze.
        params["newWindow"] = True
    for _attempt in range(_CREATE_TAB_ATTEMPTS):
        created = await cdp.command("Target.createTarget", params)
        created_id = str(created["targetId"])
        if on_created is not None:
            on_created(created_id)
        if ownership is None:
            return created_id
        try:
            added = await ownership.add(created_id)
        except BaseException:
            # Unrecorded, no session would ever close it; the next attach would claim it.
            with contextlib.suppress(CdpCommandError, TimeoutError):
                await cdp.command("Target.closeTarget", {"targetId": created_id})
            raise
        if added:
            return created_id
    raise ChromeBrowserError(
        "Chrome browser tabs kept going to other sessions",
        close_code=WS_CLOSE_CHROME_BROWSER_UNREACHABLE,
    )


async def connect_cdp(websocket_url: str) -> CdpConnection:
    import websockets.asyncio.client

    try:
        transport = await websockets.asyncio.client.connect(
            websocket_url,
            max_size=_CDP_MAX_MESSAGE_BYTES,
            # Chrome answers no pings on this socket; the event stream shows liveness.
            ping_interval=None,
            open_timeout=_DISCOVERY_TIMEOUT_S,
        )
    except Exception as exc:
        raise ChromeBrowserError(
            "Chrome browser is not reachable",
            close_code=WS_CLOSE_CHROME_BROWSER_UNREACHABLE,
        ) from exc
    return CdpConnection(transport)


async def bridge_chrome_browser_to_websocket(
    websocket: ViewerSocket,
    *,
    read_only: bool,
    cdp_url: str | None = None,
    session_id: str | None = None,
    state_file: Path | None = None,
) -> None:
    """
    Stream the configured Chrome to an accepted viewer WebSocket until it closes.

    :param websocket: The viewer's WebSocket; the caller has accepted it.
    :param read_only: Drop the viewer's input and navigation.
    :param cdp_url: The DevTools endpoint; defaults to the runner's environment.
    :param session_id: The viewer's session, which owns the tabs it sees when
        the host owns Chrome.
    :param state_file: The host's state file; defaults to the runner's environment.
    """
    endpoint = cdp_url if cdp_url is not None else configured_cdp_url()
    state_path = state_file if state_file is not None else configured_state_file()
    ownership = (
        TabOwnership(session_id, state_path, runner_id=os.environ.get(RUNNER_ID_ENV_VAR) or None)
        if session_id is not None and state_path is not None
        else None
    )
    cdp: CdpConnection | None = None
    try:
        if endpoint is None:
            raise ChromeBrowserError(
                "no Chrome browser is configured on this host",
                close_code=WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED,
            )
        profile_setup = configured_profile_setup()
        if state_path is not None:
            if await asyncio.to_thread(host_chrome_turned_off, state_path):
                raise ChromeBrowserError(
                    "the host's Chrome browser is turned off",
                    close_code=WS_CLOSE_CHROME_BROWSER_NOT_CONFIGURED,
                )
            state = await asyncio.to_thread(read_state, state_path)
            if state.setup.state == SETUP_RUNNING:
                # Setup holds Chrome, and reopens and records each session's tabs
                # before it ends; attaching earlier would claim them. The host may
                # run setup on the server's setting, which this runner may lack.
                setting_up = ProfileStatus.setting_up(state.setup)
                await websocket.send_text(json.dumps(setting_up.to_message()))
                raise ChromeBrowserError(
                    "Chrome browser setup is running",
                    close_code=WS_CLOSE_CHROME_BROWSER_SETTING_UP,
                )
        websocket_url = await resolve_browser_websocket_url(validate_cdp_url(endpoint))
        cdp = await connect_cdp(websocket_url)
        await ChromeBrowserSession(
            websocket,
            cdp,
            read_only=read_only,
            ownership=ownership,
            profile_setup=profile_setup,
            profile_state=ProfileStateReader(state_path),
            tab_requests=ownership or remembered_tab_requests(session_id, websocket_url),
        ).run()
    except ChromeBrowserError as exc:
        if exc.close_code == WS_CLOSE_CHROME_BROWSER_UNREACHABLE and ownership is not None:
            # The host records why it couldn't start Chrome, e.g. its port is taken.
            if launch_error := await ownership.launch_error():
                with contextlib.suppress(Exception):
                    await websocket.send_text(
                        json.dumps({"type": "notice", "message": launch_error})
                    )
        with contextlib.suppress(Exception):
            await websocket.close(code=exc.close_code, reason=str(exc))
    except Exception:
        _logger.exception("Chrome browser bridge failed")
        with contextlib.suppress(Exception):
            await websocket.close(
                code=WS_CLOSE_CHROME_BROWSER_UNREACHABLE, reason="Chrome browser bridge failed"
            )
    finally:
        if cdp is not None:
            await cdp.close()


def register_chrome_browser_routes(app: FastAPI) -> None:
    """Add the Chrome browser attach route to the runner app."""

    @app.websocket("/v1/sessions/{session_id}/resources/chrome_browser/attach")
    async def chrome_browser_attach_ws(
        websocket: WebSocket,
        session_id: str,
        read_only: bool = Query(default=False),
    ) -> None:
        # The server authorized the viewer for this session before relaying it here.
        _logger.debug("Chrome browser attach for session %s", session_id)
        await websocket.accept()
        await bridge_chrome_browser_to_websocket(
            websocket, read_only=read_only, session_id=session_id
        )
