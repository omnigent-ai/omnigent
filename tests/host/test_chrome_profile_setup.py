"""Profile setup for the host-owned Chrome, run against a fake Chrome process.

The fake's setup window (``--remote-debugging-pipe``) plays the user's part:
see ``fake_chrome.py`` for the scripts.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import socket
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Callable, Sequence
from pathlib import Path
from typing import Any

import psutil
import pytest

from omnigent.host import chrome_profile_setup
from omnigent.host.chrome_browser_host import ChromeBrowserHost, ChromeBrowserMode
from omnigent.host.chrome_profile_setup import (
    FAILURE_MESSAGES,
    INVALID_START_PAGE,
    REASON_CANCELLED,
    REASON_CHROME_EXITED,
    REASON_FAILED,
    REASON_INTERRUPTED,
    REASON_LAUNCH_FAILED,
    REASON_NOT_SIGNED_IN,
    REASON_TABS_UNREADABLE,
    REASON_WINDOW_CLOSED,
    ChromeProfileSetup,
    SetupOutcome,
    host_can_show_window,
    setup_chrome_command,
    signed_in_profile,
)
from omnigent.runner.chrome_browser import (
    WS_CLOSE_CHROME_BROWSER_SETTING_UP,
    CdpConnection,
    connect_cdp,
    resolve_browser_websocket_url,
)
from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup
from omnigent.runner.chrome_browser_state import (
    SETUP_FAILED,
    SETUP_IDLE,
    SETUP_RUNNING,
    ChromeBrowserSetup,
    read_state,
    update_state,
)
from tests._helpers.polling import poll_until_async
from tests.host.fake_chrome import RETITLED_MARKER, SWITCHED_MARKER
from tests.host.test_chrome_browser_host import _FAKE_CHROME, _bridge, _new_host
from tests.runner.test_chrome_browser import _FakeViewer

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX pipes")

_SETTING = ChromeBrowserProfileSetup(
    setup_start_url="https://sso.example.com/start",
    setup_done_pattern=r"https://done\.example\.com/.*",
)
_NO_DONE_PAGE = ChromeBrowserProfileSetup(setup_start_url="https://sso.example.com/start")
_PREFIX_DONE_PAGE = ChromeBrowserProfileSetup(
    setup_start_url="https://sso.example.com/start",
    setup_done_pattern="https://done.example.com",
    setup_done_match="prefix",
)


class _Clock:
    def __init__(self) -> None:
        self.offset = 0.0

    def __call__(self) -> float:
        return asyncio.get_running_loop().time() + self.offset


def _fake_window(script: str, *, before_launch: Callable[[Path], None] | None = None) -> Any:
    def build(_binary: str, **kwargs: Any) -> Sequence[str]:
        if before_launch is not None:
            before_launch(kwargs["profile_dir"])
        command = setup_chrome_command("chrome", **kwargs)
        return [sys.executable, str(_FAKE_CHROME), f"--fake-setup={script}", *command[1:]]

    return build


def _setup(
    host: ChromeBrowserHost,
    outcomes: list[SetupOutcome],
    script: str = "switch_profile",
    *,
    setting: ChromeBrowserProfileSetup | None = _SETTING,
    **kwargs: Any,
) -> ChromeProfileSetup:
    async def record(outcome: SetupOutcome) -> None:
        outcomes.append(outcome)

    kwargs.setdefault("command_builder", _fake_window(script))
    kwargs.setdefault("can_show_window", lambda: True)
    kwargs.setdefault("last_tab_grace_s", 1.0)
    return ChromeProfileSetup(
        host,
        setting=lambda: setting,
        on_completed=record,
        binary="chrome",
        relaunch_timeout_s=15,
        **kwargs,
    )


@pytest.fixture
async def host(tmp_path: Path) -> AsyncIterator[ChromeBrowserHost]:
    chrome_host = _new_host(tmp_path)
    await chrome_host.start()
    assert await chrome_host.wait_until_launched(timeout=15)
    try:
        yield chrome_host
    finally:
        await chrome_host.stop()


async def _cdp(host: ChromeBrowserHost) -> CdpConnection:
    return await connect_cdp(await resolve_browser_websocket_url(host.cdp_url))


async def _open_session_tab(host: ChromeBrowserHost, session_id: str, url: str) -> str:
    cdp = await _cdp(host)
    try:
        target_id = str((await cdp.command("Target.createTarget", {"url": url}))["targetId"])
    finally:
        await cdp.close()
    update_state(
        host.state_file, lambda state: state.tabs.setdefault(session_id, []).append(target_id)
    )
    return target_id


async def _page_urls(host: ChromeBrowserHost) -> dict[str, str]:
    cdp = await _cdp(host)
    try:
        infos = (await cdp.command("Target.getTargets"))["targetInfos"]
    finally:
        await cdp.close()
    return {info["targetId"]: info["url"] for info in infos}


async def _finished(outcomes: list[SetupOutcome]) -> SetupOutcome:
    await poll_until_async(lambda: outcomes, timeout_s=30)
    return outcomes[0]


async def test_setup_signs_in_relaunches_on_the_same_port_and_reopens_session_tabs(
    host: ChromeBrowserHost,
) -> None:
    port = host.port
    await _open_session_tab(host, "session-a", "https://a.example.com/doc")
    await _open_session_tab(host, "session-b", "https://b.example.com/mail")
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes)

    started = await setup.start("setup-1", "session-a")

    assert started.status == "started"
    running = read_state(host.state_file).setup
    assert (running.state, running.started_by_session) == (SETUP_RUNNING, "session-a")
    # A viewer attaching mid-setup is told so and retries, instead of claiming tabs.
    viewer = _FakeViewer()
    await _bridge(viewer, host, "session-a")
    await poll_until_async(lambda: viewer.closed is not None)
    assert viewer.closed is not None and viewer.closed[0] == WS_CLOSE_CHROME_BROWSER_SETTING_UP
    assert viewer.of_type("profile")[0]["status"] == "setting_up"

    assert await _finished(outcomes) == SetupOutcome("setup-1", success=True)
    state = read_state(host.state_file)
    assert state.setup == ChromeBrowserSetup(state=SETUP_IDLE)
    assert state.profile_directory == "Profile 1"
    assert state.setup_completed_at is not None
    assert state.port == port
    assert host.mode is ChromeBrowserMode.RUNNING
    assert host.pid is not None
    assert "--profile-directory=Profile 1" in psutil.Process(host.pid).cmdline()
    urls = await _page_urls(host)
    assert [urls[tab] for tab in state.tabs["session-a"]] == ["https://a.example.com/doc"]
    assert [urls[tab] for tab in state.tabs["session-b"]] == ["https://b.example.com/mail"]
    # The relaunched Chrome's startup tab is gone, so no session claims it.
    assert "about:blank" not in urls.values()

    # An existing runner reattaches on the same address and lands on its reopened tab.
    viewer = _FakeViewer()
    bridge = await _bridge(viewer, host, "session-a")
    try:
        await poll_until_async(lambda: viewer.of_type("state"))
        shown = viewer.of_type("state")[-1]
        assert shown["tab_id"] == state.tabs["session-a"][0]
        assert [tab["id"] for tab in shown["tabs"]] == state.tabs["session-a"]
    finally:
        viewer.disconnect()
        await bridge


@pytest.mark.parametrize(
    ("script", "setting", "reason", "profile_directory"),
    [
        ("close_window", _NO_DONE_PAGE, REASON_WINDOW_CLOSED, None),
        ("close_window", _SETTING, REASON_WINDOW_CLOSED, None),
        # A configured setup with a done page doesn't end on a signed-in close, but the next
        # launch still opens the profile Chrome ended signed in on.
        ("sign_in_then_close", _SETTING, REASON_WINDOW_CLOSED, "Default"),
        # The done page in the unmanaged first profile isn't done.
        ("done_in_first_profile", _SETTING, REASON_WINDOW_CLOSED, None),
        ("switch_without_account", _SETTING, REASON_NOT_SIGNED_IN, None),
        ("sign_in_then_close", _NO_DONE_PAGE, None, "Default"),
        # A plain-address done page ends setup like its regex form.
        ("switch_profile", _PREFIX_DONE_PAGE, None, "Profile 1"),
        ("die", _SETTING, REASON_CHROME_EXITED, None),
    ],
)
async def test_how_the_setup_window_ends_decides_the_outcome(
    host: ChromeBrowserHost,
    script: str,
    setting: ChromeBrowserProfileSetup,
    reason: str | None,
    profile_directory: str | None,
) -> None:
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, script, setting=setting)

    assert (await setup.start("setup-1", "session-a")).status == "started"

    outcome = await _finished(outcomes)
    assert outcome == SetupOutcome("setup-1", success=reason is None, reason=reason)
    state = read_state(host.state_file)
    assert state.profile_directory == profile_directory
    if reason is None:
        assert state.setup.state == SETUP_IDLE
    else:
        assert state.setup == ChromeBrowserSetup(
            state=SETUP_FAILED, started_by_session="session-a", message=FAILURE_MESSAGES[reason]
        )
        assert state.setup_completed_at is None
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)
    assert host.mode is ChromeBrowserMode.RUNNING


@pytest.mark.parametrize(
    ("completed_at", "account", "script", "reason"),
    [
        # Re-setup after expiry: the sign-in stays in the managed profile.
        ("2026-01-01T00:00:00+00:00", True, "sign_in_in_place", None),
        # An earlier setup ended on this signed-in profile without finishing: it counts.
        (None, True, "sign_in_in_place", None),
        # No account there: the first profile still doesn't count.
        ("2026-01-01T00:00:00+00:00", False, "done_in_first_profile", REASON_WINDOW_CLOSED),
    ],
)
async def test_a_profile_already_set_up_finishes_on_the_done_page_in_place(
    host: ChromeBrowserHost,
    completed_at: str | None,
    account: bool,
    script: str,
    reason: str | None,
) -> None:
    def set_up_before(state: Any) -> None:
        state.profile_directory = "Profile 1"
        state.setup_completed_at = completed_at

    update_state(host.state_file, set_up_before)
    info_cache = {"Default": {}, "Profile 1": {"gaia_id": "123"} if account else {}}
    (host.profile_dir / "Local State").write_text(
        json.dumps({"profile": {"info_cache": info_cache, "last_used": "Profile 1"}}),
        encoding="utf-8",
    )
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, script)

    await setup.start("setup-1", "session-a")

    assert await _finished(outcomes) == SetupOutcome(
        "setup-1", success=reason is None, reason=reason
    )
    assert read_state(host.state_file).profile_directory == "Profile 1"
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)


async def test_a_cancelled_setup_keeps_its_new_profile_and_a_retry_finishes_there(
    host: ChromeBrowserHost,
) -> None:
    """A work sign-in moves to a new managed profile; losing it would sign the browser out."""
    update_state(host.state_file, lambda state: setattr(state, "profile_directory", "Default"))
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "switch_and_wait")

    await setup.start("setup-1", "session-a")
    await poll_until_async(lambda: (host.profile_dir / SWITCHED_MARKER).exists(), timeout_s=10)
    await setup.cancel()

    assert (await _finished(outcomes)).reason == REASON_CANCELLED
    state = read_state(host.state_file)
    assert state.setup.state == SETUP_IDLE
    assert state.setup_completed_at is None
    assert state.profile_directory == "Profile 1"
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)
    assert "--profile-directory=Profile 1" in psutil.Process(host.pid).cmdline()

    # The retry opens in that profile, where the sign-in now finishes on the done page.
    retried: list[SetupOutcome] = []
    await _setup(host, retried, "sign_in_in_place").start("setup-2", "session-a")
    assert await _finished(retried) == SetupOutcome("setup-2", success=True, reason=None)
    state = read_state(host.state_file)
    assert (state.profile_directory, state.setup_completed_at is not None) == ("Profile 1", True)
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)


async def test_a_setup_that_fails_on_an_error_still_keeps_the_profile_chrome_signed_in(
    host: ChromeBrowserHost,
) -> None:
    update_state(host.state_file, lambda state: setattr(state, "profile_directory", "Default"))
    outcomes: list[SetupOutcome] = []
    # Chrome answers with an error while the setup looks for the new profile's window.
    setup = _setup(host, outcomes, "switch_then_error", last_tab_grace_s=0.1)

    await setup.start("setup-1", "session-a")

    assert (await _finished(outcomes)).reason == REASON_FAILED
    state = read_state(host.state_file)
    assert (state.profile_directory, state.setup_completed_at) == ("Profile 1", None)
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)
    assert "--profile-directory=Profile 1" in psutil.Process(host.pid).cmdline()


async def test_a_cancelled_setup_never_moves_to_another_signed_in_profile(
    host: ChromeBrowserHost,
) -> None:
    """An older profile signed in elsewhere in the folder isn't what the window ended on."""
    update_state(host.state_file, lambda state: setattr(state, "profile_directory", "Profile 2"))
    info_cache = {"Default": {}, "Profile 1": {"gaia_id": "123"}, "Profile 2": {}}
    (host.profile_dir / "Local State").write_text(
        json.dumps({"profile": {"info_cache": info_cache, "last_used": "Profile 2"}}),
        encoding="utf-8",
    )
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "idle")

    await setup.start("setup-1", "session-a")
    await poll_until_async(lambda: setup.child_pid is not None)
    await setup.cancel()

    assert (await _finished(outcomes)).reason == REASON_CANCELLED
    assert read_state(host.state_file).profile_directory == "Profile 2"
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)
    assert "--profile-directory=Profile 2" in psutil.Process(host.pid).cmdline()


