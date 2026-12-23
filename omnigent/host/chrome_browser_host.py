"""A Chrome the host launches and owns for the Chrome browser tab.

Opt in with ``host.chrome_browser: host`` in ``config.yaml``, the Settings switch
that saves it, or ``omnigent host --chrome-browser``. The host then runs one headless Chrome
with its own profile under ``<data_dir>/chrome-browser/profile``, on a
loopback port chosen once and kept in ``state.json``, so the address runners
are given stays valid across every restart. Each session works in its own
tabs (see :mod:`omnigent.runner.chrome_browser`).

:class:`ChromeBrowserHost` is the only code that starts or stops that Chrome.
In ``running`` mode it restarts Chrome with back-off when it exits; profile
setup calls :meth:`ChromeBrowserHost.hold_for_setup` to stop it and take the
profile, and :meth:`ChromeBrowserHost.release_from_setup` to hand it back.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import os
import shutil
import socket
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import httpx
import psutil
import yaml
from filelock import FileLock, Timeout
from pydantic import ValidationError

from omnigent.runner.chrome_browser import (
    CHROME_BROWSER_CDP_URL_ENV,
    CHROME_BROWSER_LOOPBACK_HELD_ENV,
    LOOPBACK_GRANT,
    LOOPBACK_RENEW_S,
    MAX_DEVICE_SCALE_FACTOR,
    CdpCommandError,
    CdpConnection,
    configured_cdp_url,
    connect_cdp,
    resolve_browser_websocket_url,
)
from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup
from omnigent.runner.chrome_browser_state import (
    CHROME_BROWSER_STATE_FILE_ENV,
    ChromeBrowserState,
    chrome_browser_dir,
    read_state,
    state_file_path,
    update_state,
)

_logger = logging.getLogger(__name__)

# Value of the ``host.chrome_browser`` setting that turns host-owned Chrome on.
CHROME_BROWSER_SETTING_HOST: Final[str] = "host"
# The host's own profile setup setting, under ``host:`` in config.yaml, edited from Settings.
CHROME_BROWSER_PROFILE_SETUP_KEY: Final[str] = "chrome_browser_profile_setup"
CHROME_BROWSER_BINARY_ENV: Final[str] = "OMNIGENT_CHROME_BROWSER_BINARY"
CHROME_NOT_INSTALLED: Final[str] = (
    "Google Chrome is not installed on this host. Install it, or set "
    f"{CHROME_BROWSER_BINARY_ENV} to a Chrome or Chromium binary."
)

_LOOPBACK: Final[str] = "127.0.0.1"
_STARTUP_TIMEOUT_S: Final[float] = 45.0
_STARTUP_POLL_S: Final[float] = 0.15
_STOP_GRACE_S: Final[float] = 3.0
# Shorter on a stop signal, whose exit watchdog allows a few seconds in all.
_SIGNAL_STOP_GRACE_S: Final[float] = 0.5
_PROBE_TIMEOUT_S: Final[float] = 2.0
_RESTART_BACKOFF_S: Final[tuple[float, ...]] = (1.0, 2.0, 5.0, 15.0, 30.0, 60.0)
# A Chrome that ran this long before exiting restarts from the shortest delay.
_STABLE_RUN_S: Final[float] = 60.0
_LOG_TAIL_CHARS: Final[int] = 600
_WINDOW_SIZE: Final[str] = "1280,800"
# Encrypt the profile with Chrome's fixed fallback key, not one in the macOS Keychain or a Linux
# keyring, which ask for the user's password. Every Chrome on the profile must use the same store.
PROFILE_KEY_STORE_SWITCHES: Final[tuple[str, ...]] = (
    "--use-mock-keychain",
    "--password-store=basic",
)
# Files Chrome keeps in the user-data folder while a process holds the profile.
_SINGLETON_FILES: Final[tuple[str, ...]] = ("SingletonLock", "SingletonSocket", "SingletonCookie")

_MAC_CHROME_PATHS: Final[tuple[str, ...]] = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)
_CHROME_COMMANDS: Final[tuple[str, ...]] = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
)


class ChromeBrowserMode(enum.Enum):
    """Who may run the host's Chrome right now."""

    # The host keeps headless Chrome running and restarts it when it exits.
    RUNNING = "running"
    # Profile setup has the profile; the host leaves Chrome stopped.
    HELD_FOR_SETUP = "held_for_setup"
    STOPPED = "stopped"


class ChromeLaunchError(Exception):
    """Chrome could not be started; the message is shown in the tab."""


class ChromeProfileInUseError(Exception):
    """Another host on this machine owns the Chrome browser profile."""


class _LaunchAbandoned(Exception):
    """The mode left ``running`` while Chrome was starting."""


