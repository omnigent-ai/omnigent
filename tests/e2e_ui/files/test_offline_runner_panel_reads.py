"""E2E: the Files panel stops re-reading a session whose runner is offline.

Two ways the open Files panel kept asking an offline runner for its workspace,
each read answered ``503 runner_unavailable`` in production:

* **Stream reopen.** Every ``GET /v1/sessions/{id}/stream`` (re)open ends its
  snapshot with ``session.changed_files.invalidated``, and the web refetches
  Changes, the environment and the file tree about a second later. A stream that
  a proxy recycles every few minutes did that for as long as the tab stayed open.
* **Cold load.** A page load mounts the panel while the session snapshot is still
  loading, then remounts it. The environment read's runner-offline retry chain
  stayed on the unmounted instance, so it kept retrying the 503 (1, 2, 4, 8, then
  every 15 s) after liveness already said the runner and host were offline.

Each test drives the real SPA against a real server, host daemon and runner, and
counts the workspace reads the browser sends. A TCP proxy in front of the server
(the resilience lab's ``FaultProxy``) ends the session stream, standing in for the
load balancer that recycles it in production.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse, urlsplit

import httpx
import pytest
from playwright.sync_api import Page, Request, Response, expect

from tests._helpers.host import Host, isolated_host
from tests._helpers.polling import poll_until
from tests.e2e.resilience.lab.events import EventLog
from tests.e2e.resilience.lab.proxy import FaultProxy, LoopThread, client_link
from tests.e2e_ui.conftest import _register_agent_yaml, configure_mock_llm, open_right_rail

_AGENT_YAML = (
    "spec_version: 1\n"
    "name: offline-panel-reads\n"
    "prompt: You are a terse smoke-test assistant.\n"
    "executor:\n"
    "  config:\n"
    "    harness: openai-agents\n"
    "os_env:\n"
    "  type: caller_process\n"
    "  cwd: .\n"
)
_FILE_NAME = "notes.txt"
_PROMPT = "offline-panel-reads wake the runner"
_REPLY = "offline-panel-reads-reply"
_LAUNCH_LINE = re.compile(r"Launched runner (\S+) for workspace .*?\(pid=(\d+)\)")
# The web's startup grace: a session younger than this reads as "starting".
# Production's offline sessions are older, so the cold load waits it out.
_STARTING_GRACE_S = 45
# The web debounces the snapshot's invalidation 750 ms; leave room for the reads.
_AFTER_REOPEN_MS = 4_000


@dataclass
class _Reads:
    """Workspace reads and liveness answers the page saw, in arrival order."""

    session_id: str
    started: float = field(default_factory=time.monotonic)
    reads: list[tuple[float, str]] = field(default_factory=list)
    statuses: list[tuple[float, str, int]] = field(default_factory=list)
    streams: list[float] = field(default_factory=list)
    offline_at: float | None = None
    host_back_at: float | None = None

    def _kind(self, request: Request) -> str | None:
        path = urlparse(request.url).path
        prefix = f"/v1/sessions/{self.session_id}"
        if not path.startswith(prefix):
            return None
        rest = path[len(prefix) :]
        if request.method == "POST" and rest.startswith("/workspace/"):
            return "workspace"
        if request.method != "GET":
            return None
        if rest == "/stream":
            return "stream"
        return {
            "/resources/environments/default": "env",
            "/resources/environments/default/changes": "changes",
            "/resources/environments/default/filesystem": "fsroot",
        }.get(rest)

    def on_request(self, request: Request) -> None:
        kind = self._kind(request)
        if kind == "stream":
            self.streams.append(time.monotonic())
        elif kind is not None:
            self.reads.append((time.monotonic(), kind))

    def on_response(self, response: Response) -> None:
        kind = self._kind(response.request)
        if kind not in (None, "stream"):
            self.statuses.append((time.monotonic(), kind, response.status))
        if urlparse(response.url).path != "/health":
            return
        try:
            row = response.json().get("sessions", {}).get(self.session_id) or {}
        except (json.JSONDecodeError, ValueError):
            return
        if row.get("runner_online") is False and row.get("host_online") is False:
            if self.offline_at is None:
                self.offline_at = time.monotonic()
        elif row.get("host_online") is True and self.offline_at is not None:
            if self.host_back_at is None:
                self.host_back_at = time.monotonic()

    def since(self, at: float, kind: str | None = None) -> list[str]:
        """The reads sent at or after ``at``, optionally of one kind."""
        return [k for t, k in self.reads if t >= at and (kind is None or k == kind)]

    def timeline(self) -> str:
        """Every read as ``+seconds kind``, for assertion messages."""
        return ", ".join(f"+{t - self.started:.1f}s {k}" for t, k in self.reads)


def _launches(host_log: Path) -> list[tuple[str, int]]:
    """Every runner the host daemon launched, in order, as ``(runner_id, pid)``."""
    return [
        (runner_id, int(pid))
        for runner_id, pid in _LAUNCH_LINE.findall(host_log.read_text(errors="replace"))
    ]


def _runner_online(client: httpx.Client, runner_id: str) -> bool:
    response = client.get(f"/v1/runners/{runner_id}/status", timeout=5.0)
    return response.status_code == 200 and response.json().get("online") is True


def _host_online(client: httpx.Client, host_id: str) -> bool:
    rows = client.get("/v1/hosts", timeout=5.0).json().get("hosts", [])
    return any(row.get("host_id") == host_id and row.get("status") == "online" for row in rows)


@dataclass
class _Session:
    client: httpx.Client
    proxy: FaultProxy
    host: Host
    session_id: str
    created_at: float
    reads: _Reads


@contextmanager
def _offline_runner_session(
    page: Page, live_server: str, mock_llm_server_url: str, root: Path
) -> Iterator[_Session]:
    """A host-bound session whose runner was launched and then stopped, behind a proxy."""
    loop = LoopThread("offline-panel-reads")
    loop.start()
    proxy = FaultProxy(
        "browser",
        ("127.0.0.1", urlsplit(live_server).port or 80),
        loop=loop,
        events=EventLog(),
        classify=client_link,
    )
    proxy.start()
    host_env = {"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"}
    try:
        with (
            httpx.Client(base_url=live_server) as client,
            isolated_host(root / "host", live_server, env=host_env) as host,
        ):
            host.wait_online(client, timeout=45)
            agent_id = _register_agent_yaml(live_server, _AGENT_YAML)
            assert agent_id is not None
            workspace = root / "project"
            workspace.mkdir()
            (workspace / _FILE_NAME).write_text("hello\n")
            created = client.post(
                "/v1/sessions",
                json={"agent_id": agent_id, "host_id": host.host_id, "workspace": str(workspace)},
                timeout=90.0,
            )
            created.raise_for_status()
            session_id = created.json()["id"]
            created_at = time.monotonic()
            poll_until(lambda: _launches(host.log_path), timeout_s=30)
            (runner_id, _pid), *_ = _launches(host.log_path)
            poll_until(lambda: _runner_online(client, runner_id), timeout_s=45)
            # The public Stop protocol ends the runner; the host stays connected.
            client.post(
                f"/v1/sessions/{session_id}/events",
                json={"type": "stop_session", "data": {}},
                timeout=30.0,
            ).raise_for_status()
            poll_until(lambda: not _runner_online(client, runner_id), timeout_s=30)
            reads = _Reads(session_id)
            page.on("request", reads.on_request)
            page.on("response", reads.on_response)
            yield _Session(client, proxy, host, session_id, created_at, reads)
    finally:
        proxy.stop()
        loop.stop()


def _end_stream(page: Page, session: _Session) -> None:
    """End the session stream at the proxy and wait for the page to reopen it."""
    opened = len(session.reads.streams)
    # Keep-alive connections are tagged by their first request, so the stream
    # can ride a ``client.http`` one; end every non-WebSocket client connection.
    assert session.proxy.close({"client.http", "client.sse"}) > 0
    deadline = time.monotonic() + 15
    while len(session.reads.streams) == opened:
        assert time.monotonic() < deadline, "the page never reopened the session stream"
        page.wait_for_timeout(100)


@pytest.mark.timeout(300)
def test_stream_reopen_skips_offline_runner_files_reads(
    page: Page, live_server: str, mock_llm_server_url: str, tmp_path: Path
) -> None:
    """Reopening the stream doesn't re-read the Files panel until a runner is back."""
    with _offline_runner_session(page, live_server, mock_llm_server_url, tmp_path) as session:
        page.goto(f"{session.proxy.url}/c/{session.session_id}")
        open_right_rail(page)
        rail = page.get_by_role("complementary", name="Workspace")
        # The runner is offline but its host is up, so the host serves the tree.
        expect(
            rail.get_by_role("button", name=re.compile(re.escape(_FILE_NAME))).first
        ).to_be_visible(timeout=30_000)
        page.wait_for_timeout(_AFTER_REOPEN_MS)

        reopened_at = time.monotonic()
        for _ in range(3):
            _end_stream(page, session)
            page.wait_for_timeout(_AFTER_REOPEN_MS)
        assert session.reads.since(reopened_at) == [], (
            "three stream reopens re-read the offline runner's Files panel: "
            f"{session.reads.timeline()}"
        )
        expect(
            rail.get_by_role("button", name=re.compile(re.escape(_FILE_NAME))).first
        ).to_be_visible()

        # A message brings the runner back; its turn's end refetches the panel once.
        configure_mock_llm(mock_llm_server_url, [{"text": _REPLY}], match=_PROMPT)
        woke_at = time.monotonic()
        session.client.post(
            f"/v1/sessions/{session.session_id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": _PROMPT}]},
            },
            timeout=90.0,
        ).raise_for_status()
        expect(page.get_by_text(_REPLY).first).to_be_visible(timeout=90_000)
        deadline = time.monotonic() + 30
        while not session.reads.since(woke_at, "changes"):
            assert time.monotonic() < deadline, (
                f"the panel never refetched once the runner was back: {session.reads.timeline()}"
            )
            page.wait_for_timeout(200)
        page.wait_for_timeout(_AFTER_REOPEN_MS)
        # One refetch burst (the turn end), not a read per reopen or a retry ladder.
        burst = [t for t, _kind in session.reads.reads if t >= woke_at]
        assert burst[-1] - burst[0] < 2.0, session.reads.timeline()


