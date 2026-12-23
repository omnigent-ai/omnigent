"""Signing the host-owned Chrome's profile in to a work account, once, in a window.

Some sites admit only a browser profile signed in to a managed work account, and
the identity provider checks the Chrome profile itself, so signing in on a page
in the tab is not enough. :class:`ChromeProfileSetup` runs the one-time sign-in:

1. Record ``setting_up``, save the pages each session has open (or stop, if
   Chrome can't list them), and hold the host's Chrome
   (:meth:`ChromeBrowserHost.hold_for_setup`).
2. Launch Chrome VISIBLE on the same profile at the deployment's
   ``setup_start_url``, or at a start page the owner chose, which needs no
   setting. Its DevTools connection is a pipe only the host holds, so runners
   and agents see the usual port refuse and can't drive the window.
3. Follow the sign-in. A work account moves into a new profile window and
   closes the first tab; that window's tab is adopted, not taken as the end.
4. Finish when a tab in a profile other than the first window's reaches
   ``setup_done_pattern``; without one, when the window closes. A re-run in a
   profile already set up and signed in also finishes in that profile. Either
   way ``Local State`` must then show a signed-in account, or setup fails.
5. Record the profile folder Chrome used, relaunch headless with
   ``--profile-directory`` on the same port, and reopen each session's pages
   in place of Chrome's startup tab.

The window may stay open as long as the user needs: an identity provider's sign-in,
MFA and Chrome's work-profile prompt can take a while without a page changing. Setup
whose window closes without an account relaunches Chrome as it was and reports a fixed
reason; however it ends, the profile Chrome ended signed in on is recorded, so the next
launch uses it. Outcomes are logged as those reasons, never as page URLs.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import dataclasses
import json
import logging
import os
import platform
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import psutil

from omnigent.host.chrome_browser_host import (
    PROFILE_KEY_STORE_SWITCHES,
    ChromeBrowserHost,
    ChromeBrowserMode,
    find_chrome_binary,
    terminate_process_tree,
    wipe_profile,
)
from omnigent.runner.chrome_browser import (
    CdpConnection,
    connect_cdp,
    navigable_url,
    resolve_browser_websocket_url,
)
from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup
from omnigent.runner.chrome_browser_state import (
    SETUP_FAILED,
    SETUP_IDLE,
    SETUP_RUNNING,
    ChromeBrowserSetup,
    ChromeBrowserState,
    read_state,
    update_state,
)

_logger = logging.getLogger(__name__)

_RATE_LIMIT_STARTS: Final[int] = 3
_RATE_LIMIT_WINDOW_S: Final[float] = 600.0
# A sign-in that moves into a new profile closes the first tab before the new
# window's tab may show up; wait this long before calling the window closed.
_LAST_TAB_GRACE_S: Final[float] = 2.0
_CLOSE_GRACE_S: Final[float] = 10.0
_RELAUNCH_TIMEOUT_S: Final[float] = 60.0
# Reading the tabs before setup retries briefly, e.g. across a Chrome restart.
_TAB_READ_ATTEMPTS: Final[int] = 3
_TAB_READ_RETRY_S: Final[float] = 1.0
_PIPE_LIMIT_BYTES: Final[int] = 64 * 1024 * 1024
_LOCAL_STATE: Final[str] = "Local State"
# Pages worth reopening after setup; Chrome's own pages are not.
_REOPENABLE_SCHEMES: Final[tuple[str, ...]] = ("http://", "https://")

# Chrome reads DevTools commands from fd 3 and writes replies to fd 4 under
# --remote-debugging-pipe. This trampoline moves the pipe ends there, then runs Chrome.
_PIPE_TRAMPOLINE: Final[str] = (
    "import fcntl, os, sys\n"
    "fds = [int(fd) for fd in sys.argv[1:3]]\n"
    "src, dst = (fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10) for fd in fds)\n"
    "[os.close(fd) for fd in fds]\n"
    "os.dup2(src, 3)\n"
    "os.dup2(dst, 4)\n"
    "os.execvp(sys.argv[3], sys.argv[3:])\n"
)

# Fixed failure reasons: code -> what the tab shows.
REASON_WINDOW_CLOSED: Final[str] = "window_closed"
REASON_CHROME_EXITED: Final[str] = "chrome_exited"
REASON_LAUNCH_FAILED: Final[str] = "launch_failed"
REASON_CANCELLED: Final[str] = "cancelled"
REASON_INTERRUPTED: Final[str] = "interrupted"
REASON_NOT_SIGNED_IN: Final[str] = "not_signed_in"
REASON_FAILED: Final[str] = "failed"
REASON_TABS_UNREADABLE: Final[str] = "tabs_unreadable"
FAILURE_MESSAGES: Final[Mapping[str, str]] = {
    REASON_WINDOW_CLOSED: "Browser setup stopped: the Chrome window closed before sign-in ended.",
    REASON_CHROME_EXITED: "Browser setup stopped: Chrome quit before sign-in finished.",
    REASON_LAUNCH_FAILED: "Browser setup couldn't open a Chrome window on this host.",
    REASON_CANCELLED: "Browser setup was cancelled.",
    REASON_INTERRUPTED: "Browser setup stopped because the host restarted.",
    REASON_NOT_SIGNED_IN: "Browser setup ended, but Chrome isn't signed in to an account.",
    REASON_FAILED: "Browser setup failed on this host.",
    REASON_TABS_UNREADABLE: (
        "Browser setup didn't start: the host couldn't read Chrome's open tabs. Try again."
    ),
}

INVALID_START_PAGE: Final[str] = "The start page must be an http:// or https:// address."

# Results of ChromeProfileSetup.start().
START_STARTED: Final[str] = "started"
START_ALREADY_RUNNING: Final[str] = "already_running"
START_RATE_LIMITED: Final[str] = "rate_limited"
START_UNAVAILABLE: Final[str] = "unavailable"
# Results of ChromeProfileSetup.reset().
RESET_OK: Final[str] = "ok"
RESET_BUSY: Final[str] = "busy"
RESET_UNAVAILABLE: Final[str] = "unavailable"


@dataclasses.dataclass(frozen=True)
class SetupStartResult:
    status: str
    setup_id: str | None = None
    error: str | None = None
    # The running setup ends when its window closes signed in, so the tab says to close it.
    close_when_done: bool = False


@dataclasses.dataclass(frozen=True)
class SetupOutcome:
    """How one setup ended; *reason* is a fixed code from :data:`FAILURE_MESSAGES`."""

    setup_id: str
    success: bool
    reason: str | None = None

    @property
    def message(self) -> str | None:
        return FAILURE_MESSAGES.get(self.reason) if self.reason else None


def setup_chrome_command(
    binary: str,
    *,
    profile_dir: Path,
    profile_directory: str | None,
    start_url: str,
) -> list[str]:
    """Return the command line for the visible setup Chrome."""
    # Visible, not headless: headless Chrome has no WebAuthn UI, so an identity
    # provider's passkey or security-key prompt would hang there forever.
    command = [
        binary,
        # DevTools over a pipe only the host holds; nothing listens on a port.
        "--remote-debugging-pipe",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        *PROFILE_KEY_STORE_SWITCHES,
    ]
    if profile_directory:
        command.append(f"--profile-directory={profile_directory}")
    if navigable_url(start_url) is None:
        raise ValueError("The setup start page must be an http(s) URL")
    # "--" ends Chrome's switches, so the URL can never be read as one.
    command.extend(["--", start_url])
    return command


def host_can_show_window(
    environ: Mapping[str, str] | None = None, system: str | None = None
) -> bool:
    """Whether this host has a screen for the setup window."""
    env = os.environ if environ is None else environ
    system = sys.platform if system is None else system
    if system == "darwin":
        return True
    if system.startswith("linux"):
        return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
    return False


def _signed_in(profile_dir: Path, name: str, entry: object) -> bool:
    if isinstance(entry, dict) and (entry.get("user_name") or entry.get("gaia_id")):
        return True
    try:
        preferences = json.loads((profile_dir / name / "Preferences").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(preferences, dict) and bool(preferences.get("account_info"))


def _local_state_profiles(profile_dir: Path) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Chrome's ``Local State`` ``profile`` section and its ``info_cache``, if readable."""
    try:
        local_state = json.loads((profile_dir / _LOCAL_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    profile = local_state.get("profile") if isinstance(local_state, dict) else None
    if not isinstance(profile, dict):
        return None
    info_cache = profile.get("info_cache")
    if not isinstance(info_cache, dict):
        return None
    return profile, info_cache


def profile_signed_in(profile_dir: Path, name: str) -> bool:
    """Whether ``Local State`` in *profile_dir* shows an account for profile folder *name*."""
    profiles = _local_state_profiles(profile_dir)
    return (
        profiles is not None
        and name in profiles[1]
        and _signed_in(profile_dir, name, profiles[1][name])
    )


def signed_in_profile(profile_dir: Path) -> str | None:
    """Return the profile folder in *profile_dir* signed in to an account, if any.

    Reads Chrome's ``Local State``: the last-used profile first, then recently
    active ones, then the rest. Chrome writes the file as it exits, so read it
    after the setup Chrome has stopped.
    """
    profiles = _local_state_profiles(profile_dir)
    if profiles is None:
        return None
    profile, info_cache = profiles
    active = profile.get("last_active_profiles")
    ordered = [profile.get("last_used"), *(active if isinstance(active, list) else [])]
    ordered += sorted(info_cache)
    for name in ordered:
        if isinstance(name, str) and name in info_cache:
            if _signed_in(profile_dir, name, info_cache[name]):
                return name
    return None


def ended_on_profile(profile_dir: Path) -> str | None:
    """The profile folder Chrome last used, when it's signed in to an account; else None.

    Unlike :func:`signed_in_profile`, never another signed-in profile: what a window ended
    on, not any account the profile folder holds.
    """
    profiles = _local_state_profiles(profile_dir)
    if profiles is None:
        return None
    profile, info_cache = profiles
    name = profile.get("last_used")
    if isinstance(name, str) and name in info_cache:
        if _signed_in(profile_dir, name, info_cache[name]):
            return name
    return None


class _PipeTransport:
    """DevTools over ``--remote-debugging-pipe``: NUL-terminated JSON messages."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer

    async def send(self, message: str) -> None:
        self._writer.write(message.encode("utf-8") + b"\0")
        await self._writer.drain()

    async def recv(self) -> str:
        return (await self._reader.readuntil(b"\0"))[:-1].decode("utf-8")

    async def close(self) -> None:
        self._writer.close()
        with contextlib.suppress(Exception):
            await self._writer.wait_closed()


async def _launch_pipe_chrome(
    command: Sequence[str], log_file: Path
) -> tuple[asyncio.subprocess.Process, CdpConnection]:
    """Start *command* with its DevTools pipe on fds 3 and 4; return it and its connection."""
    to_chrome_read, to_chrome_write = os.pipe()
    from_chrome_read, from_chrome_write = os.pipe()
    child_fds = (to_chrome_read, from_chrome_write)
    try:
        with open(log_file, "ab") as log:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                # Isolated: no site packages or environment hooks before Chrome runs.
                "-I",
                "-c",
                _PIPE_TRAMPOLINE,
                str(to_chrome_read),
                str(from_chrome_write),
                *command,
                pass_fds=child_fds,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=log,
                start_new_session=True,
            )
    except BaseException:
        for fd in (*child_fds, to_chrome_write, from_chrome_read):
            os.close(fd)
        raise
    for fd in child_fds:
        os.close(fd)
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=_PIPE_LIMIT_BYTES)
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), os.fdopen(from_chrome_read, "rb", 0)
    )
    write_transport, write_protocol = await loop.connect_write_pipe(
        asyncio.streams.FlowControlMixin, os.fdopen(to_chrome_write, "wb", 0)
    )
    writer = asyncio.StreamWriter(write_transport, write_protocol, None, loop)
    return process, CdpConnection(_PipeTransport(reader, writer))


def _is_page(info: Mapping[str, Any]) -> bool:
    return info.get("type") == "page" and bool(info.get("targetId"))


def _record_page(pages: dict[str, tuple[str, str]], info: Mapping[str, Any]) -> bool:
    """Note a page's URL and profile (``browserContextId``); False for non-pages."""
    if not _is_page(info):
        return False
    pages[str(info["targetId"])] = (
        str(info.get("url", "")),
        str(info.get("browserContextId", "")),
    )
    return True


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ChromeProfileSetup:
    """Runs profile setup and reset for one host's Chrome; one setup at a time."""

    def __init__(
        self,
        chrome: ChromeBrowserHost,
        *,
        setting: Callable[[], ChromeBrowserProfileSetup | None],
        on_completed: Callable[[SetupOutcome], Awaitable[None]] | None = None,
        binary: str | None = None,
        command_builder: Callable[..., Sequence[str]] = setup_chrome_command,
        can_show_window: Callable[[], bool] = host_can_show_window,
        last_tab_grace_s: float = _LAST_TAB_GRACE_S,
        relaunch_timeout_s: float = _RELAUNCH_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
        copying: Callable[[], bool] = lambda: False,
    ) -> None:
        """
        :param chrome: The host's Chrome, which setup holds while it runs.
        :param setting: Returns the deployment's setting now, or ``None`` when off.
        :param on_completed: Called with each setup's outcome, e.g. to tell the server.
        :param binary: Chrome to run; found with :func:`find_chrome_binary` when None.
        :param command_builder: Builds the setup command line; tests swap in a fake.
        :param can_show_window: Whether this host can show the setup window.
        :param last_tab_grace_s: How long a closed last tab waits for a new profile's tab.
        :param relaunch_timeout_s: How long to wait for headless Chrome after setup.
        :param clock: Monotonic clock for the rate limit and the last-tab grace.
        :param copying: Whether cookies are being copied into Chrome now; setup and
            a reset wait for that, as a copy waits for them.
        """
        self._chrome = chrome
        self._setting = setting
        self._on_completed = on_completed
        self._binary = binary
        self._command_builder = command_builder
        self._can_show_window = can_show_window
        self._last_tab_grace_s = last_tab_grace_s
        self._relaunch_timeout_s = relaunch_timeout_s
        self._clock = clock
        self._copying = copying
        self._starts: collections.deque[float] = collections.deque()
        self._task: asyncio.Task[None] | None = None
        self._setup_id: str | None = None
        self._cancel = asyncio.Event()
        self._resetting = False
        self._setup_process: asyncio.subprocess.Process | None = None
        self._reset_task: asyncio.Task[tuple[str, str | None]] | None = None
        # Set by close(): the host is stopping, so setup doesn't relaunch Chrome.
        self._stopping = False
        self._close_when_done = False

    @property
    def child_pid(self) -> int | None:
        """The setup Chrome's pid until asyncio has collected its exit status."""
        process = self._setup_process
        return process.pid if process is not None and process.returncode is None else None

    @property
    def running_setup_id(self) -> str | None:
        """The id of the setup running now, or None."""
        running = self._task is not None and not self._task.done()
        return self._setup_id if running else None

    def recover_interrupted(self) -> None:
        """Mark a setup the last host process left running as failed.

        Call before starting Chrome: a host killed mid-setup leaves ``setting_up``
        in the state file, which would otherwise hold every tab on setup.
        """

        def change(state: ChromeBrowserState) -> None:
            if state.setup.state == SETUP_RUNNING:
                _logger.info("Chrome browser setup was interrupted by a host restart")
                state.setup = ChromeBrowserSetup(
                    state=SETUP_FAILED,
                    started_by_session=state.setup.started_by_session,
                    message=FAILURE_MESSAGES[REASON_INTERRUPTED],
                )

        update_state(self._chrome.state_file, change)

    async def start(
        self, setup_id: str, session_id: str, start_url: str | None = None
    ) -> SetupStartResult:
        """Start setup for *session_id*, or say why not; returns once it is under way.

        :param start_url: A chosen start page, opened in place of the setting's
            ``setup_start_url``. With it, setup runs without a setting and also
            finishes when the window closes with Chrome signed in, as the chosen
            page may be on any site; a setting's ``setup_done_pattern`` still counts.
        """
        running = self.running_setup_id
        if running is not None:
            return SetupStartResult(
                START_ALREADY_RUNNING, setup_id=running, close_when_done=self._close_when_done
            )
        unavailable = self._unavailable_reason()
        if unavailable is not None:
            return SetupStartResult(START_UNAVAILABLE, error=unavailable)
        setting = self._setting()
        if start_url is not None:
            # Checked before the setting is built, which refuses an empty start page.
            if navigable_url(start_url) is None:
                return SetupStartResult(START_UNAVAILABLE, error=INVALID_START_PAGE)
            setting = (
                ChromeBrowserProfileSetup(setup_start_url=start_url)
                if setting is None
                else setting.model_copy(update={"setup_start_url": start_url})
            )
        if setting is None or setting.setup_start_url is None:
            return SetupStartResult(
                START_UNAVAILABLE, error="Browser setup isn't configured for this host."
            )
        if navigable_url(setting.setup_start_url) is None:
            return SetupStartResult(
                START_UNAVAILABLE, error="Browser setup's start page isn't an http(s) address."
            )
        now = self._clock()
        while self._starts and now - self._starts[0] >= _RATE_LIMIT_WINDOW_S:
            self._starts.popleft()
        if len(self._starts) >= _RATE_LIMIT_STARTS:
            return SetupStartResult(
                START_RATE_LIMITED,
                error="Browser setup was started 3 times in 10 minutes. Try again later.",
            )
        self._starts.append(now)
        self._setup_id = setup_id
        self._cancel = asyncio.Event()
        # A chosen start page always ends on a signed-in close; configured setups keep
        # their original steps, even those that also end on close.
        close_when_done = start_url is not None
        self._close_when_done = close_when_done
        began: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        # The task exists before any await, so a concurrent start joins it and a
        # cancel reaches it; it also finishes on its own if this handler is cancelled.
        self._task = asyncio.create_task(
            self._run(setup_id, session_id, setting, began, close_when_done=close_when_done),
            name="chrome-profile-setup",
        )
        await asyncio.shield(began)
        return SetupStartResult(START_STARTED, setup_id=setup_id, close_when_done=close_when_done)

    async def cancel(self, setup_id: str | None = None) -> bool:
        """Stop the running setup (*setup_id*, or whichever runs) and relaunch Chrome as it was."""
        task = self._task
        if task is None or task.done() or setup_id not in {None, self._setup_id}:
            return False
        self._cancel.set()
        with contextlib.suppress(Exception):
            await asyncio.shield(task)
        return True

    @property
    def busy(self) -> bool:
        """Whether a setup or a reset holds the host's Chrome now."""
        return self.running_setup_id is not None or self._resetting

    def status(self) -> tuple[str | None, ChromeBrowserState]:
        """The running setup's id, if any, and the host's state file."""
        return self.running_setup_id, read_state(self._chrome.state_file)

    async def reset(self, session_id: str | None = None) -> tuple[str, str | None]:
        """Delete the profile and its state except the port, and relaunch signed out.

        :param session_id: The session whose owner asked, for the log.
        :returns: ``(status, error)``: ``"ok"``, ``"busy"`` or ``"unavailable"``.
        """
        if self.running_setup_id is not None or self._resetting:
            return RESET_BUSY, "Browser setup is running; finish or cancel it first."
        if self._copying():
            return RESET_BUSY, "Cookies are being copied into the browser; wait for that first."
        if self._chrome.mode is not ChromeBrowserMode.RUNNING:
            return RESET_UNAVAILABLE, "The host's Chrome isn't running."
        self._resetting = True
        # Its own task, so a cancelled frame handler can't release Chrome while
        # the profile is still being deleted; close() waits for it too.
        self._reset_task = asyncio.create_task(
            self._run_reset(session_id), name="chrome-profile-reset"
        )
        return await asyncio.shield(self._reset_task)

    async def _run_reset(self, session_id: str | None) -> tuple[str, str | None]:
        try:
            try:
                # Inside the try: a hold that fails part-way still leaves Chrome held.
                await self._chrome.hold_for_setup()
                await asyncio.to_thread(self._wipe_profile)
            finally:
                # A stopping host stops Chrome next; relaunching it first is wasted.
                if not self._stopping:
                    await self._chrome.release_from_setup()
            if self._stopping:
                return RESET_UNAVAILABLE, "The host is stopping."
            if not await self._wait_for_relaunch():
                return RESET_UNAVAILABLE, "The profile was reset, but Chrome didn't restart."
        except (RuntimeError, OSError):
            _logger.exception("Could not reset the Chrome browser profile")
            return RESET_UNAVAILABLE, "The host couldn't reset its Chrome profile."
        finally:
            self._resetting = False
        _logger.info("Chrome browser profile was reset (asked from session %s)", session_id)
        return RESET_OK, None

    async def close(self) -> None:
        """Cancel a running setup and let a reset finish; for host shutdown."""
        self._stopping = True
        task = self._task
        if task is not None and not task.done():
            self._cancel.set()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(task), timeout=_CLOSE_GRACE_S * 3)
        reset = self._reset_task
        if reset is not None and not reset.done():
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(reset), timeout=_CLOSE_GRACE_S * 3)

    def sign_in_available(self) -> bool:
        """Whether this host has a screen and Chrome for a sign-in window the tab can offer."""
        return self._no_window_reason() is None and self._chrome_binary() is not None

    def _no_window_reason(self) -> str | None:
        if sys.platform == "win32":
            return "Browser setup isn't supported on Windows hosts yet."
        if not self._can_show_window():
            return "This host has no screen to show the sign-in window on."
        return None

    def _chrome_binary(self) -> str | None:
        return self._binary or find_chrome_binary()

    def _unavailable_reason(self) -> str | None:
        if self._resetting:
            return "The browser is being reset."
        if self._copying():
            return "Cookies are being copied into the browser; wait for that first."
        if (no_window := self._no_window_reason()) is not None:
            return no_window
        if self._chrome.mode is not ChromeBrowserMode.RUNNING:
            return "The host's Chrome isn't running."
        if self._chrome_binary() is None:
            return "Google Chrome is not installed on this host."
        return None

    async def _run(
        self,
        setup_id: str,
        session_id: str,
        setting: ChromeBrowserProfileSetup,
        began: asyncio.Future[None],
        *,
        close_when_done: bool = False,
    ) -> None:
        reason: str | None = REASON_FAILED
        held = recorded = False
        try:
            try:
                previous = await asyncio.to_thread(read_state, self._chrome.state_file)
                host_name = platform.node() or "this host"
                await self._write_setup(
                    ChromeBrowserSetup(
                        state=SETUP_RUNNING,
                        started_by_session=session_id,
                        message=f"Finish signing in in the Chrome window on {host_name}.",
                        close_when_done=close_when_done,
                    )
                )
                _logger.info("Chrome browser setup %s started", setup_id)
            finally:
                if not began.done():
                    began.set_result(None)
            if self._cancel.is_set():
                reason = REASON_CANCELLED
                return
            pages = await self._session_pages(previous)
            if pages is None:
                # Without them, the sessions' pages couldn't be reopened after setup.
                reason = REASON_TABS_UNREADABLE
                return
            # Before the await: a hold that fails part-way still leaves Chrome held.
            held = True
            await self._chrome.hold_for_setup()
            # Read before the setup window runs: Chrome rewrites Local State as it exits. Only
            # setup records a profile, including one it ended on without finishing, so a
            # signed-in recorded profile counts whether or not that setup completed.
            already_set_up = previous.profile_directory is not None and await asyncio.to_thread(
                profile_signed_in, self._chrome.profile_dir, previous.profile_directory
            )
            try:
                reason = await self._sign_in(
                    setting,
                    previous.profile_directory,
                    already_set_up,
                    close_ends_setup=close_when_done or setting.setup_done_pattern is None,
                )
            except Exception:
                # The window is stopped by now; what it signed in is still kept below.
                _logger.exception("Chrome browser setup %s window failed", setup_id)
                reason = REASON_FAILED
            # The profile Chrome ended signed in on, however the window ended: a work-account
            # sign-in moves to a new, managed one, which the next launch must use. Short of
            # success, only the one the window ended on: another signed-in profile isn't it.
            profile_directory = await asyncio.to_thread(
                signed_in_profile if reason is None else ended_on_profile,
                self._chrome.profile_dir,
            )
            if reason is None:
                if profile_directory is None:
                    reason = REASON_NOT_SIGNED_IN
                else:
                    await self._record_completed(profile_directory)
                    recorded = True
            elif profile_directory is not None and profile_directory != previous.profile_directory:
                await self._record_profile(profile_directory)
            if not self._stopping:
                await self._chrome.release_from_setup()
                held = False
                if await self._wait_for_relaunch():
                    await self._reopen(pages, previous.session_runners)
        except Exception:
            _logger.exception("Chrome browser setup %s failed", setup_id)
            # Past recording, the sign-in itself succeeded.
            reason = None if recorded else reason or REASON_FAILED
        finally:
            # A stopping host stops Chrome next; relaunching it first is wasted.
            if held and not self._stopping:
                with contextlib.suppress(Exception):
                    await self._chrome.release_from_setup()
            await self._finish(setup_id, session_id, reason)

    async def _sign_in(
        self,
        setting: ChromeBrowserProfileSetup,
        profile_directory: str | None,
        already_set_up: bool = False,
        *,
        close_ends_setup: bool = False,
    ) -> str | None:
        """Run the visible window to the end; return None on success, else a reason.

        :param already_set_up: The window opens in a profile an earlier setup signed in,
            so the done page there counts.
        :param close_ends_setup: Closing the window with Chrome signed in also ends setup.
        """
        binary = self._chrome_binary()
        if binary is None:
            return REASON_LAUNCH_FAILED
        command = list(
            self._command_builder(
                binary,
                profile_dir=self._chrome.profile_dir,
                profile_directory=profile_directory,
                start_url=setting.setup_start_url,
            )
        )
        try:
            process, cdp = await _launch_pipe_chrome(
                command, self._chrome.profile_dir.parent / "chrome-setup.log"
            )
        except OSError:
            _logger.exception("Could not start the Chrome browser setup window")
            return REASON_LAUNCH_FAILED
        self._setup_process = process
        try:
            ended = await self._follow(cdp, setting, already_set_up)
        except (ConnectionError, TimeoutError):
            ended = REASON_CHROME_EXITED
        finally:
            await self._stop_setup_chrome(process, cdp)
        if ended is None:
            return None
        if ended in {REASON_WINDOW_CLOSED, REASON_CHROME_EXITED} and close_ends_setup:
            if await asyncio.to_thread(signed_in_profile, self._chrome.profile_dir):
                return None
        return ended

    async def _follow(
        self, cdp: CdpConnection, setting: ChromeBrowserProfileSetup, already_set_up: bool
    ) -> str | None:
        """Watch the window's tabs; None when the done page loads, else why it ended."""
        try:
            await cdp.command("Target.setDiscoverTargets", {"discover": True})
            infos = (await cdp.command("Target.getTargets")).get("targetInfos", [])
        except (ConnectionError, TimeoutError):
            # The window never answered, e.g. Chrome refused a locked profile.
            return REASON_LAUNCH_FAILED
        pages: dict[str, tuple[str, str]] = {}
        for info in infos:
            _record_page(pages, info)
        # The profile the window opened in; a first work-account sign-in moves to
        # another, so the done page there counts only once that profile is set up.
        first_profiles = (
            set() if already_set_up else {profile for _url, profile in pages.values() if profile}
        )

        def is_done() -> bool:
            return any(
                setting.is_done_page(url) and (not first_profiles or profile not in first_profiles)
                for url, profile in pages.values()
            )

        # A window already gone before discovery gets the same brief wait as one that closes.
        if not pages and not await self._adopt_new_window(cdp, pages):
            return REASON_CANCELLED if self._cancel.is_set() else REASON_WINDOW_CLOSED
        if is_done():
            return None
        # No time limit while the window has a page: the user may take long over a sign-in, and
        # can Cancel from the tab. Only a window whose last page closed is waited on briefly.
        while True:
            event = await self._next_event(cdp, None)
            if self._cancel.is_set():
                return REASON_CANCELLED
            if event is _TIMED_OUT:
                continue
            if event is None:
                return REASON_CHROME_EXITED
            self._apply_event(pages, event)
            if not pages and not await self._adopt_new_window(cdp, pages):
                return REASON_CANCELLED if self._cancel.is_set() else REASON_WINDOW_CLOSED
            # After adoption too: the adopted page may already be the done page.
            if is_done():
                return None

    async def _adopt_new_window(
        self, cdp: CdpConnection, pages: dict[str, tuple[str, str]]
    ) -> bool:
        """After the last tab closed, wait for a new profile's window; True if one opened."""
        deadline = self._clock() + self._last_tab_grace_s
        while not pages and (remaining := deadline - self._clock()) > 0:
            event = await self._next_event(cdp, remaining)
            if event is None or self._cancel.is_set():
                return False
            if event is not _TIMED_OUT:
                self._apply_event(pages, event)
        if pages:
            return True
        # Fresh from Chrome, in case an event was missed.
        for info in (await cdp.command("Target.getTargets")).get("targetInfos", []):
            _record_page(pages, info)
        return bool(pages)

    @staticmethod
    def _apply_event(pages: dict[str, tuple[str, str]], event: Mapping[str, Any]) -> bool:
        """Update *pages* from one DevTools event; True when a page opened, moved or closed."""
        method = event.get("method")
        params = event.get("params") or {}
        if method in {"Target.targetCreated", "Target.targetInfoChanged"}:
            info = params.get("targetInfo") or {}
            before = pages.get(str(info.get("targetId", "")))
            return _record_page(pages, info) and (before is None or before[0] != info.get("url"))
        if method == "Target.targetDestroyed":
            # Workers and frames come and go too; only a tracked page closing counts.
            return pages.pop(str(params.get("targetId", "")), None) is not None
        return False

    async def _next_event(self, cdp: CdpConnection, timeout: float | None) -> Any:
        """The next DevTools event, None when the connection closed, or _TIMED_OUT."""
        get = asyncio.ensure_future(cdp.events.get())
        cancelled = asyncio.ensure_future(self._cancel.wait())
        try:
            await asyncio.wait(
                {get, cancelled}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            cancelled.cancel()
            if not get.done():
                get.cancel()
        if get.done() and not get.cancelled():
            return get.result()
        return _TIMED_OUT

    async def _stop_setup_chrome(
        self, process: asyncio.subprocess.Process, cdp: CdpConnection
    ) -> None:
        """Close the setup window so Chrome writes Local State, then make sure it's gone."""
        if process.returncode is None:
            with contextlib.suppress(Exception):
                await cdp.notify("Browser.close")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=_CLOSE_GRACE_S)
        await cdp.close()
        if process.returncode is None:
            with contextlib.suppress(psutil.Error):
                await asyncio.to_thread(terminate_process_tree, psutil.Process(process.pid))
        with contextlib.suppress(ProcessLookupError):
            await process.wait()

    async def _session_pages(self, state: ChromeBrowserState) -> dict[str, list[str]] | None:
        """Each session's open pages, to reopen after setup; None if Chrome can't say."""
        if not state.tabs:
            return {}
        infos: list[Mapping[str, Any]] | None = None
        for attempt in range(_TAB_READ_ATTEMPTS):
            if attempt:
                await asyncio.sleep(_TAB_READ_RETRY_S)
            try:
                async with self._browser() as cdp:
                    infos = (await cdp.command("Target.getTargets")).get("targetInfos", [])
                break
            except Exception:  # noqa: BLE001 - retried, then setup doesn't start
                _logger.info("Could not read the Chrome browser's tabs before setup")
        if infos is None:
            return None
        urls = {str(info.get("targetId")): str(info.get("url", "")) for info in infos}
        return {
            session_id: [
                urls[tab] for tab in tabs if urls.get(tab, "").startswith(_REOPENABLE_SCHEMES)
            ]
            for session_id, tabs in state.tabs.items()
        }

    async def _reopen(
        self, pages: Mapping[str, list[str]], runners_before: Mapping[str, str]
    ) -> None:
        """Open each session's saved pages, close Chrome's startup tab, and record them.

        A startup tab left open would be the first unowned tab a session claims,
        and that session would land on it instead of its own page.

        :param runners_before: ``session_runners`` before setup. A session that has
            since lost its runner record ended during setup, so its pages stay closed.
        """
        if not any(pages.values()):
            return

        def ended(state: ChromeBrowserState, session_id: str) -> bool:
            return session_id in runners_before and session_id not in state.session_runners

        opened: dict[str, list[str]] = {}
        try:
            async with self._browser() as cdp:
                infos = (await cdp.command("Target.getTargets")).get("targetInfos", [])
                state = await asyncio.to_thread(read_state, self._chrome.state_file)
                startup = [
                    str(info["targetId"])
                    for info in infos
                    if _is_page(info) and state.tab_owner(str(info["targetId"])) is None
                ]
                for session_id, urls in pages.items():
                    if ended(state, session_id):
                        continue
                    for url in urls:
                        # Its own window: Chrome paints only the front tab of a
                        # window, so tabs sharing one would freeze each other's view.
                        created = await cdp.command(
                            "Target.createTarget", {"url": url, "newWindow": True}
                        )
                        opened.setdefault(session_id, []).append(str(created["targetId"]))
                if opened:
                    for target_id in startup:
                        await cdp.command("Target.closeTarget", {"targetId": target_id})
        except Exception:  # noqa: BLE001 - sessions get a fresh tab on next attach
            _logger.warning("Could not reopen every session's Chrome browser tabs after setup")

        def record(state: ChromeBrowserState) -> None:
            # Reopened pages first: they are what the session had open.
            for session_id, target_ids in opened.items():
                if ended(state, session_id):
                    # Ended while its pages reopened: queue them with the other
                    # closing tabs, which the next runner stop closes.
                    state.closing_tabs.extend(target_ids)
                    continue
                kept = [tab for tab in state.tabs.get(session_id, []) if tab not in target_ids]
                state.tabs[session_id] = [*target_ids, *kept]

        await asyncio.to_thread(update_state, self._chrome.state_file, record)

    @contextlib.asynccontextmanager
    async def _browser(self) -> AsyncIterator[CdpConnection]:
        cdp = await connect_cdp(await resolve_browser_websocket_url(self._chrome.cdp_url))
        try:
            yield cdp
        finally:
            await cdp.close()

    async def _wait_for_relaunch(self) -> bool:
        """Wait for the host to have headless Chrome running again."""
        deadline = self._clock() + self._relaunch_timeout_s
        while (
            self._clock() < deadline
            and not self._stopping
            and self._chrome.mode is not ChromeBrowserMode.STOPPED
        ):
            if self._chrome.pid is not None:
                return True
            await asyncio.sleep(0.1)
        if not self._stopping and self._chrome.mode is not ChromeBrowserMode.STOPPED:
            _logger.warning(
                "Chrome browser did not restart within %.0fs", self._relaunch_timeout_s
            )
        return False

    async def _record_profile(self, profile_directory: str) -> None:
        """Record the profile the next launch opens, without counting the setup as done."""

        def change(state: ChromeBrowserState) -> None:
            state.profile_directory = profile_directory

        await asyncio.to_thread(update_state, self._chrome.state_file, change)

    async def _record_completed(self, profile_directory: str | None) -> None:
        def change(state: ChromeBrowserState) -> None:
            state.profile_directory = profile_directory
            state.setup_completed_at = _now_iso()

        await asyncio.to_thread(update_state, self._chrome.state_file, change)

    async def _write_setup(self, setup: ChromeBrowserSetup) -> None:
        await asyncio.to_thread(
            update_state, self._chrome.state_file, lambda state: setattr(state, "setup", setup)
        )

    async def _finish(self, setup_id: str, session_id: str, reason: str | None) -> None:
        outcome = SetupOutcome(setup_id, success=reason is None, reason=reason)
        if reason is None or reason == REASON_CANCELLED:
            setup = ChromeBrowserSetup(state=SETUP_IDLE)
        else:
            setup = ChromeBrowserSetup(
                state=SETUP_FAILED, started_by_session=session_id, message=outcome.message
            )
        with contextlib.suppress(Exception):
            await self._write_setup(setup)
        _logger.info(
            "Chrome browser setup %s %s",
            setup_id,
            "finished" if outcome.success else f"ended: {reason}",
        )
        if self._on_completed is not None:
            try:
                await self._on_completed(outcome)
            except Exception:  # noqa: BLE001 - the state file still has the outcome
                _logger.warning("Could not report Chrome browser setup %s", setup_id)

    def _wipe_profile(self) -> None:
        wipe_profile(self._chrome.profile_dir, self._chrome.state_file)


_TIMED_OUT: Final[object] = object()