async def test_an_open_setup_window_waits_for_the_user_however_long_until_cancelled(
    host: ChromeBrowserHost,
) -> None:
    """A sign-in, MFA and the work-profile prompt can take long with no page changing."""
    update_state(host.state_file, lambda state: setattr(state, "profile_directory", "Profile 2"))
    clock = _Clock()
    outcomes: list[SetupOutcome] = []
    # Its title keeps changing, which wakes the wait without the page changing.
    setup = _setup(host, outcomes, "retitle", clock=clock)

    await setup.start("setup-1", "session-a")
    await poll_until_async(lambda: (host.profile_dir / RETITLED_MARKER).exists(), timeout_s=10)
    window = psutil.Process(setup.child_pid)
    clock.offset += 3600
    # Long enough for several title changes to wake the wait past the old 10-minute limit.
    await asyncio.sleep(1.0)  # custom-lint: disable=sleep-then-assert -- proves nothing ends it

    assert outcomes == []
    assert window.is_running() and window.status() != "zombie"
    assert read_state(host.state_file).setup.state == SETUP_RUNNING
    await setup.cancel()
    assert (await _finished(outcomes)).reason == REASON_CANCELLED
    # Nothing signed in: the next launch opens the profile it used before.
    assert read_state(host.state_file).profile_directory == "Profile 2"
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)
    assert "--profile-directory=Profile 2" in psutil.Process(host.pid).cmdline()