def chrome_browser_enabled(config_path: Path) -> bool:
    """Whether ``host.chrome_browser`` in *config_path* is ``host``."""
    try:
        with open(config_path, encoding="utf-8") as handle:
            config = yaml.safe_load(handle) or {}
    except (OSError, yaml.YAMLError):
        return False
    host_section = config.get("host") if isinstance(config, dict) else None
    if not isinstance(host_section, dict):
        return False
    return host_section.get("chrome_browser") == CHROME_BROWSER_SETTING_HOST


def saved_profile_setup(config_path: Path) -> ChromeBrowserProfileSetup | None:
    """The profile setup setting saved under ``host:`` in *config_path*, or ``None``.

    An unreadable file or an invalid value reads as none, with one warning.
    """
    try:
        with open(config_path, encoding="utf-8") as handle:
            config = yaml.safe_load(handle) or {}
    except FileNotFoundError:
        return None
    except (OSError, yaml.YAMLError):
        _logger.warning("Could not read the host's Chrome browser profile setup setting")
        return None
    host_section = config.get("host") if isinstance(config, dict) else None
    value = (
        host_section.get(CHROME_BROWSER_PROFILE_SETUP_KEY)
        if isinstance(host_section, dict)
        else None
    )
    if value is None:
        return None
    try:
        return ChromeBrowserProfileSetup.model_validate(value)
    except ValidationError:
        _logger.warning(
            "Ignoring the host's saved Chrome browser profile setup setting: it's invalid"
        )
        return None


def _save_host_setting(config_path: Path, key: str, value: object | None) -> None:
    """Set *key* under ``host:`` in *config_path*, or remove it when *value* is ``None``.

    :raises yaml.YAMLError: The file isn't valid YAML.
    :raises ValueError: The file isn't a mapping.
    """
    from omnigent.config import load_global_config, save_global_config

    config = load_global_config(config_path)
    if not isinstance(config, Mapping):
        raise ValueError("config.yaml isn't a mapping")
    host_section = config.get("host")
    updated = dict(host_section) if isinstance(host_section, Mapping) else {}
    if value is None:
        updated.pop(key, None)
    else:
        updated[key] = value
    save_global_config({"host": updated}, path=config_path)


def save_profile_setup(config_path: Path, setting: ChromeBrowserProfileSetup | None) -> None:
    """Save *setting* under ``host:`` in *config_path*, or remove it when ``None``.

    :raises yaml.YAMLError: The file isn't valid YAML.
    :raises ValueError: The file isn't a mapping.
    """
    _save_host_setting(
        config_path,
        CHROME_BROWSER_PROFILE_SETUP_KEY,
        setting.to_json_object() if setting is not None else None,
    )


def save_chrome_browser_enabled(config_path: Path, enabled: bool) -> None:
    """Set ``host.chrome_browser: host`` in *config_path*, or remove it when not *enabled*.

    :raises yaml.YAMLError: The file isn't valid YAML.
    :raises ValueError: The file isn't a mapping.
    """
    _save_host_setting(
        config_path, "chrome_browser", CHROME_BROWSER_SETTING_HOST if enabled else None
    )


