"""A real host daemon names the call that blocked its event loop.

A synchronous call on the host's event loop starves every coroutine on it,
including the local services runners depend on at startup. The tunnel sampler
can only measure such a stall after the loop resumes, when the blocking frame is
gone, so the delay report must carry the frame captured while it was blocked.
"""

from __future__ import annotations

import time
from pathlib import Path

import httpx
import pytest

from tests._helpers.compat import runner_executable
from tests._helpers.host import isolated_host

# Installed in the daemon process: one synchronous sleep on the event loop
# shortly after the tunnel connects, standing in for a blocking credential call.
_FAULT = """
import asyncio
import runpy
import time

import omnigent.host.connect as connect

_original = connect.HostProcess._start_owner_lookup
_fired = False


def simulated_blocking_credential_lookup():
    time.sleep(8)


def _start_owner_lookup(self, headers):
    global _fired
    if not _fired:
        _fired = True
        asyncio.get_running_loop().call_later(1.0, simulated_blocking_credential_lookup)
    return _original(self, headers)


connect.HostProcess._start_owner_lookup = _start_owner_lookup
runpy.run_module("omnigent.host._daemon_entry", run_name="__main__")
"""


def _delay_reports(log_path: Path) -> list[str]:
    return [
        line
        for line in log_path.read_text(errors="replace").splitlines()
        if "Host tunnel scheduling or send delay" in line
    ]


@pytest.mark.min_runner_version("0.27.0")
def test_host_delay_report_names_the_blocking_frame(live_server: str, tmp_path: Path) -> None:
    fault = tmp_path / "blocking_host.py"
    fault.write_text(_FAULT)
    with (
        httpx.Client(base_url=live_server, timeout=20) as client,
        isolated_host(
            tmp_path / "host",
            live_server,
            command=[runner_executable(), str(fault), "--server", live_server],
        ) as host,
    ):
        host.wait_online(client, timeout=45, poll_interval=0.1)
        deadline = time.monotonic() + 40
        while not (reports := _delay_reports(host.log_path)) and time.monotonic() < deadline:
            time.sleep(0.5)
        assert reports, host.log_path.read_text(errors="replace")[-4000:]
        assert "event loop was blocked in" in reports[0], reports
        assert "simulated_blocking_credential_lookup" in reports[0], reports