async def test_a_profile_the_setup_chrome_finds_locked_fails_and_chrome_comes_back(
    host: ChromeBrowserHost,
) -> None:
    def lock_profile(profile_dir: Path) -> None:
        # Held by a live process that isn't this profile's Chrome.
        os.symlink(f"{socket.gethostname()}-{os.getpid()}", profile_dir / "SingletonLock")

    outcomes: list[SetupOutcome] = []
    setup = _setup(
        host, outcomes, command_builder=_fake_window("idle", before_launch=lock_profile)
    )

    await setup.start("setup-1", "session-a")

    assert (await _finished(outcomes)).reason == REASON_LAUNCH_FAILED
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)


async def test_one_setup_at_a_time_cancel_and_at_most_three_starts_in_ten_minutes(
    host: ChromeBrowserHost,
) -> None:
    clock = _Clock()
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "idle", clock=clock)

    assert (await setup.start("setup-1", "session-a")).status == "started"
    joined = await setup.start("setup-2", "session-b")
    assert (joined.status, joined.setup_id) == ("already_running", "setup-1")
    assert (await setup.reset())[0] == "busy"
    assert not await setup.cancel("setup-2")
    assert await setup.cancel("setup-1")
    assert outcomes == [SetupOutcome("setup-1", success=False, reason=REASON_CANCELLED)]
    assert read_state(host.state_file).setup.state == SETUP_IDLE

    for setup_id in ("setup-3", "setup-4"):
        assert (await setup.start(setup_id, "session-a")).status == "started"
        assert await setup.cancel(setup_id)
    assert (await setup.start("setup-5", "session-a")).status == "rate_limited"
    clock.offset += 600
    assert (await setup.start("setup-6", "session-a")).status == "started"
    await setup.close()
    assert setup.running_setup_id is None


