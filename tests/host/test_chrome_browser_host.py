"""Tests for the Chrome the host launches and owns, run against a fake Chrome process."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Sequence
from pathlib import Path
from typing import Any

import click
import httpx
import psutil
import pytest
from click.testing import CliRunner

from omnigent.cli import cli as cli_group
from omnigent.cli_diagnostics import suppresses_recovery_hint
from omnigent.host.chrome_browser_host import (
    ChromeBrowserHost,
    ChromeBrowserInUseError,
    ChromeBrowserMode,
    chrome_command,
    configure_chrome_browser_host,
    reset_chrome_browser_profile,
)
from omnigent.host.daemon_lifecycle import HostDaemonRecord, write_daemon_record
from omnigent.process_logging import DATA_DIR_ENV_VAR
from omnigent.runner.chrome_browser import (
    CHROME_BROWSER_CDP_URL_ENV,
    WS_CLOSE_CHROME_BROWSER_UNREACHABLE,
    bridge_chrome_browser_to_websocket,
)
from omnigent.runner.chrome_browser_state import (
    CHROME_BROWSER_STATE_FILE_ENV,
    ChromeBrowserSetup,
    read_state,
    state_file_path,
    update_state,
)
from tests._helpers.polling import poll_until_async
from tests.runner.test_chrome_browser import _FakeViewer

_FAKE_CHROME = Path(__file__).with_name("fake_chrome.py")

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")


def _fake_chrome_command(_binary: str, **kwargs: Any) -> Sequence[str]:
    return [sys.executable, str(_FAKE_CHROME), *chrome_command("chrome", **kwargs)[1:]]


def _new_host(data_dir: Path) -> ChromeBrowserHost:
    return ChromeBrowserHost(
        data_dir,
        binary="chrome",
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
    }
    assert await _answers(host.cdp_url)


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
    first = _new_host(tmp_path)
    await first.start()
    assert await first.wait_until_launched(timeout=15)
    leftover_pid, port = first.pid, first.port
    assert leftover_pid is not None
    # The host dies without stopping its Chrome.
    supervisor = first._supervisor
    assert supervisor is not None
    supervisor.cancel()
    first._process = None

    second = _new_host(tmp_path)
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

    await host.close_session_tabs("session-a")

    assert set(read_state(host.state_file).tabs) == {"session-b"}
    async with httpx.AsyncClient(trust_env=False) as client:
        listed = (
            await client.get(f"{host.cdp_url}/json/close/{tabs['session-a'][0]}")
        ).status_code
    assert listed == 404, "session-a's tab should already be closed"
    for viewer in viewers.values():
        viewer.disconnect()
    for bridge in bridges:
        await asyncio.wait_for(bridge, timeout=5)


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
def test_turning_it_on_points_runners_at_the_host_chrome(tmp_path: Path, requested: bool) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("host:\n  chrome_browser: host\n" if not requested else "")
    environ: dict[str, str] = {}

    chrome_host = configure_chrome_browser_host(
        tmp_path, config_path=config, requested=requested, environ=environ
    )

    assert chrome_host is not None
    assert environ == chrome_host.runner_env()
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


def test_an_offline_reset_deletes_the_profile_and_keeps_the_port(tmp_path: Path) -> None:
    chrome_host = _signed_in_profile(tmp_path)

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

    with pytest.raises(ChromeBrowserInUseError, match="Stop the host first"):
        await asyncio.to_thread(reset_chrome_browser_profile, host.profile_dir.parent.parent)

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


def test_an_offline_reset_clears_state_left_without_a_profile(tmp_path: Path) -> None:
    chrome_host = _signed_in_profile(tmp_path)
    shutil.rmtree(chrome_host.profile_dir)

    assert reset_chrome_browser_profile(tmp_path) is True

    assert read_state(chrome_host.state_file).setup_completed_at is None


def test_host_reset_chrome_browser_flag_resets_and_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome_host = _signed_in_profile(tmp_path)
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


def test_host_reset_chrome_browser_flag_runs_on_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chrome_host = _signed_in_profile(tmp_path)
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(tmp_path))

    result = CliRunner().invoke(cli_group, ["host", "--reset-chrome-browser", "--chrome-browser"])

    assert result.exit_code == 2
    assert "run it on its own" in result.output
    assert (chrome_host.profile_dir / "Local State").exists()
