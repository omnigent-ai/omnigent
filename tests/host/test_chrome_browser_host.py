"""Tests for the Chrome the host launches and owns, run against a fake Chrome process."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import textwrap
import time
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import click
import httpx
import psutil
import pytest
import yaml
from click.testing import CliRunner

from omnigent.cli import cli as cli_group
from omnigent.cli_diagnostics import suppresses_recovery_hint
from omnigent.host import chrome_browser_host as chrome_browser_host_module
from omnigent.host.chrome_browser_host import (
    ChromeBrowserHost,
    ChromeBrowserInUseError,
    ChromeBrowserMode,
    ChromeProfileInUseError,
    chrome_command,
    configure_chrome_browser_host,
    reset_chrome_browser_profile,
    save_profile_setup,
    saved_profile_setup,
)
from omnigent.host.chrome_profile_setup import setup_chrome_command
from omnigent.host.daemon_lifecycle import HostDaemonRecord, write_daemon_record
from omnigent.process_logging import DATA_DIR_ENV_VAR
from omnigent.runner import chrome_browser as chrome_browser_module
from omnigent.runner.chrome_browser import (
    CHROME_BROWSER_CDP_URL_ENV,
    CHROME_BROWSER_LOOPBACK_HELD_ENV,
    WS_CLOSE_CHROME_BROWSER_UNREACHABLE,
    TabOwnership,
    bridge_chrome_browser_to_websocket,
    connect_cdp,
    resolve_browser_websocket_url,
)
from omnigent.runner.chrome_browser_state import (
    CHROME_BROWSER_STATE_FILE_ENV,
    ChromeBrowserSetup,
    ChromeBrowserState,
    read_state,
    state_file_path,
    update_state,
)
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.host.fake_chrome import PERMISSIONS_FILE, PERMISSIONS_HOLD_FILE
from tests.runner.test_chrome_browser import _FakeViewer

_FAKE_CHROME = Path(__file__).with_name("fake_chrome.py")

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")


def _fake_chrome_command(_binary: str, **kwargs: Any) -> Sequence[str]:
    return [sys.executable, str(_FAKE_CHROME), *chrome_command("chrome", **kwargs)[1:]]


def _new_host(data_dir: Path, *, binary: str | None = "chrome") -> ChromeBrowserHost:
    """A host Chrome that runs the fake; ``binary=None`` finds one, as a real host does."""
    return ChromeBrowserHost(
        data_dir,
        binary=binary,
        command_builder=_fake_chrome_command,
        backoff_s=(0.05,),
        startup_timeout_s=15,
    )


@pytest.fixture
async def host(tmp_path: Path) -> AsyncIterator[ChromeBrowserHost]:
    chrome_host = _new_host(tmp_path)
    try:
        yield chrome_host
    finally:
        await chrome_host.stop()


async def _answers(url: str) -> bool:
    async with httpx.AsyncClient(timeout=2, trust_env=False) as client:
        try:
            return (await client.get(f"{url}/json/version")).is_success
        except httpx.HTTPError:
            return False


async def _bridge(
    viewer: _FakeViewer, chrome_host: ChromeBrowserHost, session_id: str
) -> asyncio.Task[None]:
    return asyncio.create_task(
        bridge_chrome_browser_to_websocket(
            viewer,
            read_only=False,
            cdp_url=chrome_host.cdp_url,
            session_id=session_id,
            state_file=chrome_host.state_file,
            # As in a runner this host started (``runner_env``).
            loopback_held=True,
        )
    )


async def test_start_prepares_a_private_profile_and_a_saved_port(
    host: ChromeBrowserHost, tmp_path: Path
) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)

    root = tmp_path / "chrome-browser"
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE((root / "profile").stat().st_mode) == 0o700
    assert read_state(host.state_file).port == host.port
    assert (root / "chrome.pid").read_text() == str(host.pid)
    assert host.runner_env() == {
        CHROME_BROWSER_CDP_URL_ENV: f"http://127.0.0.1:{host.port}",
        CHROME_BROWSER_STATE_FILE_ENV: str(host.state_file),
        CHROME_BROWSER_LOOPBACK_HELD_ENV: "1",
    }
    assert await _answers(host.cdp_url)


_LOOPBACK_GRANT = {"permission": {"name": "loopback-network"}, "setting": "granted"}


def _grants(profile: Path) -> list[dict[str, Any]]:
    path = profile / PERMISSIONS_FILE
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _bridge_viewer(
    viewer: _FakeViewer, cdp_url: str, *, loopback_held: bool, state_file: Path | None = None
) -> asyncio.Task[None]:
    return asyncio.create_task(
        bridge_chrome_browser_to_websocket(
            viewer,
            read_only=False,
            cdp_url=cdp_url,
            session_id="session-a" if state_file is not None else None,
            state_file=state_file,
            loopback_held=loopback_held,
        )
    )


def _granted_after_revoke(profile: Path) -> bool:
    lines = _grants(profile)
    revoked = [i for i, line in enumerate(lines) if line == {"revoked": True}]
    return bool(revoked) and _LOOPBACK_GRANT in lines[revoked[-1] + 1 :]


async def test_the_host_holds_chromes_loopback_grant_and_renews_it(
    host: ChromeBrowserHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chrome takes a grant back when any client that gave it leaves, so the host keeps it."""
    monkeypatch.setattr(chrome_browser_host_module, "LOOPBACK_RENEW_S", 0.05)
    profile = tmp_path / "chrome-browser" / "profile"
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    await poll_until_async(lambda: _grants(profile)[:1] == [_LOOPBACK_GRANT], timeout_s=10)

    # A viewer of this host gives no grant, so its leaving takes nothing back.
    viewer = _FakeViewer()
    bridge = _bridge_viewer(viewer, host.cdp_url, loopback_held=True, state_file=host.state_file)
    await poll_until_async(lambda: viewer.of_type("state"), timeout_s=10)
    viewer.disconnect()
    await bridge
    assert {"revoked": True} not in _grants(profile)

    # One that does, as under an older host, takes it back as it leaves; the host renews it.
    viewer = _FakeViewer()
    bridge = _bridge_viewer(viewer, host.cdp_url, loopback_held=False, state_file=host.state_file)
    await poll_until_async(lambda: viewer.of_type("state"), timeout_s=10)
    viewer.disconnect()
    await bridge
    await poll_until_async(lambda: _granted_after_revoke(profile), timeout_s=5)