async def test_setup_is_unavailable_without_a_setting_or_a_screen(
    host: ChromeBrowserHost,
) -> None:
    outcomes: list[SetupOutcome] = []
    assert (await _setup(host, outcomes, setting=None).start("s", "a")).status == "unavailable"
    no_screen = _setup(host, outcomes, can_show_window=lambda: False)
    assert (await no_screen.start("s", "a")).status == "unavailable"
    # A start page Chrome could read as a switch never reaches its command line.
    switch = ChromeBrowserProfileSetup(setup_start_url="--renderer-cmd-prefix=/bin/sh")
    assert (await _setup(host, outcomes, setting=switch).start("s", "a")).status == "unavailable"
    assert not outcomes
    assert read_state(host.state_file).setup.state == SETUP_IDLE
    assert not host_can_show_window({}, "linux")
    assert host_can_show_window({"DISPLAY": ":0"}, "linux")


def _recording_window(script: str, start_urls: list[str]) -> Any:
    """A fake window that also notes each start page the setup command opens."""
    build = _fake_window(script)

    def record(binary: str, **kwargs: Any) -> Sequence[str]:
        start_urls.append(kwargs["start_url"])
        return build(binary, **kwargs)

    return record


@pytest.mark.parametrize(
    ("setting", "script", "close_when_done"),
    [
        # No setting: the chosen page opens, and closing the signed-in window finishes.
        (None, "sign_in_then_close", True),
        # A setting's done page still ends setup; only its start page is replaced.
        (_SETTING, "switch_profile", True),
        # The chosen page may be on another site, so a signed-in close ends it too.
        (_SETTING, "sign_in_then_close", True),
    ],
    ids=["no-setting", "setting-done-page", "setting-signed-in-close"],
)
async def test_setup_opens_at_a_chosen_start_page(
    host: ChromeBrowserHost,
    setting: ChromeBrowserProfileSetup | None,
    script: str,
    close_when_done: bool,
) -> None:
    outcomes: list[SetupOutcome] = []
    start_urls: list[str] = []
    setup = _setup(
        host,
        outcomes,
        setting=setting,
        command_builder=_recording_window(script, start_urls),
    )

    started = await setup.start("setup-1", "session-a", start_url="https://login.example.com/")

    assert (started.status, started.close_when_done) == ("started", close_when_done)
    running = read_state(host.state_file).setup
    assert (running.state, running.close_when_done) == (SETUP_RUNNING, close_when_done)
    # A viewer attaching mid-setup, which has no setting of its own, gets the close-window steps.
    viewer = _FakeViewer()
    await _bridge(viewer, host, "session-a")
    await poll_until_async(lambda: viewer.closed is not None)
    assert viewer.of_type("profile")[0].get("close_when_done") is True
    assert await _finished(outcomes) == SetupOutcome("setup-1", success=True)
    assert start_urls == ["https://login.example.com/"]
    state = read_state(host.state_file)
    assert state.setup == ChromeBrowserSetup(state=SETUP_IDLE)
    assert state.setup_completed_at is not None
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)