def find_chrome_binary(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the Chrome to launch: the configured binary, else an installed one."""
    env = os.environ if environ is None else environ
    override = env.get(CHROME_BROWSER_BINARY_ENV, "").strip()
    if override:
        return override if Path(override).is_file() else shutil.which(override)
    for command in _CHROME_COMMANDS:
        found = shutil.which(command)
        if found:
            return found
    return next((path for path in _MAC_CHROME_PATHS if Path(path).is_file()), None)


def chrome_command(
    binary: str,
    *,
    port: int,
    profile_dir: Path,
    profile_directory: str | None,
) -> list[str]:
    """Return the command line for the host's headless Chrome."""
    command = [
        binary,
        "--headless=new",
        f"--remote-debugging-port={port}",
        f"--remote-debugging-address={_LOOPBACK}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        *PROFILE_KEY_STORE_SWITCHES,
        "--mute-audio",
        # Each session streams its own window; headless Chrome stops painting covered ones.
        "--disable-backgrounding-occluded-windows",
        f"--window-size={_WINDOW_SIZE}",
        # A screencast never has more pixels than the window; each viewer scales it down.
        f"--force-device-scale-factor={MAX_DEVICE_SCALE_FACTOR:g}",
    ]
    if profile_directory:
        command.append(f"--profile-directory={profile_directory}")
    # about:blank, not the New Tab page, which a managed extension may own.
    command.append("about:blank")
    return command


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((_LOOPBACK, 0))
        return int(probe.getsockname()[1])


def _port_is_free(port: int) -> bool:
    """Whether Chrome could listen on *port*, which nothing else listens on."""
    # On macOS a loopback bind can succeed beside a wildcard listener; a connect can't.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
        client.settimeout(_PROBE_TIMEOUT_S)
        if client.connect_ex((_LOOPBACK, port)) == 0:
            return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        # As Chrome does, so connections a crashed Chrome left closing don't count.
        if sys.platform != "win32":
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((_LOOPBACK, port))
            probe.listen()
        except OSError:
            return False
    return True


def _owns_profile(process: psutil.Process, profile_dir: Path) -> bool:
    """Whether *process* is a Chrome started on exactly *profile_dir*."""
    try:
        return f"--user-data-dir={profile_dir}" in process.cmdline()
    except (psutil.Error, OSError):
        return False


def terminate_process_tree(process: psutil.Process, grace_s: float = _STOP_GRACE_S) -> None:
    """Stop *process* and its children, waiting up to *grace_s* before killing them."""
    try:
        processes = [process, *process.children(recursive=True)]
    except psutil.Error:
        processes = [process]
    for each in processes:
        with contextlib.suppress(psutil.Error):
            each.terminate()
    _gone, alive = psutil.wait_procs(processes, timeout=grace_s)
    for each in alive:
        with contextlib.suppress(psutil.Error):
            each.kill()
    psutil.wait_procs(alive, timeout=grace_s)


def _lock_pid(profile_dir: Path) -> int | None:
    """Return the pid in Chrome's ``SingletonLock`` link (``<host>-<pid>``)."""
    try:
        target = os.readlink(profile_dir / "SingletonLock")
    except OSError:
        return None
    _, _, pid = target.rpartition("-")
    return int(pid) if pid.isdigit() else None


def _read_pid(pid_file: Path) -> int | None:
    try:
        text = pid_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _log_tail(log_file: Path) -> str:
    try:
        tail = log_file.read_text(encoding="utf-8", errors="replace").strip()[-_LOG_TAIL_CHARS:]
    except OSError:
        return ""
    return f"\n{tail}" if tail else ""


def wipe_profile(profile_dir: Path, state_file: Path) -> None:
    """Delete the profile and every recorded state except the port.

    Call only while no Chrome runs on *profile_dir*.
    """
    if profile_dir.exists():
        shutil.rmtree(profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(profile_dir, 0o700)

    def keep_port(state: ChromeBrowserState) -> None:
        port = state.port
        for field_name, value in ChromeBrowserState(port=port):
            setattr(state, field_name, value)

    update_state(state_file, keep_port)


class ChromeBrowserInUseError(RuntimeError):
    """A host or its Chrome is running on this data folder, so it can't be reset offline."""


def _live_host_pid(data_dir: Path) -> int | None:
    """The pid of a live host using *data_dir*, from its daemon records."""
    from omnigent.host.daemon_lifecycle import read_daemon_records, record_owner_is_live

    for record in read_daemon_records(data_dir):
        if record_owner_is_live(record, base_dir=data_dir):
            return record.pid
    return None


def reset_chrome_browser_profile(data_dir: Path) -> bool:
    """
    Sign host-owned Chrome out by deleting its profile, while the host is stopped.

    A running host resets from the Chrome browser tab instead, because it must
    stop and relaunch its Chrome around the reset.

    :param data_dir: The host's data folder, e.g. ``~/.omnigent``.
    :returns: ``False`` when there is no profile or state to reset.
    :raises ChromeBrowserInUseError: A host, or a Chrome on the profile, is running.
    """
    # Resolved like the host's, so a leftover Chrome's --user-data-dir matches.
    data_dir = data_dir.expanduser().resolve()
    root = chrome_browser_dir(data_dir)
    profile_dir = root / "profile"
    state_file = state_file_path(data_dir)
    if not profile_dir.exists() and not state_file.exists():
        return False
    host_pid = _live_host_pid(data_dir)
    if host_pid is not None:
        raise ChromeBrowserInUseError(
            f"A host is running (pid {host_pid}). Stop it first, or use Reset browser in "
            "the Chrome browser tab."
        )
    for pid in {_read_pid(root / "chrome.pid"), _lock_pid(profile_dir)}:
        if pid is None:
            continue
        try:
            running = _owns_profile(psutil.Process(pid), profile_dir)
        except psutil.Error:
            running = False
        if running:
            raise ChromeBrowserInUseError(
                f"The host's Chrome is running (pid {pid}). Stop the host first, or use "
                "Reset browser in the Chrome browser tab."
            )
    # Hold the host's profile claim, so a host can't start on the profile mid-reset.
    claim = FileLock(str(root / "host.lock"), timeout=0, thread_local=False)
    try:
        claim.acquire()
    except Timeout:
        raise ChromeBrowserInUseError(
            "A host on this machine owns the Chrome browser profile. Stop it first, or use "
            "Reset browser in the Chrome browser tab."
        ) from None
    try:
        wipe_profile(profile_dir, state_file)
        (root / "chrome.pid").unlink(missing_ok=True)
    finally:
        claim.release(force=True)
    return True


def uses_own_chrome(environ: Mapping[str, str] | None = None) -> bool:
    """Whether ``OMNIGENT_CHROME_BROWSER_CDP_URL`` names the user's own Chrome, which turns
    host-owned Chrome off."""
    return configured_cdp_url(environ) is not None


def configure_chrome_browser_host(
    data_dir: Path,
    *,
    config_path: Path,
    requested: bool,
    environ: Mapping[str, str] | None = None,
) -> ChromeBrowserHost | None:
    """
    Return the host's Chrome, prepared, when host-owned Chrome is turned on at start.

    It is on when *requested* (``--chrome-browser``) or the host setting says so,
    unless :func:`uses_own_chrome`. The host gives runners its address at launch.

    :param data_dir: The host's data folder, e.g. ``~/.omnigent``.
    :param config_path: The host's ``config.yaml``.
    :param requested: Whether ``--chrome-browser`` was passed.
    :param environ: The host's environment; ``os.environ`` by default.
    :raises ChromeProfileInUseError: If another host on this machine owns the profile.
    """
    if not (requested or chrome_browser_enabled(config_path)):
        return None
    if uses_own_chrome(environ):
        _logger.info(
            "%s is set, so the host uses that Chrome instead of starting its own",
            CHROME_BROWSER_CDP_URL_ENV,
        )
        return None
    host = ChromeBrowserHost(data_dir)
    host.prepare()
    return host


class ChromeBrowserHost:
    """Owns the host's Chrome: launch, supervise, hold for setup, stop."""

    def __init__(
        self,
        data_dir: Path,
        *,
        binary: str | None = None,
        command_builder: Callable[..., Sequence[str]] = chrome_command,
        backoff_s: Sequence[float] = _RESTART_BACKOFF_S,
        startup_timeout_s: float = _STARTUP_TIMEOUT_S,
    ) -> None:
        """
        :param data_dir: The host's data folder, e.g. ``~/.omnigent``.
        :param binary: Chrome to run; found with :func:`find_chrome_binary` when None.
        :param command_builder: Builds the command line; tests swap in a fake Chrome.
        :param backoff_s: Delays between restarts after Chrome exits.
        :param startup_timeout_s: How long Chrome may take to open its port.
        """
        # Resolved, so a leftover Chrome's --user-data-dir matches however the path is spelled.
        self._root = chrome_browser_dir(data_dir.expanduser().resolve())
        self._profile_dir = self._root / "profile"
        self._pid_file = self._root / "chrome.pid"
        self._log_file = self._root / "chrome.log"
        self._state_file = state_file_path(data_dir.expanduser().resolve())
        # Held while this host owns the profile, so a second host on the machine can't.
        self._profile_lock = FileLock(str(self._root / "host.lock"), timeout=0, thread_local=False)
        self._binary = binary
        self._command_builder = command_builder
        self._backoff_s = tuple(backoff_s) or _RESTART_BACKOFF_S
        self._startup_timeout_s = startup_timeout_s
        self._port: int | None = None
        self._mode = ChromeBrowserMode.STOPPED
        self._mode_changed = asyncio.Event()
        self._process: asyncio.subprocess.Process | None = None
        self._supervisor: asyncio.Task[None] | None = None
        # Serializes launching and stopping the process.
        self._process_lock = asyncio.Lock()
        self._launched = asyncio.Event()
        # Set once the first launch has started Chrome or failed, with its error if it failed.
        self._first_launch_done = asyncio.Event()
        self._first_launch_error: str | None = None
        # The supervisor's loop, so a stop signal's thread can wake it.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready_pid: int | None = None
        # Holds Chrome's loopback grant: Chrome drops a DevTools client's grants when it leaves.
        self._loopback_holder: asyncio.Task[None] | None = None

    @property
    def mode(self) -> ChromeBrowserMode:
        return self._mode

    @property
    def state_file(self) -> Path:
        return self._state_file

    @property
    def profile_dir(self) -> Path:
        return self._profile_dir

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("ChromeBrowserHost.start() has not run")
        return self._port

    @property
    def cdp_url(self) -> str:
        """The DevTools address runners attach to; the same for every launch."""
        return f"http://{_LOOPBACK}:{self.port}"

    @property
    def pid(self) -> int | None:
        """The pid of a Chrome that has started and is still running."""
        process = self._process
        if process is None or process.returncode is not None or process.pid != self._ready_pid:
            return None
        return process.pid

    @property
    def child_pid(self) -> int | None:
        """The pid of our Chrome child until asyncio has collected its exit status."""
        process = self._process
        return process.pid if process is not None and process.returncode is None else None

    def runner_env(self) -> dict[str, str]:
        """Variables that point a runner at this Chrome and its state file."""
        return {
            CHROME_BROWSER_CDP_URL_ENV: self.cdp_url,
            CHROME_BROWSER_STATE_FILE_ENV: str(self._state_file),
            CHROME_BROWSER_LOOPBACK_HELD_ENV: "1",
        }

    def prepare(self) -> None:
        """Claim the ``0700`` profile folder and choose the port, once per host.

        :raises ChromeProfileInUseError: If another host holds the profile.
        """
        self._profile_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self._root, 0o700)
        os.chmod(self._profile_dir, 0o700)
        if not self._profile_lock.is_locked:
            try:
                self._profile_lock.acquire()
            except Timeout:
                raise ChromeProfileInUseError(
                    f"Another Omnigent host on this machine owns the Chrome browser profile "
                    f"in {self._root}, so this host runs without its own Chrome. Stop that "
                    "host to give this one the Chrome browser tab."
                ) from None
        if self._port is not None:
            return
        chosen: list[int] = []

        def ensure_port(state: ChromeBrowserState) -> None:
            if state.port is None:
                state.port = _free_loopback_port()
            chosen.append(state.port)

        update_state(self._state_file, ensure_port)
        self._port = chosen[0]

    async def start(self) -> None:
        """Keep Chrome running in the background, preparing first if needed."""
        if self._supervisor is not None:
            return
        await asyncio.to_thread(self.prepare)
        self._loop = asyncio.get_running_loop()
        self._set_mode(ChromeBrowserMode.RUNNING)
        self._supervisor = asyncio.create_task(self._supervise(), name="chrome-browser-host")

    async def wait_until_launched(self, timeout: float) -> bool:
        """Wait for the first successful launch; for callers that need Chrome up."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._launched.wait(), timeout=timeout)
        return self._launched.is_set()

    async def first_launch_error(self, timeout: float) -> str | None:
        """Why the first launch failed, waiting up to *timeout* for it to finish.

        ``None`` once Chrome has started, or when it is still starting at *timeout*.
        A supervisor that stopped before either counts as a failure.
        """
        done = asyncio.ensure_future(self._first_launch_done.wait())
        waits: set[asyncio.Future[Any]] = {done}
        if self._supervisor is not None:
            waits.add(self._supervisor)
        try:
            await asyncio.wait(waits, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            done.cancel()
        supervisor = self._supervisor
        if not self._first_launch_done.is_set() and supervisor is not None and supervisor.done():
            failure = None if supervisor.cancelled() else supervisor.exception()
            return f"Chrome's supervisor stopped before Chrome started: {failure or 'cancelled'}"
        return self._first_launch_error

    async def stop(self) -> None:
        """Stop Chrome and its supervisor; used when the host stops."""
        self._set_mode(ChromeBrowserMode.STOPPED)
        supervisor, self._supervisor = self._supervisor, None
        if supervisor is not None:
            supervisor.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await supervisor
        await self._stop_process()
        self._profile_lock.release(force=True)

    def stop_for_signal_exit(self) -> None:
        """Kill our Chrome now, from the thread that ends the host on a stop signal.

        The event loop is not running teardown then, so this neither awaits nor
        takes the process lock; it stops whichever Chrome on our profile is recorded.
        """
        # Stopped first, so the supervisor neither restarts Chrome nor keeps a launch.
        self._mode = ChromeBrowserMode.STOPPED
        loop = self._loop
        if loop is not None:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(self._mode_changed.set)
        process = self._process
        # The profile lock's holder is the visible setup Chrome while setup holds the profile.
        candidates = (
            process.pid if process is not None else None,
            _read_pid(self._pid_file),
            _lock_pid(self._profile_dir),
        )
        for pid in candidates:
            if pid is None:
                continue
            with contextlib.suppress(psutil.Error):
                chrome = psutil.Process(pid)
                if _owns_profile(chrome, self._profile_dir):
                    # One Chrome at most, so the stop stays within about a second.
                    terminate_process_tree(chrome, grace_s=_SIGNAL_STOP_GRACE_S)
                    return

    async def hold_for_setup(self) -> None:
        """Stop Chrome and keep it stopped, so setup can use the profile.

        Returns once Chrome has exited and released its profile lock.

        :raises RuntimeError: If Chrome is already held or the host is stopping.
        """
        if self._mode is not ChromeBrowserMode.RUNNING:
            raise RuntimeError(f"Chrome browser is {self._mode.value}, not running")
        self._set_mode(ChromeBrowserMode.HELD_FOR_SETUP)
        await self._stop_process()

    async def release_from_setup(self) -> None:
        """Hand the profile back; the host relaunches headless Chrome on the same port."""
        if self._mode is ChromeBrowserMode.HELD_FOR_SETUP:
            self._set_mode(ChromeBrowserMode.RUNNING)

    async def close_runner_tabs(self, runner_id: str, launches: Mapping[str, str]) -> None:
        """Close the tabs of the sessions a stopped runner was the current runner for.

        A session's current runner is the runner launched for it last, else the
        runner that last showed its tabs, such as one ``/clear`` continued it on.
        Pop-ups an ended session's tabs opened while nobody watched close too.
        Each tab stays unclaimable until Chrome confirms its close; one that
        fails stays queued and is retried on the next stop. The tabs close even
        when the state file can't be written: nothing would close them later.

        :param runner_id: The stopped runner.
        :param launches: Session id -> the runner launched for it last, among the
            live runners and the stopped one.
        """
        pages = await self._list_pages()
        closing: list[str] = []

        def mark(state: ChromeBrowserState) -> None:
            current = {**state.session_runners, **launches}
            for session in [s for s, runner in current.items() if runner == runner_id]:
                state.session_runners.pop(session, None)
                for target_id in state.tabs.pop(session, []):
                    if target_id not in state.closing_tabs:
                        state.closing_tabs.append(target_id)
            # Unrecorded pop-ups, however deep, follow their closing opener.
            progressed = True
            while progressed:
                progressed = False
                for page in pages:
                    target_id = str(page.get("targetId", ""))
                    if (
                        target_id
                        and state.tab_owner(target_id) is None
                        and str(page.get("openerId") or "") in state.closing_tabs
                    ):
                        state.closing_tabs.append(target_id)
                        progressed = True
            closing.extend(state.closing_tabs)

        try:
            await asyncio.to_thread(update_state, self._state_file, mark)
        except Exception:  # The tabs still close, from the file as it reads now.
            _logger.warning(
                "Could not record the stopped session's Chrome tabs; closing them anyway",
                exc_info=True,
            )
            closing.clear()
            mark(await asyncio.to_thread(read_state, self._state_file))
        if not closing or self._port is None:
            return
        closed = await self._close_targets(closing)

        def forget(state: ChromeBrowserState) -> None:
            state.closing_tabs = [tab for tab in state.closing_tabs if tab not in closed]

        try:
            await asyncio.to_thread(update_state, self._state_file, forget)
        except Exception:  # A session's next claim drops tabs Chrome no longer has.
            _logger.warning("Could not record the closed Chrome tabs", exc_info=True)

    async def _list_pages(self) -> list[Mapping[str, object]]:
        """Chrome's pages with their openers; empty when Chrome doesn't answer."""
        if self._port is None:
            return []
        try:
            cdp = await connect_cdp(await resolve_browser_websocket_url(self.cdp_url))
        except Exception:  # noqa: BLE001 - without Chrome there are no pop-ups to find
            return []
        try:
            targets = (await cdp.command("Target.getTargets")).get("targetInfos", [])
        except Exception:  # noqa: BLE001
            return []
        finally:
            await cdp.close()
        return [target for target in targets if target.get("type") == "page"]

    async def _close_targets(self, target_ids: Sequence[str]) -> set[str]:
        """Ask Chrome to close each tab; return those it closed or no longer has."""
        closed: set[str] = set()
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT_S, trust_env=False) as client:
            for target_id in target_ids:
                with contextlib.suppress(httpx.HTTPError):
                    response = await client.get(f"{self.cdp_url}/json/close/{target_id}")
                    if response.is_success or response.status_code == httpx.codes.NOT_FOUND:
                        closed.add(target_id)
        return closed

    def _note_first_launch(self, error: str | None) -> None:
        if not self._first_launch_done.is_set():
            self._first_launch_error = error
            self._first_launch_done.set()

    def _set_mode(self, mode: ChromeBrowserMode) -> None:
        self._mode = mode
        self._mode_changed.set()

    async def _supervise(self) -> None:
        failures = 0
        while self._mode is not ChromeBrowserMode.STOPPED:
            if self._mode is not ChromeBrowserMode.RUNNING:
                await self._wait_for_mode_change()
                # A release starts from the shortest delay, whatever failed before the hold.
                failures = 0
                continue
            started = time.monotonic()
            try:
                process = await self._launch()
            except _LaunchAbandoned:
                continue
            except ChromeLaunchError as exc:
                # The first line only: Chrome's log tail may name pages.
                _logger.error("Chrome browser could not start: %s", str(exc).partition("\n")[0])
                _logger.debug("Chrome browser launch failure: %s", exc)
                self._note_first_launch(str(exc))
                await asyncio.to_thread(self._record_launch_error, str(exc))
                process = None
            except Exception as exc:
                _logger.exception("Chrome browser could not start")
                self._note_first_launch(f"Chrome could not start: {exc}")
                await asyncio.to_thread(
                    self._record_launch_error, f"Chrome could not start: {exc}"
                )
                process = None
            if process is not None:
                self._launched.set()
                self._note_first_launch(None)
                returncode = await self._wait_for_exit_or_mode_change(process)
                if returncode is None or self._mode is not ChromeBrowserMode.RUNNING:
                    continue
                _logger.warning("Chrome browser exited with code %s", returncode)
                if time.monotonic() - started >= _STABLE_RUN_S:
                    failures = 0
            delay = self._backoff_s[min(failures, len(self._backoff_s) - 1)]
            failures += 1
            _logger.info("Restarting Chrome browser in %.0fs", delay)
            await self._wait_for_mode_change(timeout=delay)
        # Stopped, e.g. by a stop signal: a Chrome launched meanwhile goes too.
        await self._stop_process()

    async def _wait_for_mode_change(self, timeout: float | None = None) -> None:
        self._mode_changed.clear()
        # A stop signal's thread may have set the mode just before the clear.
        if self._mode is ChromeBrowserMode.STOPPED:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._mode_changed.wait(), timeout=timeout)

    async def _wait_for_exit_or_mode_change(
        self, process: asyncio.subprocess.Process
    ) -> int | None:
        """Return Chrome's exit code, or None when the mode changed first."""
        while True:
            self._mode_changed.clear()
            if self._mode is not ChromeBrowserMode.RUNNING:
                return None
            exited = asyncio.ensure_future(process.wait())
            mode_changed = asyncio.ensure_future(self._mode_changed.wait())
            try:
                await asyncio.wait({exited, mode_changed}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                mode_changed.cancel()
                if not exited.done():
                    exited.cancel()
            if exited.done():
                return exited.result()
            if self._mode is not ChromeBrowserMode.RUNNING:
                return None

    async def _launch(self) -> asyncio.subprocess.Process:
        async with self._process_lock:
            # A hold or stop that came while this waited for the lock wins.
            if self._mode is not ChromeBrowserMode.RUNNING:
                raise _LaunchAbandoned
            await asyncio.to_thread(self._stop_leftover)
            port = self.port
            if not await asyncio.to_thread(_port_is_free, port):
                raise ChromeLaunchError(
                    f"Port {port} on {_LOOPBACK} is in use by another program, so the host "
                    'can\'t start its Chrome there. Stop that program, or remove "port" '
                    f"from {self._state_file} and restart the host to pick a new port."
                )
            binary = self._binary or find_chrome_binary()
            if binary is None:
                raise ChromeLaunchError(CHROME_NOT_INSTALLED)
            state = await asyncio.to_thread(self._forget_tabs)
            command = list(
                self._command_builder(
                    binary,
                    port=port,
                    profile_dir=self._profile_dir,
                    profile_directory=state.profile_directory,
                )
            )
            # A fresh log per launch: the tab shows this launch's output, and it stays small.
            with open(self._log_file, "wb") as log:
                process = await asyncio.create_subprocess_exec(
                    *command,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=log,
                    # Its own group, so a Ctrl-C to the host doesn't kill it mid-stop.
                    start_new_session=sys.platform != "win32",
                )
            self._process = process
            await asyncio.to_thread(self._pid_file.write_text, str(process.pid), "utf-8")
            try:
                await self._wait_until_answering(process, port)
            except BaseException:
                await self._terminate(process)
                raise
            await self._release_loopback()
            self._loopback_holder = asyncio.create_task(self._hold_loopback())
            await asyncio.to_thread(self._record_launched)
            self._ready_pid = process.pid
            _logger.info("Chrome browser started (pid %s) on %s", process.pid, self.cdp_url)
            return process

    async def _hold_loopback(self) -> None:
        """Grant browser-wide loopback access while Chrome runs, keeping the granting connection.

        Chrome takes the grant back when a client that gave it leaves, any other one included,
        so it's renewed; a failed connection or grant is tried again. Only Chrome refusing the
        permission stops it. Chrome runs either way.
        """
        cdp: CdpConnection | None = None
        try:
            while True:
                try:
                    if cdp is None:
                        cdp = await asyncio.wait_for(
                            connect_cdp(await resolve_browser_websocket_url(self.cdp_url)),
                            timeout=_PROBE_TIMEOUT_S,
                        )
                    await asyncio.wait_for(
                        cdp.command("Browser.setPermission", LOOPBACK_GRANT),
                        timeout=_PROBE_TIMEOUT_S,
                    )
                except CdpCommandError as exc:
                    _logger.info("Chrome browser loopback access not granted: %s", exc)
                    return
                except Exception as exc:  # noqa: BLE001 - tried again on the next round
                    _logger.debug("Chrome browser loopback grant failed: %s", exc)
                    if cdp is not None:
                        with contextlib.suppress(Exception):
                            await cdp.close()
                        cdp = None
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    # A stop's cancel that a client took in without raising it.
                    raise asyncio.CancelledError
                await asyncio.sleep(LOOPBACK_RENEW_S)
        finally:
            if cdp is not None:
                with contextlib.suppress(Exception):
                    await cdp.close()

    async def _release_loopback(self) -> None:
        holder, self._loopback_holder = self._loopback_holder, None
        if holder is not None:
            holder.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await holder

    async def _wait_until_answering(self, process: asyncio.subprocess.Process, port: int) -> None:
        deadline = time.monotonic() + self._startup_timeout_s
        async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT_S, trust_env=False) as client:
            while time.monotonic() < deadline:
                if self._mode is not ChromeBrowserMode.RUNNING:
                    raise _LaunchAbandoned
                if process.returncode is not None:
                    raise ChromeLaunchError(
                        f"Chrome exited during startup (code {process.returncode})."
                        f"{_log_tail(self._log_file)}"
                    )
                with contextlib.suppress(httpx.HTTPError):
                    response = await client.get(f"http://{_LOOPBACK}:{port}/json/version")
                    if response.is_success:
                        return
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=_STARTUP_POLL_S)
        raise ChromeLaunchError(
            f"Chrome did not open its debugging port within {self._startup_timeout_s:.0f}s."
            f"{_log_tail(self._log_file)}"
        )

    def _forget_tabs(self) -> ChromeBrowserState:
        # Tab ids belong to one Chrome process; the next one starts with none.
        def forget(state: ChromeBrowserState) -> None:
            state.tabs = {}
            state.closing_tabs = []

        return update_state(self._state_file, forget)

    def _record_launched(self) -> None:
        def launched(state: ChromeBrowserState) -> None:
            state.port = self.port
            state.launch_error = None

        # Chrome is up either way; a write that fails only leaves an older error showing.
        try:
            update_state(self._state_file, launched)
        except OSError:
            _logger.warning("Could not record that Chrome started", exc_info=True)

    def _record_launch_error(self, message: str) -> None:
        # For the tab only: a state file that can't be written mustn't stop the supervisor.
        try:
            update_state(self._state_file, lambda state: setattr(state, "launch_error", message))
        except OSError:
            _logger.warning("Could not record why Chrome didn't start", exc_info=True)

    async def _stop_process(self) -> None:
        await self._release_loopback()
        async with self._process_lock:
            process, self._process = self._process, None
            if process is not None:
                await self._terminate(process)
            await asyncio.to_thread(self._pid_file.unlink, missing_ok=True)

    async def _terminate(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with contextlib.suppress(psutil.Error):
                await asyncio.to_thread(terminate_process_tree, psutil.Process(process.pid))
        # Reap it, so the profile lock is released before anything relaunches.
        with contextlib.suppress(ProcessLookupError):
            await process.wait()

    def _stop_leftover(self) -> None:
        """Stop a Chrome a previous host left on our profile, and clear a stale lock."""
        for pid in {_read_pid(self._pid_file), _lock_pid(self._profile_dir)}:
            if pid is None or (self._process is not None and pid == self._process.pid):
                continue
            try:
                process = psutil.Process(pid)
            except psutil.Error:
                continue
            if _owns_profile(process, self._profile_dir):
                _logger.info("Stopping a leftover Chrome browser (pid %s)", pid)
                terminate_process_tree(process)
        self._pid_file.unlink(missing_ok=True)
        lock_pid = _lock_pid(self._profile_dir)
        if lock_pid is not None and not self._lock_holder_alive(lock_pid):
            for name in _SINGLETON_FILES:
                with contextlib.suppress(OSError):
                    (self._profile_dir / name).unlink()

    def _lock_holder_alive(self, pid: int) -> bool:
        try:
            return _owns_profile(psutil.Process(pid), self._profile_dir)
        except psutil.Error:
            return False