async def test_a_host_grant_chrome_doesnt_answer_is_tried_again_while_chrome_runs(
    host: ChromeBrowserHost, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its runners give no grant of their own, so the host must not give up on one."""
    monkeypatch.setattr(chrome_browser_host_module, "LOOPBACK_RENEW_S", 0.05)
    profile = tmp_path / "chrome-browser" / "profile"
    profile.mkdir(parents=True)
    (profile / PERMISSIONS_HOLD_FILE).touch()
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    pid = host.pid
    await poll_until_async(lambda: {"withheld": True} in _grants(profile), timeout_s=10)

    (profile / PERMISSIONS_HOLD_FILE).unlink()

    await poll_until_async(lambda: _LOOPBACK_GRANT in _grants(profile), timeout_s=10)
    assert host.pid == pid


async def test_viewers_of_an_operators_own_chrome_hold_and_renew_its_loopback_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No host owns this Chrome: its viewers give the grant, browser-wide, and renew it."""
    monkeypatch.setattr(chrome_browser_module, "LOOPBACK_RENEW_S", 0.05)
    profile = tmp_path / "own-chrome"
    profile.mkdir()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    cdp_url = f"http://127.0.0.1:{port}"
    chrome = subprocess.Popen(
        [
            sys.executable,
            str(_FAKE_CHROME),
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
        ]
    )

    def answers() -> bool:
        try:
            return httpx.get(f"{cdp_url}/json/version", trust_env=False).is_success
        except httpx.HTTPError:
            return False

    try:
        await poll_until_async(answers, timeout_s=15)
        first, second = _FakeViewer(), _FakeViewer()
        bridges = [
            _bridge_viewer(first, cdp_url, loopback_held=False),
            _bridge_viewer(second, cdp_url, loopback_held=False),
        ]
        await poll_until_async(lambda: len(_grants(profile)) >= 2, timeout_s=10)
        assert _grants(profile)[0] == _LOOPBACK_GRANT
        # One viewer leaving takes the grant back; the other renews it.
        first.disconnect()
        await bridges[0]
        await poll_until_async(lambda: _granted_after_revoke(profile), timeout_s=5)
        second.disconnect()
        await bridges[1]
    finally:
        chrome.terminate()
        chrome.wait(timeout=10)


async def test_a_crashed_chrome_restarts_on_the_same_address_and_the_runner_reattaches(
    host: ChromeBrowserHost,
) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    address, first_pid = host.cdp_url, host.pid
    assert first_pid is not None
    viewer = _FakeViewer()
    bridge = await _bridge(viewer, host, "session-a")
    await poll_until_async(lambda: viewer.of_type("state"))
    first_tab = viewer.of_type("state")[-1]["tab_id"]

    os.kill(first_pid, signal.SIGKILL)

    await asyncio.wait_for(bridge, timeout=10)
    assert viewer.closed is not None and viewer.closed[0] == WS_CLOSE_CHROME_BROWSER_UNREACHABLE
    await poll_until_async(lambda: host.pid not in {None, first_pid}, timeout_s=15)
    assert host.cdp_url == address
    assert await _answers(address)
    # The old Chrome's tab ids are dropped, and the session gets a tab in the new one.
    assert read_state(host.state_file).tabs == {}
    viewer = _FakeViewer()
    bridge = await _bridge(viewer, host, "session-a")
    await poll_until_async(lambda: viewer.of_type("state"))
    new_tab = viewer.of_type("state")[-1]["tab_id"]
    assert new_tab != first_tab
    assert read_state(host.state_file).tabs == {"session-a": [new_tab]}
    viewer.disconnect()
    await asyncio.wait_for(bridge, timeout=5)


async def test_a_new_host_keeps_the_port_and_stops_the_chrome_the_last_one_left(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    first = _new_host(data_dir)
    await first.start()
    assert await first.wait_until_launched(timeout=15)
    leftover_pid, port = first.pid, first.port
    assert leftover_pid is not None
    # The host dies without stopping its Chrome, which releases its profile claim.
    supervisor = first._supervisor
    assert supervisor is not None
    supervisor.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await supervisor
    first._process = None
    first._profile_lock.release(force=True)

    # The same folder spelled through a symlink is still recognised as ours.
    link = tmp_path / "link"
    link.symlink_to(data_dir)
    second = _new_host(link)
    try:
        await second.start()
        assert await second.wait_until_launched(timeout=15)
        assert second.port == port
        assert second.pid not in {None, leftover_pid}
        assert not psutil.pid_exists(leftover_pid) or (
            psutil.Process(leftover_pid).status() == psutil.STATUS_ZOMBIE
        )
    finally:
        await second.stop()
        with contextlib.suppress(psutil.Error):
            psutil.Process(leftover_pid).kill()


async def test_a_second_host_on_the_machine_leaves_the_first_hosts_chrome_alone(
    host: ChromeBrowserHost, tmp_path: Path
) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    pid = host.pid
    config = tmp_path / "config.yaml"
    config.write_text("host:\n  chrome_browser: host\n")
    environ: dict[str, str] = {}

    with pytest.raises(ChromeProfileInUseError, match="Another Omnigent host"):
        configure_chrome_browser_host(
            tmp_path, config_path=config, requested=False, environ=environ
        )

    assert environ == {}
    assert host.pid == pid
    assert await _answers(host.cdp_url)
    await host.stop()
    # Once the first host stops, the profile is free for another.
    assert configure_chrome_browser_host(
        tmp_path, config_path=config, requested=False, environ=environ
    )


async def test_a_live_process_that_is_not_our_chrome_is_never_stopped(
    host: ChromeBrowserHost,
) -> None:
    host.prepare()
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        # A reused pid in both of the places a leftover Chrome is looked up.
        (host.profile_dir.parent / "chrome.pid").write_text(str(bystander.pid))
        os.symlink(f"{socket.gethostname()}-{bystander.pid}", host.profile_dir / "SingletonLock")

        await host.start()
        assert await host.wait_until_launched(timeout=15)

        assert bystander.poll() is None
    finally:
        bystander.kill()
        bystander.wait()


async def test_a_hold_during_startup_stops_the_launch_without_waiting_it_out(
    tmp_path: Path,
) -> None:
    def never_answers(_binary: str, **_kwargs: Any) -> Sequence[str]:
        return [sys.executable, "-c", "import time; time.sleep(60)"]

    chrome_host = ChromeBrowserHost(
        tmp_path, binary="chrome", command_builder=never_answers, startup_timeout_s=30
    )
    try:
        await chrome_host.start()
        pid_file = tmp_path / "chrome-browser" / "chrome.pid"
        await poll_until_async(pid_file.exists)
        starting = psutil.Process(int(pid_file.read_text()))

        await asyncio.wait_for(chrome_host.hold_for_setup(), timeout=5)

        assert chrome_host.mode is ChromeBrowserMode.HELD_FOR_SETUP
        assert not starting.is_running() or starting.status() == psutil.STATUS_ZOMBIE
        assert read_state(chrome_host.state_file).launch_error is None
    finally:
        await chrome_host.stop()


_SIGNALLED_HOST = """
import asyncio, sys, time
from pathlib import Path
from omnigent.host import crash_reporting
from omnigent.host.chrome_browser_host import ChromeBrowserHost, chrome_command

def command(_binary, **kwargs):
    return [sys.executable, sys.argv[2], *chrome_command("chrome", **kwargs)[1:]]

async def main():
    host = ChromeBrowserHost(
        Path(sys.argv[1]), binary="chrome", command_builder=command, backoff_s=(0.1,)
    )
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    # A slow debug sink keeps the exit thread draining while the event loop runs on.
    crash_reporting.drain_debug_sink = lambda: time.sleep(2)
    crash_reporting.set_signal_exit_callback(host.stop_for_signal_exit)
    crash_reporting.install_host_signal_handlers()
    print(host.pid, flush=True)
    while True:
        await asyncio.sleep(0.05)

asyncio.run(main())
"""


def _chromes_on(profile_dir: Path) -> list[int]:
    flag = f"--user-data-dir={profile_dir.resolve()}"
    found = []
    for process in psutil.process_iter(["cmdline", "status"]):
        if flag in (process.info["cmdline"] or []) and process.info["status"] != "zombie":
            found.append(process.pid)
    return found


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_a_stop_signal_to_the_host_stops_its_chrome(tmp_path: Path, signum: int) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(_SIGNALLED_HOST), str(tmp_path), str(_FAKE_CHROME)],
        stdout=subprocess.PIPE,
        text=True,
    )
    chrome_pid = None
    try:
        assert proc.stdout is not None
        chrome_pid = int(proc.stdout.readline())
        chrome = psutil.Process(chrome_pid)

        proc.send_signal(signum)
        proc.wait(timeout=15)

        assert proc.returncode == -signum
        assert not chrome.is_running() or chrome.status() == psutil.STATUS_ZOMBIE
        # Nor did the host start another Chrome on its profile before it died.
        assert _chromes_on(tmp_path / "chrome-browser" / "profile") == []
    finally:
        if proc.poll() is None:
            proc.kill()
        for pid in [chrome_pid, *_chromes_on(tmp_path / "chrome-browser" / "profile")]:
            if pid is not None:
                with contextlib.suppress(psutil.Error):
                    psutil.Process(pid).kill()