async def test_a_chosen_start_page_must_be_http_and_shares_the_start_limit(
    host: ChromeBrowserHost,
) -> None:
    clock = _Clock()
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "idle", setting=_NO_DONE_PAGE, clock=clock)

    for bad in ("--renderer-cmd-prefix=/bin/sh", "file:///etc/passwd", "javascript:alert(1)", ""):
        refused = await setup.start("s", "a", start_url=bad)
        assert (refused.status, refused.error) == ("unavailable", INVALID_START_PAGE), bad
    # Chosen-page and configured starts count against the same limit.
    for setup_id, start_url in (
        ("setup-1", "https://login.example.com/"),
        ("setup-2", None),
        ("setup-3", "https://login.example.com/"),
    ):
        started = await setup.start(setup_id, "a", start_url=start_url)
        assert (started.status, started.close_when_done) == ("started", start_url is not None)
        joined = await setup.start("other", "b", start_url="https://other.example.com/")
        assert (joined.status, joined.close_when_done) == (
            "already_running",
            start_url is not None,
        )
        assert await setup.cancel(setup_id)
    limited = await setup.start("setup-4", "a", start_url="https://login.example.com/")
    assert limited.status == "rate_limited"
    assert setup.sign_in_available()
    no_screen = _setup(host, outcomes, setting=None, can_show_window=lambda: False)
    assert not no_screen.sign_in_available()
    assert (await no_screen.start("s", "a", start_url="https://login.example.com/")).error == (
        "This host has no screen to show the sign-in window on."
    )


async def test_a_host_killed_mid_setup_leaves_no_stuck_setup_on_next_start(tmp_path: Path) -> None:
    first = _new_host(tmp_path)
    first.prepare()
    # What a killed host leaves: setting_up in the state file and its setup
    # Chrome still running on the profile.
    update_state(
        first.state_file,
        lambda state: setattr(
            state, "setup", ChromeBrowserSetup(state=SETUP_RUNNING, started_by_session="a")
        ),
    )
    leftover = subprocess.Popen(
        [
            sys.executable,
            str(_FAKE_CHROME),
            "--remote-debugging-port=0",
            f"--user-data-dir={first.profile_dir}",
        ]
    )
    try:
        await poll_until_async(lambda: (first.profile_dir / "SingletonLock").is_symlink())
        # The killed host's profile claim dies with it.
        first._profile_lock.release(force=True)
        restarted = _new_host(tmp_path)
        outcomes: list[SetupOutcome] = []
        setup = _setup(restarted, outcomes, "idle")

        setup.recover_interrupted()
        await restarted.start()

        assert await restarted.wait_until_launched(timeout=15)
        assert leftover.wait(timeout=10) is not None
        assert (
            read_state(restarted.state_file).setup.message == FAILURE_MESSAGES[REASON_INTERRUPTED]
        )
        assert (await setup.start("setup-1", "a")).status == "started"
        await setup.close()
        await restarted.stop()
    finally:
        leftover.kill()
        leftover.wait()