@pytest.mark.timeout(300)
def test_cold_load_stops_env_retries_once_runner_known_offline(
    page: Page, live_server: str, mock_llm_server_url: str, tmp_path: Path
) -> None:
    """A page load stops re-reading the environment once liveness says nobody can serve it."""
    with _offline_runner_session(page, live_server, mock_llm_server_url, tmp_path) as session:
        host_id = session.host.host_id
        session.host.proc.terminate()
        session.host.proc.wait(timeout=30)
        poll_until(lambda: not _host_online(session.client, host_id), timeout_s=30)
        # Older than the startup grace, as an offline session in production is.
        wait_ms = (session.created_at + _STARTING_GRACE_S + 2 - time.monotonic()) * 1000
        if wait_ms > 0:
            page.wait_for_timeout(wait_ms)

        page.goto(f"{session.proxy.url}/c/{session.session_id}")
        deadline = time.monotonic() + 30
        while session.reads.offline_at is None:
            assert time.monotonic() < deadline, "liveness never reported runner and host offline"
            page.wait_for_timeout(100)
        settled = session.reads.offline_at + 0.5
        # Watch long enough for main's retry ladder (1, 2, 4, 8 s) to show itself.
        window_end = time.monotonic() + 20
        while time.monotonic() < window_end:
            assert session.reads.since(settled, "env") == [], (
                "the environment kept being read after liveness said runner and host were "
                f"offline: {session.reads.timeline()}"
            )
            page.wait_for_timeout(250)
        assert len(session.reads.since(0, "env")) <= 1, session.reads.timeline()
        open_right_rail(page)
        rail = page.get_by_role("complementary", name="Workspace")
        expect(rail.get_by_text("Agent is asleep")).to_be_visible(timeout=10_000)

        # The host comes back: the panel reads the environment once and lists the files.
        with isolated_host(
            tmp_path / "host-again",
            live_server,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            host_id=host_id,
        ) as host:
            host.wait_online(session.client, timeout=45)
            back = time.monotonic()
            expect(
                rail.get_by_role("button", name=re.compile(re.escape(_FILE_NAME))).first
            ).to_be_visible(timeout=30_000)
            page.wait_for_timeout(_AFTER_REOPEN_MS)
            assert session.reads.since(back, "env") == ["env"], session.reads.timeline()