async def test_a_stale_profile_lock_is_cleared_before_launch(
    host: ChromeBrowserHost,
) -> None:
    host.prepare()
    dead = subprocess.Popen([sys.executable, "-c", ""])
    dead.wait()
    os.symlink(f"{socket.gethostname()}-{dead.pid}", host.profile_dir / "SingletonLock")

    await host.start()

    assert await host.wait_until_launched(timeout=15)


async def test_a_port_taken_by_another_program_fails_with_a_reason_the_tab_shows(
    host: ChromeBrowserHost,
) -> None:
    host.prepare()
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    squatter.bind(("127.0.0.1", host.port))
    squatter.listen()
    try:
        await host.start()
        await poll_until_async(lambda: read_state(host.state_file).launch_error)
        error = read_state(host.state_file).launch_error or ""
        assert f"Port {host.port}" in error
        assert host.pid is None

        viewer = _FakeViewer()
        await asyncio.wait_for(await _bridge(viewer, host, "session-a"), timeout=10)
        assert viewer.of_type("notice") == [{"type": "notice", "message": error}]
        assert (
            viewer.closed is not None and viewer.closed[0] == WS_CLOSE_CHROME_BROWSER_UNREACHABLE
        )
    finally:
        squatter.close()
    # Once the port is free again, the next attempt starts Chrome on it.
    assert await host.wait_until_launched(timeout=15)
    assert read_state(host.state_file).launch_error is None