async def test_reset_deletes_the_profile_and_state_except_the_port(
    host: ChromeBrowserHost,
) -> None:
    port = host.port
    first_pid = host.pid
    (host.profile_dir / "Cookies").write_text("signed in", encoding="utf-8")

    def signed_in(state: Any) -> None:
        state.profile_directory = "Profile 1"
        state.setup_completed_at = "2026-01-01T00:00:00+00:00"

    update_state(host.state_file, signed_in)

    assert await _setup(host, []).reset() == ("ok", None)

    state = read_state(host.state_file)
    assert (state.port, state.profile_directory, state.setup_completed_at) == (port, None, None)
    assert not (host.profile_dir / "Cookies").exists()
    assert host.pid not in {None, first_pid}
    assert "--profile-directory=Profile 1" not in psutil.Process(host.pid).cmdline()


def test_setup_command_is_visible_and_has_no_debugging_port(tmp_path: Path) -> None:
    command = setup_chrome_command(
        "chrome", profile_dir=tmp_path, profile_directory="Profile 1", start_url="https://x.test/"
    )
    assert "--remote-debugging-pipe" in command
    assert not any(arg.startswith(("--headless", "--remote-debugging-port")) for arg in command)
    assert command[-3:] == ["--profile-directory=Profile 1", "--", "https://x.test/"]
    with pytest.raises(ValueError, match="http"):
        setup_chrome_command(
            "chrome", profile_dir=tmp_path, profile_directory=None, start_url="--flag=1"
        )


def test_only_a_tracked_page_opening_or_closing_counts_as_progress() -> None:
    pages: dict[str, tuple[str, str]] = {}

    def event(method: str, target_id: str, target_type: str = "page") -> dict[str, Any]:
        info = {"targetId": target_id, "type": target_type, "url": "https://x.test/"}
        return {"method": method, "params": {"targetInfo": info, "targetId": target_id}}

    apply = ChromeProfileSetup._apply_event
    assert not apply(pages, event("Target.targetCreated", "worker", "service_worker"))
    assert not apply(pages, event("Target.targetDestroyed", "worker"))
    assert apply(pages, event("Target.targetCreated", "page"))
    assert apply(pages, event("Target.targetDestroyed", "page"))
    assert pages == {}


def test_signed_in_profile_reads_local_state_and_preferences(tmp_path: Path) -> None:
    assert signed_in_profile(tmp_path) is None
    local_state = {
        "profile": {
            "info_cache": {"Default": {}, "Profile 1": {}, "Profile 2": {"gaia_id": "123"}},
            "last_used": "Profile 1",
        }
    }
    (tmp_path / "Local State").write_text(json.dumps(local_state), encoding="utf-8")
    assert signed_in_profile(tmp_path) == "Profile 2"
    (tmp_path / "Profile 1").mkdir()
    (tmp_path / "Profile 1" / "Preferences").write_text(
        json.dumps({"account_info": [{"email": "user@example.com"}]}), encoding="utf-8"
    )
    assert signed_in_profile(tmp_path) == "Profile 1"


async def _failing_stop() -> None:
    raise OSError("could not remove chrome.pid")


async def test_a_hold_that_fails_part_way_is_still_released(
    host: ChromeBrowserHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "idle")
    monkeypatch.setattr(host, "_stop_process", _failing_stop)

    await setup.start("setup-1", "session-a")

    assert (await _finished(outcomes)).reason == REASON_FAILED
    assert host.mode is ChromeBrowserMode.RUNNING
    assert await setup.reset() == ("unavailable", "The host couldn't reset its Chrome profile.")
    assert host.mode is ChromeBrowserMode.RUNNING
    monkeypatch.undo()
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)


async def test_cancel_while_waiting_for_a_new_profile_window_is_a_cancel(
    host: ChromeBrowserHost,
) -> None:
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "close_window", last_tab_grace_s=30)
    await setup.start("setup-1", "session-a")
    await poll_until_async(lambda: (host.profile_dir / "fake-window-closed").exists())

    assert await setup.cancel()

    assert outcomes == [SetupOutcome("setup-1", success=False, reason=REASON_CANCELLED)]
    assert read_state(host.state_file).setup.state == SETUP_IDLE


async def test_host_shutdown_during_setup_does_not_relaunch_chrome(
    host: ChromeBrowserHost,
) -> None:
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "idle")
    await setup.start("setup-1", "session-a")
    await poll_until_async(lambda: host.mode is ChromeBrowserMode.HELD_FOR_SETUP)

    await setup.close()

    assert outcomes == [SetupOutcome("setup-1", success=False, reason=REASON_CANCELLED)]
    assert host.mode is ChromeBrowserMode.HELD_FOR_SETUP
    assert host.pid is None


