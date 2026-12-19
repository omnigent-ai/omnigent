"""E2E: an open native chat on an offline host stops asking that host for its models.

Until a Claude Code session's runner reports its own model list, the composer falls
back to the host's list (``GET /v1/hosts/{id}/harnesses/claude-native/model-options``).
While the host is offline the server answers that with 409 straight away, so the
browser must not keep asking. It used to poll every 15 s and retry each 409 six
times, about 12 requests a minute for as long as the tab stayed open.

The test drives the real product: a real server, a real host daemon, and the built
web UI. It creates a Claude Code session on the host, stops the host, then opens the
chat. While the host is offline the tab may send at most one request for the
host's models. When the same host reconnects, the tab asks again without a reload.
"""

from __future__ import annotations

import os
import stat
import time
import uuid
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, Response

from tests._helpers.host import isolated_host
from tests._helpers.polling import poll_until

# Main's 15 s poll plus six retries sends 7 requests in its first 22 s and keeps going.
_OFFLINE_WINDOW_S = 45
# A reconnect reaches the tab through the hosts_changed push, within seconds.
_RECONNECT_TIMEOUT_S = 60


# Stands in for the Claude Code CLI: enough for the host to offer the harness, with no
# model calls and no network. A session launch just idles.
_STUB_CLAUDE = """#!/bin/sh
case "$1" in
  --version|-v) echo "2.1.200 (Claude Code)"; exit 0;;
  auth) echo '{"loggedIn": true, "authMethod": "e2e-stub"}'; exit 0;;
esac
for arg in "$@"; do
  if [ "$arg" = "-p" ] || [ "$arg" = "--print" ]; then exit 1; fi
done
exec sleep 600
"""


def _host_env(tmp_path: Path) -> dict[str, str]:
    """Host environment whose ``claude`` is the stub."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    claude = bin_dir / "claude"
    claude.write_text(_STUB_CLAUDE)
    claude.chmod(claude.stat().st_mode | stat.S_IXUSR)
    return {"PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"}


def _host_status(client: httpx.Client, host_id: str) -> str | None:
    """The server's status for *host_id*, or ``None`` when it isn't listed."""
    response = client.get("/v1/hosts", timeout=5.0)
    response.raise_for_status()
    for row in response.json().get("hosts", []):
        if row.get("host_id") == host_id:
            return row.get("status")
    return None


def _claude_agent_id(client: httpx.Client) -> str:
    """The id of the packaged Claude Code agent the new-chat picker offers."""
    response = client.get("/v1/agents", params={"limit": 100}, timeout=30.0)
    response.raise_for_status()
    agent = next((a for a in response.json()["data"] if a["name"] == "claude-native-ui"), None)
    assert agent is not None, "the claude-native-ui built-in is seeded at server startup"
    return agent["id"]


def _wait(page: Page, seconds: float) -> None:
    """Let the page run for *seconds*; Playwright handlers keep firing meanwhile."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        page.wait_for_timeout(500)


@pytest.mark.timeout(300)
def test_offline_host_chat_stops_asking_for_host_models(
    page: Page, live_server: str, tmp_path: Path
) -> None:
    """At most one model-list request while the host is offline; one more when it's back."""
    host_id = uuid.uuid4().hex
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    with httpx.Client(base_url=live_server, timeout=30.0) as client:
        with isolated_host(
            tmp_path / "host", live_server, env=_host_env(tmp_path), host_id=host_id
        ) as host:
            host.wait_online(client, timeout=60)
            created = client.post(
                "/v1/sessions",
                json={
                    "agent_id": _claude_agent_id(client),
                    "host_id": host_id,
                    "workspace": str(workspace),
                },
                timeout=120.0,
            )
            created.raise_for_status()
            session_id = created.json()["id"]
        # Leaving the block stops the host daemon.
        poll_until(lambda: _host_status(client, host_id) == "offline", timeout_s=30)

        seen: list[tuple[float, int]] = []

        def _record(response: Response) -> None:
            if f"/v1/hosts/{host_id}/harnesses/" in response.url and "/model-options" in (
                response.url
            ):
                seen.append((time.monotonic(), response.status))

        page.on("response", _record)
        opened = time.monotonic()
        with page.expect_response(
            lambda r: f"/v1/sessions/{session_id}" in r.url and r.ok, timeout=30_000
        ):
            page.goto(f"{live_server}/c/{session_id}")
        _wait(page, _OFFLINE_WINDOW_S)

        offline = [(round(t - opened, 1), status) for t, status in seen]
        assert len(offline) <= 1, (
            f"{len(offline)} model-options requests in {_OFFLINE_WINDOW_S} s while the host "
            f"was offline (seconds after open, status): {offline}"
        )

        # Snapshot before the restart: the tab can ask again as soon as the push lands,
        # which may be before wait_online returns.
        before = len(seen)
        restarted = time.monotonic()
        with isolated_host(
            tmp_path / "host-again", live_server, env=_host_env(tmp_path), host_id=host_id
        ) as again:
            again.wait_online(client, timeout=60)
            deadline = time.monotonic() + _RECONNECT_TIMEOUT_S
            while time.monotonic() < deadline and len(seen) <= before:
                page.wait_for_timeout(500)
            after = [(round(t - restarted, 1), status) for t, status in seen[before:]]
            assert after, (
                f"no model-options request within {_RECONNECT_TIMEOUT_S} s of the host "
                "reconnecting"
            )