async def test_holding_for_setup_stops_chrome_until_it_is_released(
    host: ChromeBrowserHost,
) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    first_pid = host.pid

    await host.hold_for_setup()

    assert host.mode is ChromeBrowserMode.HELD_FOR_SETUP
    assert host.pid is None
    assert not (host.profile_dir / "SingletonLock").is_symlink()
    await asyncio.sleep(0.3)
    assert host.pid is None, "a held Chrome must not be restarted"
    with pytest.raises(RuntimeError):
        await host.hold_for_setup()

    await host.release_from_setup()

    await poll_until_async(lambda: host.pid not in {None, first_pid}, timeout_s=15)
    assert host.mode is ChromeBrowserMode.RUNNING
    assert await _answers(host.cdp_url)


async def test_closing_a_session_closes_only_its_tabs(host: ChromeBrowserHost) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    viewers = {name: _FakeViewer() for name in ("session-a", "session-b")}
    bridges = []
    for name, viewer in viewers.items():
        bridges.append(await _bridge(viewer, host, name))
        await poll_until_async(lambda viewer=viewer: viewer.of_type("state"))
    tabs = read_state(host.state_file).tabs
    assert set(tabs) == {"session-a", "session-b"}

    await host.close_runner_tabs("runner-a", {"session-a": "runner-a", "session-b": "runner-b"})

    assert set(read_state(host.state_file).tabs) == {"session-b"}
    assert read_state(host.state_file).closing_tabs == []
    async with httpx.AsyncClient(trust_env=False) as client:
        listed = (
            await client.get(f"{host.cdp_url}/json/close/{tabs['session-a'][0]}")
        ).status_code
    assert listed == 404, "session-a's tab should already be closed"
    for viewer in viewers.values():
        viewer.disconnect()
    for bridge in bridges:
        await asyncio.wait_for(bridge, timeout=5)
    async with httpx.AsyncClient(trust_env=False) as client:
        kept = (await client.get(f"{host.cdp_url}/json/close/{tabs['session-b'][0]}")).status_code
    assert kept == 200, "session-b's tab should still be open"