async def test_setup_does_not_hold_chrome_when_the_open_tabs_cannot_be_read(
    host: ChromeBrowserHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _open_session_tab(host, "session-a", "https://a.example.com/doc")
    pid = host.pid
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes)
    monkeypatch.setattr(chrome_profile_setup, "_TAB_READ_RETRY_S", 0.0)

    @contextlib.asynccontextmanager
    async def unreachable() -> AsyncIterator[Any]:
        raise ConnectionError("DevTools discovery failed")
        yield

    monkeypatch.setattr(setup, "_browser", unreachable)

    await setup.start("setup-1", "session-a")

    assert (await _finished(outcomes)).reason == REASON_TABS_UNREADABLE
    assert read_state(host.state_file).setup.state == SETUP_FAILED
    assert (host.mode, host.pid) == (ChromeBrowserMode.RUNNING, pid)


async def test_a_setup_cancelled_while_it_starts_ends_without_holding_chrome(
    host: ChromeBrowserHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid = host.pid
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes)
    writing, proceed = asyncio.Event(), asyncio.Event()
    write = setup._write_setup

    async def paused_write(value: ChromeBrowserSetup) -> None:
        if value.state == SETUP_RUNNING:
            writing.set()
            await proceed.wait()
        await write(value)

    monkeypatch.setattr(setup, "_write_setup", paused_write)
    start = asyncio.create_task(setup.start("setup-1", "session-a"))
    await writing.wait()
    assert setup.running_setup_id == "setup-1"
    # The start's frame handler is cancelled, e.g. by a tunnel drop, then a cancel arrives.
    start.cancel()
    cancel = asyncio.create_task(setup.cancel())
    await asyncio.sleep(0)
    proceed.set()

    assert await cancel
    assert outcomes == [SetupOutcome("setup-1", success=False, reason=REASON_CANCELLED)]
    assert read_state(host.state_file).setup.state == SETUP_IDLE
    assert host.pid == pid
    with pytest.raises(asyncio.CancelledError):
        await start


