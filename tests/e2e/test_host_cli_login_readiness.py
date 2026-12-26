"""A real host probes each harness CLI once per readiness refresh and sees a new login.

``cursor-native`` and ``native-cursor`` name the same ``cursor-agent`` CLI. A
signed-out CLI is re-probed on every full refresh, so probing it once per
spelling doubled the idle host's subprocess CPU::

    .venv/bin/python -m pytest tests/e2e/test_host_cli_login_readiness.py -v
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import httpx
import pytest

from omnigent.host.connect import HARNESS_READINESS_FULL_REFRESH_INTERVAL_S
from tests._helpers.host import Host, isolated_host
from tests._helpers.polling import poll_until

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the fake CLI is a POSIX shell script"
)

# Reports a supported version, and a login once the flag file exists.
_FAKE_CURSOR_AGENT = """#!/bin/sh
echo "$(date +%s) $*" >> "{calls}"
case "$1" in
  --version) echo "2026.06.02-e2e" ;;
  status) if [ -e "{logged_in}" ]; then echo '{{"isAuthenticated": true}}';
          else echo '{{"isAuthenticated": false}}'; fi ;;
esac
"""
# Probes closer together than this belong to the same readiness refresh.
_REFRESH_GAP_S = 10.0
# A login made between refreshes shows up on the next full refresh.
_LOGIN_VISIBLE_WITHIN_S = HARNESS_READINESS_FULL_REFRESH_INTERVAL_S + 15.0


def _status_probe_times(calls: Path) -> list[float]:
    """Return when the fake CLI answered ``status``, in seconds since the epoch."""
    if not calls.exists():
        return []
    return [
        float(line.split()[0]) for line in calls.read_text().splitlines() if " status " in line
    ]


def _cursor_readiness(host: Host, client: httpx.Client) -> object:
    """Return the host's advertised ``cursor-native`` readiness."""
    return host.wait_online(client, timeout=10)["configured_harnesses"].get("cursor-native")


@pytest.mark.timeout(300)
def test_host_probes_cursor_login_once_per_refresh_and_sees_a_new_login(
    live_server: str,
    http_client: httpx.Client,
    tmp_path: Path,
) -> None:
    """Both cursor spellings share one status probe; a later login turns them ready."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "cursor-agent-calls.log"
    logged_in = tmp_path / "cursor-logged-in"
    cursor_agent = fake_bin / "cursor-agent"
    cursor_agent.write_text(_FAKE_CURSOR_AGENT.format(calls=calls, logged_in=logged_in))
    cursor_agent.chmod(0o755)

    with isolated_host(
        tmp_path / "host",
        live_server,
        env={"PATH": f"{fake_bin}:{Path(sys.executable).parent}:/usr/bin:/bin"},
        ready=lambda host: host.wait_online(http_client, timeout=90),
    ) as host:
        assert _cursor_readiness(host, http_client) == "needs-auth"
        first_probe = _status_probe_times(calls)[0]
        # Wait for the first periodic refresh after the startup probe.
        poll_until(
            lambda: _status_probe_times(calls)[-1] - first_probe > _REFRESH_GAP_S,
            timeout_s=HARNESS_READINESS_FULL_REFRESH_INTERVAL_S + 30,
        )

        logged_in.touch()
        login_at = time.monotonic()
        poll_until(
            lambda: _cursor_readiness(host, http_client) is True,
            timeout_s=_LOGIN_VISIBLE_WITHIN_S,
        )
        visible_after = time.monotonic() - login_at
        readiness = host.wait_online(http_client, timeout=10)["configured_harnesses"]

    assert readiness["native-cursor"] is True
    assert visible_after < _LOGIN_VISIBLE_WITHIN_S
    probe_times = _status_probe_times(calls)
    refreshes = [[probe_times[0]]]
    for probe_time in probe_times[1:]:
        if probe_time - refreshes[-1][-1] > _REFRESH_GAP_S:
            refreshes.append([])
        refreshes[-1].append(probe_time)
    assert len(refreshes) >= 3, calls.read_text()
    assert [len(refresh) for refresh in refreshes] == [1] * len(refreshes), calls.read_text()