async def test_stopping_closes_a_sessions_tabs_though_the_state_file_cant_be_written(
    host: ChromeBrowserHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    viewers = {name: _FakeViewer() for name in ("session-a", "session-b")}
    bridges = []
    for name, viewer in viewers.items():
        bridges.append(await _bridge(viewer, host, name))
        await poll_until_async(lambda viewer=viewer: viewer.of_type("state"))
    tabs = read_state(host.state_file).tabs

    def locked(*_args: object, **_kwargs: object) -> None:
        raise TimeoutError("another writer holds the state file")

    # Every write the host tries, as with another writer holding the file's lock.
    monkeypatch.setattr(chrome_browser_host_module, "update_state", locked)
    await host.close_runner_tabs("runner-a", {"session-a": "runner-a", "session-b": "runner-b"})

    async with httpx.AsyncClient(trust_env=False) as client:
        stopped = (
            await client.get(f"{host.cdp_url}/json/close/{tabs['session-a'][0]}")
        ).status_code
    assert stopped == 404, "the stopped session's tab should already be closed"
    for viewer in viewers.values():
        viewer.disconnect()
    for bridge in bridges:
        await asyncio.wait_for(bridge, timeout=5)
    async with httpx.AsyncClient(trust_env=False) as client:
        kept = (await client.get(f"{host.cdp_url}/json/close/{tabs['session-b'][0]}")).status_code
    assert kept == 200, "the other session's tab should still be open"


async def test_a_closing_tab_stays_unclaimable_until_chrome_closes_it(
    host: ChromeBrowserHost, monkeypatch: pytest.MonkeyPatch
) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    viewer = _FakeViewer()
    bridge = await _bridge(viewer, host, "session-a")
    await poll_until_async(lambda: viewer.of_type("state"))
    (tab,) = read_state(host.state_file).tabs["session-a"]
    close_targets = host._close_targets
    claimed_meanwhile: list[set[str]] = []
    attempts: list[int] = []

    async def close_after_another_session_claims(target_ids: Sequence[str]) -> set[str]:
        # Another session attaches while the close is under way.
        claimed_meanwhile.append(
            await TabOwnership("session-b", host.state_file).claim(
                [{"targetId": tab, "type": "page"}]
            )
        )
        attempts.append(len(target_ids))
        # The first close fails; the next stop retries it.
        return set() if len(attempts) == 1 else await close_targets(target_ids)

    monkeypatch.setattr(host, "_close_targets", close_after_another_session_claims)

    await host.close_runner_tabs("runner-a", {"session-a": "runner-a"})
    assert claimed_meanwhile == [set()]
    assert read_state(host.state_file).closing_tabs == [tab]

    await host.close_runner_tabs("runner-b", {})

    assert claimed_meanwhile == [set(), set()]
    assert read_state(host.state_file).closing_tabs == []
    assert "session-b" not in read_state(host.state_file).tabs
    viewer.disconnect()
    await asyncio.wait_for(bridge, timeout=5)


async def test_pop_ups_opened_while_nobody_watched_close_with_their_session(
    host: ChromeBrowserHost,
) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    viewer = _FakeViewer()
    bridge = await _bridge(viewer, host, "session-a")
    await poll_until_async(lambda: viewer.of_type("state"))
    (tab,) = read_state(host.state_file).tabs["session-a"]
    viewer.disconnect()
    await asyncio.wait_for(bridge, timeout=5)
    # With no viewer attached, the tab opens a pop-up, which opens another.
    cdp = await connect_cdp(await resolve_browser_websocket_url(host.cdp_url))
    try:
        pop_up = (await cdp.command("Target.createTarget", {"openerId": tab}))["targetId"]
        nested = (await cdp.command("Target.createTarget", {"openerId": pop_up}))["targetId"]
    finally:
        await cdp.close()

    await host.close_runner_tabs("runner-a", {"session-a": "runner-a"})

    async with httpx.AsyncClient(trust_env=False) as client:
        for target_id in (tab, pop_up, nested):
            gone = (await client.get(f"{host.cdp_url}/json/close/{target_id}")).status_code
            assert gone == 404, f"{target_id} should be closed"
    other = _FakeViewer()
    other_bridge = await _bridge(other, host, "session-b")
    await poll_until_async(lambda: other.of_type("state"))
    assert not {pop_up, nested} & set(read_state(host.state_file).tabs["session-b"])
    other.disconnect()
    await asyncio.wait_for(other_bridge, timeout=5)


def test_host_owned_chrome_is_off_unless_turned_on(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("host:\n  name: laptop\n")
    environ: dict[str, str] = {}

    assert (
        configure_chrome_browser_host(
            tmp_path, config_path=config, requested=False, environ=environ
        )
        is None
    )
    assert environ == {}


@pytest.mark.parametrize("requested", [True, False], ids=["flag", "setting"])
def test_turning_it_on_prepares_the_host_chrome_and_leaves_the_env_alone(
    tmp_path: Path, requested: bool
) -> None:
    """The host gives runners Chrome's address at each launch, not through its own env."""
    config = tmp_path / "config.yaml"
    config.write_text("host:\n  chrome_browser: host\n" if not requested else "")
    environ: dict[str, str] = {}

    chrome_host = configure_chrome_browser_host(
        tmp_path, config_path=config, requested=requested, environ=environ
    )

    assert chrome_host is not None
    assert environ == {}
    assert read_state(state_file_path(tmp_path)).port == chrome_host.port


def test_bring_your_own_chrome_turns_host_owned_chrome_off(tmp_path: Path) -> None:
    environ = {CHROME_BROWSER_CDP_URL_ENV: "http://127.0.0.1:9222"}

    assert (
        configure_chrome_browser_host(
            tmp_path, config_path=tmp_path / "missing.yaml", requested=True, environ=environ
        )
        is None
    )
    assert environ == {CHROME_BROWSER_CDP_URL_ENV: "http://127.0.0.1:9222"}
    assert not state_file_path(tmp_path).exists()


def test_the_saved_port_is_reused(tmp_path: Path) -> None:
    update_state(state_file_path(tmp_path), lambda state: setattr(state, "port", 45999))

    chrome_host = _new_host(tmp_path)
    chrome_host.prepare()

    assert chrome_host.cdp_url == "http://127.0.0.1:45999"


def test_covered_windows_keep_painting_so_every_session_streams(tmp_path: Path) -> None:
    command = chrome_command("chrome", port=9, profile_dir=tmp_path, profile_directory=None)
    assert "--disable-backgrounding-occluded-windows" in command


def test_chrome_renders_at_the_densest_viewer_scale(tmp_path: Path) -> None:
    command = chrome_command("chrome", port=9, profile_dir=tmp_path, profile_directory=None)
    # Headless Chrome screencasts at its launch scale; viewers only scale frames down.
    assert "--force-device-scale-factor=2" in command


def test_host_chrome_keeps_its_profile_key_out_of_the_os_keychain(tmp_path: Path) -> None:
    headless = chrome_command("chrome", port=9, profile_dir=tmp_path, profile_directory=None)
    setup = setup_chrome_command(
        "chrome", profile_dir=tmp_path, profile_directory=None, start_url="https://x.test/"
    )
    # Both commands open the same profile, so they must encrypt it with the same key store.
    for command in (headless, setup):
        assert {"--use-mock-keychain", "--password-store=basic"} <= set(command)


def _signed_in_profile(data_dir: Path) -> ChromeBrowserHost:
    chrome_host = _new_host(data_dir)
    chrome_host.prepare()
    (chrome_host.profile_dir / "Local State").write_text("{}", encoding="utf-8")

    def signed_in(state: Any) -> None:
        state.profile_directory = "Profile 1"
        state.setup_completed_at = "2026-01-01T00:00:00+00:00"
        state.setup = ChromeBrowserSetup(state="failed", message="Browser setup was cancelled.")

    update_state(chrome_host.state_file, signed_in)
    return chrome_host


def _stopped_signed_in_profile(data_dir: Path) -> ChromeBrowserHost:
    chrome_host = _signed_in_profile(data_dir)
    # A stopped host has let go of its profile claim.
    asyncio.run(chrome_host.stop())
    return chrome_host


def test_an_offline_reset_deletes_the_profile_and_keeps_the_port(tmp_path: Path) -> None:
    chrome_host = _stopped_signed_in_profile(tmp_path)

    assert reset_chrome_browser_profile(tmp_path) is True

    assert list(chrome_host.profile_dir.iterdir()) == []
    assert stat.S_IMODE(chrome_host.profile_dir.stat().st_mode) == 0o700
    state = read_state(chrome_host.state_file)
    assert state.port == chrome_host.port
    assert state.profile_directory is None
    assert state.setup_completed_at is None
    assert state.setup == ChromeBrowserSetup()


def test_an_offline_reset_with_no_profile_does_nothing(tmp_path: Path) -> None:
    assert reset_chrome_browser_profile(tmp_path) is False
    assert not state_file_path(tmp_path).exists()


async def test_an_offline_reset_refuses_while_the_host_chrome_runs(
    host: ChromeBrowserHost,
) -> None:
    await host.start()
    assert await host.wait_until_launched(timeout=15)
    (host.profile_dir / "Local State").write_text("{}", encoding="utf-8")

    # Spelled through a symlink, so only the resolved path matches the running Chrome.
    linked_data_dir = host.profile_dir.parent.parent.with_name("linked-data")
    linked_data_dir.symlink_to(host.profile_dir.parent.parent)

    with pytest.raises(ChromeBrowserInUseError, match="Stop the host first"):
        await asyncio.to_thread(reset_chrome_browser_profile, linked_data_dir)

    assert (host.profile_dir / "Local State").exists()


def test_an_offline_reset_refuses_while_a_host_is_running(tmp_path: Path) -> None:
    # The host can be between Chrome restarts, with no Chrome holding the profile.
    chrome_host = _signed_in_profile(tmp_path)
    write_daemon_record(
        HostDaemonRecord(
            pid=os.getpid(),
            target="local",
            mode="local",
            server_url=None,
            log_path=None,
            started_at=int(time.time()),
        ),
        base_dir=tmp_path,
    )

    with pytest.raises(ChromeBrowserInUseError, match="A host is running"):
        reset_chrome_browser_profile(tmp_path)

    assert (chrome_host.profile_dir / "Local State").exists()


def test_an_offline_reset_refuses_while_a_host_claims_the_profile(tmp_path: Path) -> None:
    # A foreground host holds its claim between Chrome restarts, with no daemon record.
    chrome_host = _signed_in_profile(tmp_path)

    with pytest.raises(ChromeBrowserInUseError, match="owns the Chrome browser profile"):
        reset_chrome_browser_profile(tmp_path)

    assert (chrome_host.profile_dir / "Local State").exists()


def test_an_offline_reset_clears_state_left_without_a_profile(tmp_path: Path) -> None:
    chrome_host = _stopped_signed_in_profile(tmp_path)
    shutil.rmtree(chrome_host.profile_dir)

    assert reset_chrome_browser_profile(tmp_path) is True

    assert read_state(chrome_host.state_file).setup_completed_at is None


def test_host_reset_chrome_browser_flag_resets_and_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome_host = _stopped_signed_in_profile(tmp_path)
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(tmp_path))

    result = CliRunner().invoke(cli_group, ["host", "--reset-chrome-browser"])

    assert result.exit_code == 0, result.output
    assert "profile was deleted" in result.output
    assert list(chrome_host.profile_dir.iterdir()) == []


def test_host_reset_chrome_browser_refusal_skips_the_stale_host_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome_host = _signed_in_profile(tmp_path)
    write_daemon_record(
        HostDaemonRecord(
            pid=os.getpid(),
            target="local",
            mode="local",
            server_url=None,
            log_path=None,
            started_at=int(time.time()),
        ),
        base_dir=tmp_path,
    )
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(tmp_path))

    result = CliRunner().invoke(
        cli_group, ["host", "--reset-chrome-browser"], standalone_mode=False
    )

    assert isinstance(result.exception, click.ClickException)
    assert "A host is running" in result.exception.format_message()
    assert suppresses_recovery_hint(result.exception)
    assert (chrome_host.profile_dir / "Local State").exists()