async def test_a_cancelled_reset_keeps_chrome_held_until_the_profile_is_deleted(
    host: ChromeBrowserHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = _setup(host, [])
    wiping, proceed = threading.Event(), threading.Event()
    wipe = setup._wipe_profile

    def blocked_wipe() -> None:
        wiping.set()
        proceed.wait(timeout=30)
        wipe()

    monkeypatch.setattr(setup, "_wipe_profile", blocked_wipe)
    handler = asyncio.create_task(setup.reset("session-a"))
    await asyncio.to_thread(wiping.wait, 10)
    # The reset's frame handler is cancelled, e.g. by a tunnel drop, mid-delete.
    handler.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handler
    # An unshielded reset would already have released Chrome as the handler unwound.
    assert host.mode is ChromeBrowserMode.HELD_FOR_SETUP
    assert (await setup.reset())[0] == "busy"

    proceed.set()
    await poll_until_async(lambda: host.mode is ChromeBrowserMode.RUNNING, timeout_s=15)
    await poll_until_async(lambda: host.pid is not None, timeout_s=15)
    assert read_state(host.state_file).profile_directory is None


async def test_host_shutdown_during_reset_waits_for_the_delete_and_does_not_relaunch(
    host: ChromeBrowserHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = _setup(host, [])
    wiping, proceed = threading.Event(), threading.Event()
    deleted: list[bool] = []
    wipe = setup._wipe_profile

    def blocked_wipe() -> None:
        wiping.set()
        proceed.wait(timeout=30)
        wipe()
        deleted.append(True)

    monkeypatch.setattr(setup, "_wipe_profile", blocked_wipe)
    reset = asyncio.create_task(setup.reset("session-a"))
    await asyncio.to_thread(wiping.wait, 10)
    close = asyncio.create_task(setup.close())
    await asyncio.sleep(0.2)
    assert not close.done()
    proceed.set()
    await close

    assert deleted == [True]
    assert await reset == ("unavailable", "The host is stopping.")
    assert host.mode is ChromeBrowserMode.HELD_FOR_SETUP


async def test_a_session_that_ends_during_setup_gets_no_reopened_pages(
    host: ChromeBrowserHost,
) -> None:
    await _open_session_tab(host, "session-a", "https://a.example.com/doc")
    await _open_session_tab(host, "session-b", "https://b.example.com/mail")

    def served(state: Any) -> None:
        state.session_runners.update({"session-a": "runner-a", "session-b": "runner-b"})

    update_state(host.state_file, served)
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "idle")
    await setup.start("setup-1", "session-a")
    await poll_until_async(lambda: host.mode is ChromeBrowserMode.HELD_FOR_SETUP)

    # Session b's runner stops while Chrome is held, so its tabs can't close yet.
    await host.close_runner_tabs("runner-b", {"session-a": "runner-a", "session-b": "runner-b"})
    assert await setup.cancel()

    state = read_state(host.state_file)
    assert set(state.tabs) == {"session-a"}
    urls = await _page_urls(host)
    assert [urls[tab] for tab in state.tabs["session-a"]] == ["https://a.example.com/doc"]
    assert "https://b.example.com/mail" not in urls.values()


class _ScriptedCdp:
    """A setup window's DevTools connection that answers getTargets in turn."""

    def __init__(self, snapshots: list[list[dict[str, Any]]], events: list[dict[str, Any]]):
        self._snapshots = snapshots
        self.calls: list[tuple[str, Any]] = []
        self.events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        for event in events:
            self.events.put_nowait(event)

    async def command(self, method: str, params: Any = None) -> dict[str, Any]:
        self.calls.append((method, params))
        if method == "Target.getTargets":
            return {"targetInfos": self._snapshots.pop(0) if self._snapshots else []}
        if method == "Target.createTarget":
            return {"targetId": f"T{len(self.calls)}"}
        return {}


def _page(target_id: str, url: str, profile: str) -> dict[str, Any]:
    return {"targetId": target_id, "type": "page", "url": url, "browserContextId": profile}


@pytest.mark.parametrize("found_by", ["event", "snapshot"])
async def test_an_adopted_window_already_on_the_done_page_finishes_setup(
    tmp_path: Path, found_by: str
) -> None:
    first = _page("first", "https://sso.example.com/start", "unmanaged")
    done = _page("new", "https://done.example.com/home", "work")
    events = [{"method": "Target.targetDestroyed", "params": {"targetId": "first"}}]
    snapshots = [[first]]
    if found_by == "event":
        events.append({"method": "Target.targetCreated", "params": {"targetInfo": done}})
    else:
        snapshots.append([done])
    setup = _setup(_new_host(tmp_path), [], last_tab_grace_s=0.1)
    cdp = _ScriptedCdp(snapshots, events)

    # No event follows the adoption, so only a check right after it can finish.
    assert await setup._follow(cdp, _SETTING, already_set_up=False) is None  # type: ignore[arg-type]


async def test_a_window_gone_before_discovery_ends_setup_after_the_grace(tmp_path: Path) -> None:
    """Chrome on macOS can outlive its last window, so the connection stays open and silent."""
    setup = _setup(_new_host(tmp_path), [], last_tab_grace_s=0.1)
    cdp = _ScriptedCdp([[], []], [])

    reason = await asyncio.wait_for(
        setup._follow(cdp, _SETTING, already_set_up=False),  # type: ignore[arg-type]
        timeout=5,
    )

    assert reason == REASON_WINDOW_CLOSED


async def test_a_stop_signal_during_setup_closes_the_setup_window(host: ChromeBrowserHost) -> None:
    outcomes: list[SetupOutcome] = []
    setup = _setup(host, outcomes, "idle")
    await setup.start("setup-1", "session-a")
    await poll_until_async(lambda: setup.child_pid is not None)
    window = psutil.Process(setup.child_pid)
    await poll_until_async(lambda: (host.profile_dir / "SingletonLock").is_symlink())

    await asyncio.to_thread(host.stop_for_signal_exit)

    assert host.mode is ChromeBrowserMode.STOPPED
    await poll_until_async(lambda: not window.is_running() or window.status() == "zombie")
    assert (await _finished(outcomes)).reason == REASON_CHROME_EXITED
    await setup.close()


async def test_each_reopened_page_opens_in_its_own_window(tmp_path: Path) -> None:
    host = _new_host(tmp_path)
    host.state_file.parent.mkdir(parents=True, exist_ok=True)
    setup = _setup(host, [])
    cdp = _ScriptedCdp([[_page("startup", "about:blank", "default")]], [])

    @contextlib.asynccontextmanager
    async def browser() -> AsyncIterator[Any]:
        yield cdp

    setup._browser = browser  # type: ignore[method-assign]
    pages = {"session-a": ["https://a.example.com/1", "https://a.example.com/2"]}
    await setup._reopen({**pages, "session-b": ["https://b.example.com/mail"]}, {})

    # Chrome paints only a window's front tab, so each page needs its own window.
    created = [params for method, params in cdp.calls if method == "Target.createTarget"]
    assert len(created) == 3
    assert all(params["newWindow"] is True for params in created)
