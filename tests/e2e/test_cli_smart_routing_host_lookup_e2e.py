"""E2E: ``omnigent claude --smart-routing`` reads its own host by id, not the whole host list.

Before it creates the routed session, the CLI checks that the server knows this machine's
host. It used to answer that by downloading ``GET /v1/hosts`` and scanning it. That list
has every host the user ever registered, online or not, and some users have tens of
thousands of rows (1-16 MB, about a second per call). ``GET /v1/hosts/{host_id}`` answers
the same question with one row.

A real server of its own, seeded with many host rows for the same user, and the real CLI.
The server has no routing model, so each launch stops at the preflight with "Smart Routing
is not enabled" before any harness starts. The first launch spawns the host daemon; the
second finds that host registered. The server's access log must show the CLI reading the
host by id (``200`` once it is registered) and never the full list.

Run::

    uv run --no-sync pytest tests/e2e/test_cli_smart_routing_host_lookup_e2e.py -v
"""

from __future__ import annotations

import re
import subprocess
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from omnigent.stores.host_store import HostStore
from tests._helpers.live_server import isolated_local_server, isolated_process_env

#: Host rows seeded for the CLI's user besides its own machine.
_SEEDED_HOSTS = 500
_CLI = ("-c", "from omnigent.cli import main\n\nmain()\n")
_NOT_ENABLED = "Smart Routing is not enabled"
#: One uvicorn access line: the request line, the status, and the client's user agent.
_ACCESS = re.compile(
    r'"(?P<method>[A-Z]+) (?P<path>\S+) HTTP/1\.1" (?P<status>\d{3}) .*ua="(?P<ua>[^"]*)"'
)


@dataclass(frozen=True)
class _Rig:
    server_url: str
    server_root: Path
    cli_env: dict[str, str]
    cwd: Path


@pytest.fixture
def rig(tmp_path: Path) -> Iterator[_Rig]:
    """A server whose user already has many hosts, and an isolated CLI home."""
    server_root = tmp_path / "server"
    with isolated_local_server(server_root) as server_url:
        store = HostStore(f"sqlite:///{server_root / 'chat.db'}")
        for index in range(_SEEDED_HOSTS):
            store.upsert_on_connect(uuid.uuid4().hex, f"seeded-{index:04d}", "local")
        cli_home = tmp_path / "cli-home"
        cli_home.mkdir()
        cwd = tmp_path / "workspace"
        cwd.mkdir()
        rig = _Rig(
            server_url=server_url,
            server_root=server_root,
            cli_env=isolated_process_env(cli_home, {}, None),
            cwd=cwd,
        )
        try:
            yield rig
        finally:
            subprocess.run(
                [sys.executable, *_CLI, "host", "stop", "--all"],
                env=rig.cli_env,
                cwd=cwd,
                capture_output=True,
                timeout=60,
                check=False,
            )


def _launch_with_smart_routing(rig: _Rig) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *_CLI, "claude", "--smart-routing", "--server", rig.server_url],
        env=rig.cli_env,
        cwd=rig.cwd,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=180,
        check=False,
    )


def _cli_requests(rig: _Rig) -> list[tuple[str, str, int]]:
    """``(method, path, status)`` of every request the CLI made, from the server's access log."""
    logs = sorted(
        (rig.server_root / "server-home" / ".omnigent" / "logs" / "server").glob("*.log")
    )
    assert logs, "the server wrote no log file"
    requests: list[tuple[str, str, int]] = []
    for log in logs:
        for line in log.read_text(errors="replace").splitlines():
            match = _ACCESS.search(line)
            if match and match["ua"].startswith("omnigent-cli/"):
                requests.append((match["method"], match["path"], int(match["status"])))
    return requests


def _cli_host_id(rig: _Rig) -> str:
    """The one host that is not seeded: the CLI's own machine, registered by its daemon."""
    with httpx.Client(base_url=rig.server_url, trust_env=False, timeout=60.0) as client:
        hosts = client.get("/v1/hosts").json()["hosts"]
    own = [host["host_id"] for host in hosts if not host["name"].startswith("seeded-")]
    assert len(own) == 1, f"expected exactly the CLI's own host besides the seeded ones: {own}"
    return own[0]


def test_smart_routing_launch_reads_its_host_by_id_not_the_host_list(rig: _Rig) -> None:
    first = _launch_with_smart_routing(rig)
    assert first.returncode != 0 and _NOT_ENABLED in first.stderr, first.stderr
    second = _launch_with_smart_routing(rig)
    assert second.returncode != 0 and _NOT_ENABLED in second.stderr, second.stderr

    host_id = _cli_host_id(rig)
    host_reads = [
        (method, path, status)
        for method, path, status in _cli_requests(rig)
        if method == "GET" and path.startswith("/v1/hosts") and not path.endswith("/tunnel")
    ]
    list_reads = [read for read in host_reads if read[1] == "/v1/hosts"]
    assert not list_reads, f"the CLI downloaded the whole host list: {host_reads}"
    assert ("GET", f"/v1/hosts/{host_id}", 200) in host_reads, (
        f"the second launch should find its registered host by id: {host_reads}"
    )