@pytest.mark.parametrize(
    "other_args",
    [["--chrome-browser"], ["--server", ""], ["--open-in-desktop"], ["status"]],
)
def test_host_reset_chrome_browser_flag_runs_on_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_args: list[str]
) -> None:
    chrome_host = _signed_in_profile(tmp_path)
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(tmp_path))

    result = CliRunner().invoke(cli_group, ["host", "--reset-chrome-browser", *other_args])

    assert result.exit_code == 2
    assert "run it on its own" in result.output
    assert (chrome_host.profile_dir / "Local State").exists()


def test_the_saved_profile_setup_lives_under_host_and_keeps_the_rest_of_config_yaml(
    tmp_path: Path,
) -> None:
    from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup

    config = tmp_path / "config.yaml"
    config.write_text(
        "server: https://omnigent.example.com\nhost:\n  chrome_browser: host\n  name: laptop\n",
        encoding="utf-8",
    )
    setting = ChromeBrowserProfileSetup(
        setup_start_url="https://sso.example.com/start",
        setup_done_pattern="https://app.example.com/home",
        setup_done_match="prefix",
    )

    assert saved_profile_setup(config) is None
    save_profile_setup(config, setting)

    assert saved_profile_setup(config) == setting
    saved = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert saved["server"] == "https://omnigent.example.com"
    assert (saved["host"]["chrome_browser"], saved["host"]["name"]) == ("host", "laptop")
    # Matching defaults stay out, so the saved value reads like the setting's JSON.
    assert "needs_setup_match" not in saved["host"]["chrome_browser_profile_setup"]
    save_profile_setup(config, None)
    assert "chrome_browser_profile_setup" not in yaml.safe_load(config.read_text())["host"]


def test_an_invalid_saved_profile_setup_reads_as_none(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        "host:\n  chrome_browser_profile_setup:\n    setup_done_pattern: '('\n", encoding="utf-8"
    )

    assert saved_profile_setup(config) is None
    assert saved_profile_setup(tmp_path / "missing.yaml") is None


async def test_a_launch_failure_the_state_file_cant_record_still_reaches_the_switch(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The supervisor reports the first launch's failure, keeps supervising, and recovers."""
    import socket

    chrome_host = _new_host(tmp_path)
    chrome_host.prepare()
    # A directory where state.json goes: every write of it fails, for real.
    chrome_host.state_file.unlink()
    chrome_host.state_file.mkdir()
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Another program takes the port the host saved for its Chrome.
    squatter.bind(("127.0.0.1", chrome_host.port))
    squatter.listen()
    try:
        with caplog.at_level(logging.WARNING, logger="omnigent.host.chrome_browser_host"):
            await chrome_host.start()
            error = await chrome_host.first_launch_error(timeout=budget(10))
            assert error is not None and "in use by another program" in error
            await poll_until_async(
                lambda: "Could not record why Chrome didn't start" in caplog.text,
                timeout_s=budget(10),
            )
        # Still supervising: once the port and the state file are free, Chrome starts.
        squatter.close()
        chrome_host.state_file.rmdir()
        assert await chrome_host.wait_until_launched(timeout=budget(15))
        assert chrome_host.pid is not None and await _answers(chrome_host.cdp_url)
    finally:
        squatter.close()
        await chrome_host.stop()


async def test_chrome_keeps_running_when_its_start_cant_be_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host import chrome_browser_host

    real_update_state = chrome_browser_host.update_state

    def success_record_fails(path: Path, change: Any) -> ChromeBrowserState:
        if getattr(change, "__name__", "") == "launched":
            raise OSError("No space left on device")
        return real_update_state(path, change)

    monkeypatch.setattr(chrome_browser_host, "update_state", success_record_fails)
    chrome_host = _new_host(tmp_path)
    try:
        await chrome_host.start()
        assert await chrome_host.first_launch_error(timeout=budget(15)) is None
        assert chrome_host.pid is not None and await _answers(chrome_host.cdp_url)
        assert chrome_host._supervisor is not None and not chrome_host._supervisor.done()
    finally:
        await chrome_host.stop()


async def test_a_supervisor_that_stops_before_chrome_starts_is_a_failed_first_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken_supervisor(_self: ChromeBrowserHost) -> None:
        raise RuntimeError("supervisor broke")

    monkeypatch.setattr(ChromeBrowserHost, "_supervise", broken_supervisor)
    chrome_host = _new_host(tmp_path)
    try:
        await chrome_host.start()
        error = await asyncio.wait_for(chrome_host.first_launch_error(timeout=30), budget(5))
        assert error is not None and "supervisor broke" in error
    finally:
        await chrome_host.stop()
