"""E2E: a ticket write costs the same whether or not person comments are waiting.

Every ticket write wakes the Factory notification pass. A person's comment that no
agent can take yet (no router or Lead session, no mentioned or assigned role, no
linked session) stays pending for a day. If every write-woken pass plans each such
comment again, with its ticket, role, link and first-event reads on executor
threads, each write costs CPU in proportion to the comments waiting on the board,
and those threads take the GIL from the event loop.

This boots a real ``omnigent server`` on SQLite with the factory on and opts a
project in. It measures the server's non-loop CPU (all threads but the main one,
which runs the event loop) across four windows of the same length: idle, ticket
writes at 2 per second, idle again after people leave comments that nobody can
take, and the same writes again. The marginal CPU per write with the comments
waiting must stay close to the marginal CPU per write without them. A loop canary
(``GET /health`` every 50 ms) reports user-visible latency in each window.

The second test checks delivery is still prompt: while unrelated writes keep coming,
a waiting comment is delivered within seconds once a session is linked to its
ticket.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.factory.ticket_store import (
    EVENT_KINDS,
    NOTIFICATION_AWAITING_WORKER,
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
)
from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import isolated_local_server

pytestmark = [
    pytest.mark.min_server_version("0.27.0"),
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc thread CPU"),
]

WRITE_RATE = 2.0
WINDOW_SECONDS = 15.0
WAITING_COMMENTS = 96
COMMENT_TICKETS = 8
WRITER_TICKETS = 4
SETTLE_SECONDS = 8.0
# The waiting comments may add at most this much non-loop CPU to each write, beyond
# twice the marginal cost of a write on the same server without them.
EXTRA_MS_PER_WRITE = 25.0
# A pass offers the comment to the new session within this long...
OFFER_SECONDS = 10.0
# ...and the turn reaches the session (saved, so the session will see it) within this long.
DELIVERY_SECONDS = 120.0

_PROBE_ENV = "FACTORY_WRITE_COST_PROBE"

# Test-owned: records the server's pid and counts notification plans, on every branch.
_BOOTSTRAP = r"""
import json as _json
import os as _os
import sys as _sys
import threading as _threading
import time as _time

_path = _os.environ["FACTORY_WRITE_COST_PROBE"]
_counts = {"pid": _os.getpid(), "plans": 0}


def _patch():
    while not hasattr(_sys.modules.get("omnigent.factory.notifications"), "FactoryNotifications"):
        _time.sleep(0.01)
    cls = _sys.modules["omnigent.factory.notifications"].FactoryNotifications
    plan = cls._plan

    def _counted(self, *args, **kwargs):
        _counts["plans"] += 1
        return plan(self, *args, **kwargs)

    cls._plan = _counted


def _dump():
    while True:
        with open(_path + ".tmp", "w") as out:
            _json.dump(_counts, out)
        _os.replace(_path + ".tmp", _path)
        _time.sleep(0.1)


_threading.Thread(target=_patch, name="test-write-cost-patch", daemon=True).start()
_threading.Thread(target=_dump, name="test-write-cost-dump", daemon=True).start()

from omnigent.cli import main

main()
"""


def _ok(response: httpx.Response) -> Any:
    assert response.status_code in (200, 201, 202), (response.request.url, response.text)
    return response.json()


def _probe(path: Path) -> dict[str, int]:
    deadline = time.monotonic() + 60
    while True:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            assert time.monotonic() < deadline, "server probe never answered"
            time.sleep(0.05)


def _cpu_ms(pid: int) -> tuple[float, float]:
    """The process's total CPU and its main (event-loop) thread's CPU, in ms."""
    tick = os.sysconf("SC_CLK_TCK")

    def read(stat: str) -> float:
        fields = Path(stat).read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) * 1000 / tick

    return read(f"/proc/{pid}/stat"), read(f"/proc/{pid}/task/{pid}/stat")


class _Canary:
    """Times ``GET /health`` every 50 ms, the latency any request sees."""

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url
        self._samples: list[tuple[float, float]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        with httpx.Client(base_url=self._base_url, timeout=30, trust_env=False) as client:
            while not self._stop.is_set():
                started = time.monotonic()
                client.get("/health")
                self._samples.append((started, (time.monotonic() - started) * 1000))
                self._stop.wait(0.05)

    def __enter__(self) -> _Canary:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop.set()
        self._thread.join()

    def window(self, start: float, end: float) -> dict[str, float]:
        latencies = sorted(ms for at, ms in self._samples if start <= at < end)
        if not latencies:
            return {"p50": 0.0, "p99": 0.0, "max": 0.0}
        pick = lambda q: latencies[min(len(latencies) - 1, int(q * len(latencies)))]  # noqa: E731
        return {"p50": pick(0.5), "p99": pick(0.99), "max": latencies[-1]}


class _Window:
    def __init__(self, name: str, pid: int, probe: Path, canary: _Canary) -> None:
        self.name, self._pid, self._probe, self._canary = name, pid, probe, canary
        self.writes = 0

    @contextmanager
    def measure(self) -> Iterator[_Window]:
        plans0 = _probe(self._probe)["plans"]
        total0, loop0 = _cpu_ms(self._pid)
        start = time.monotonic()
        yield self
        elapsed = time.monotonic() - start
        total1, loop1 = _cpu_ms(self._pid)
        self.seconds = elapsed
        self.loop_ms_s = (loop1 - loop0) / elapsed
        self.non_loop_ms_s = ((total1 - total0) - (loop1 - loop0)) / elapsed
        self.plans = _probe(self._probe)["plans"] - plans0
        self.canary = self._canary.window(start, start + elapsed)

    def report(self) -> dict[str, Any]:
        return {
            "label": "factory_write_cost",
            "window": self.name,
            "seconds": round(self.seconds, 1),
            "writes": self.writes,
            "non_loop_ms_s": round(self.non_loop_ms_s, 1),
            "loop_ms_s": round(self.loop_ms_s, 1),
            "plans": self.plans,
            "canary_ms": {key: round(value, 1) for key, value in self.canary.items()},
        }


def _agent_yaml(path: Path) -> Path:
    path.write_text(
        yaml.safe_dump(
            {
                "name": "write-cost-agent",
                "prompt": "You are a terse test assistant.",
                "executor": {
                    "harness": "openai-agents",
                    "model": "write-cost-model",
                    "profile": "",
                    "auth": {
                        "type": "api_key",
                        "api_key": "unused-key",
                        "base_url": "http://127.0.0.1:9/v1",
                    },
                },
            }
        )
    )
    return path


def _project(client: httpx.Client, host: Host, workspace: Path) -> str:
    project = _ok(
        client.post(
            "/v1/projects",
            json={
                "name": "Waiting comments",
                "factory_enabled": True,
                "config": {"host_id": host.host_id, "workspace": str(workspace)},
            },
        )
    )
    _ok(client.put(f"/v1/projects/{project['id']}/factory", json={"enabled": True}))
    return project["id"]


def _tickets(client: httpx.Client, project_id: str, prefix: str, count: int) -> list[str]:
    path = f"/v1/projects/{project_id}/tickets"
    return [
        _ok(client.post(path, json={"title": f"{prefix} {index}"}))["id"] for index in range(count)
    ]


def _write(client: httpx.Client, project_id: str, ticket_id: str, index: int) -> None:
    _ok(
        client.patch(
            f"/v1/projects/{project_id}/tickets/{ticket_id}",
            json={"add_labels": [{"key": "pass", "value": str(index)}]},
        )
    )


def _writes(
    client: httpx.Client, project_id: str, ticket_ids: list[str], seconds: float, first: int = 0
) -> int:
    """Edit labels at :data:`WRITE_RATE` for *seconds*; how many writes were made."""
    interval = 1 / WRITE_RATE
    start = time.monotonic()
    count = 0
    while (due := start + count * interval) < start + seconds:
        time.sleep(max(0.0, due - time.monotonic()))
        _write(client, project_id, ticket_ids[count % len(ticket_ids)], first + count)
        count += 1
    time.sleep(max(0.0, start + seconds - time.monotonic()))
    return count


def _comment(client: httpx.Client, project_id: str, ticket_id: str, text: str) -> str:
    return _ok(
        client.post(f"/v1/projects/{project_id}/tickets/{ticket_id}/comments", json={"text": text})
    )["comment"]["id"]


def _states(database: Path) -> dict[str, int]:
    """Each comment's notification state, read from the server's database."""
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True, timeout=30)) as db:
        rows = db.execute(
            "SELECT lower(hex(id)), notification_state FROM project_ticket_events WHERE kind = ?",
            (EVENT_KINDS["comment"],),
        ).fetchall()
    return dict(rows)


def _waiting(database: Path, comment_id: str) -> bool:
    """Whether no pass has offered the comment to anyone yet."""
    return _states(database)[comment_id] == NOTIFICATION_PENDING


def _delivered(database: Path, comment_id: str) -> bool:
    return _states(database)[comment_id] in (NOTIFICATION_QUEUED, NOTIFICATION_AWAITING_WORKER)


@contextmanager
def _server(tmp_path: Path) -> Iterator[tuple[httpx.Client, Host, Path, Path]]:
    """The server, its host, a workspace and the probe file; its database is
    ``tmp_path / "server" / "chat.db"``."""
    probe = tmp_path / "probe.json"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_BOOTSTRAP,
            env={_PROBE_ENV: str(probe), "OMNIGENT_FEATURES": "factory"},
            extra_args=["--agent", str(_agent_yaml(tmp_path / "agent.yaml"))],
        ) as base_url,
        isolated_host(tmp_path / "host", base_url) as host,
        httpx.Client(base_url=base_url, timeout=60, trust_env=False) as client,
    ):
        host.wait_online(client, timeout=180)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        yield client, host, workspace, probe


def test_ticket_write_cost_does_not_grow_with_waiting_person_comments(tmp_path: Path) -> None:
    with _server(tmp_path) as (client, host, workspace, probe):
        pid = _probe(probe)["pid"]
        project_id = _project(client, host, workspace)
        writers = _tickets(client, project_id, "Writer", WRITER_TICKETS)
        commented = _tickets(client, project_id, "Waiting", COMMENT_TICKETS)
        time.sleep(SETTLE_SECONDS)
        with _Canary(str(client.base_url)) as canary:
            windows = [_Window(name, pid, probe, canary) for name in ("idle", "writes")]
            with windows[0].measure():
                time.sleep(WINDOW_SECONDS)
            with windows[1].measure() as window:
                window.writes = _writes(client, project_id, writers, WINDOW_SECONDS)
            comment_ids = [
                _comment(
                    client,
                    project_id,
                    commented[index % COMMENT_TICKETS],
                    f"Person note {index}: can someone look at this?",
                )
                for index in range(WAITING_COMMENTS)
            ]
            time.sleep(SETTLE_SECONDS)
            waiting = [
                _Window(name, pid, probe, canary) for name in ("idle_waiting", "writes_waiting")
            ]
            with waiting[0].measure():
                time.sleep(WINDOW_SECONDS)
            with waiting[1].measure() as window:
                window.writes = _writes(
                    client, project_id, writers, WINDOW_SECONDS, first=windows[1].writes
                )
            windows += waiting
        states = _states(tmp_path / "server" / "chat.db")

    for window in windows:
        print(json.dumps(window.report()))
    # Nobody could take the comments, so they all still wait.
    assert all(states[comment_id] == NOTIFICATION_PENDING for comment_id in comment_ids)
    base = (windows[1].non_loop_ms_s - windows[0].non_loop_ms_s) / WRITE_RATE
    loaded = (windows[3].non_loop_ms_s - windows[2].non_loop_ms_s) / WRITE_RATE
    budget = 2 * max(base, 0.0) + EXTRA_MS_PER_WRITE
    print(
        json.dumps(
            {
                "label": "factory_write_cost_summary",
                "waiting_comments": WAITING_COMMENTS,
                "non_loop_ms_per_write": round(base, 1),
                "non_loop_ms_per_write_waiting": round(loaded, 1),
                "budget_ms_per_write": round(budget, 1),
                "plans_per_write_waiting": round(windows[3].plans / max(windows[3].writes, 1), 1),
            }
        )
    )
    assert loaded <= budget, (
        f"with {WAITING_COMMENTS} person comments waiting for a recipient, each ticket write "
        f"costs {loaded:.0f} ms of non-loop CPU against {base:.0f} ms without them (budget "
        f"{budget:.0f} ms): write-woken notification passes plan every waiting comment again"
    )


def test_waiting_comment_is_delivered_promptly_once_its_ticket_has_a_session(
    tmp_path: Path,
) -> None:
    with _server(tmp_path) as (client, host, workspace, _probe_path):
        project_id = _project(client, host, workspace)
        writers = _tickets(client, project_id, "Writer", WRITER_TICKETS)
        waiting_ticket, *others = _tickets(client, project_id, "Waiting", 3)
        time.sleep(SETTLE_SECONDS)
        comment_id = _comment(client, project_id, waiting_ticket, "Can someone take this one?")
        other_ids = [_comment(client, project_id, ticket, "Anyone?") for ticket in others]
        agent_id = next(
            agent["id"]
            for agent in _ok(client.get("/v1/agents"))["data"]
            if agent["name"] == "write-cost-agent"
        )
        session_id = _ok(
            client.post(
                "/v1/sessions",
                json={
                    "agent_id": agent_id,
                    "project_id": project_id,
                    "host_id": host.host_id,
                    "workspace": str(workspace),
                    "title": "Worker",
                },
            )
        )["id"]
        # A worker session that has run a turn, so its runner can take a delivered one. The
        # model endpoint is unreachable, so the turn ends failed; the runner stays online.
        _ok(
            client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                },
            )
        )
        deadline = time.monotonic() + 120
        while (session := _ok(client.get(f"/v1/sessions/{session_id}")))["status"] not in (
            "idle",
            "failed",
        ) or not session.get("runner_online"):
            assert time.monotonic() < deadline, f"the worker session never settled: {session}"
            time.sleep(0.5)
        # Several write-woken passes find no recipient for the comment.
        written = _writes(client, project_id, writers, 4.0)
        database = tmp_path / "server" / "chat.db"
        assert _waiting(database, comment_id)

        stop = threading.Event()

        def keep_writing() -> None:
            with httpx.Client(base_url=client.base_url, timeout=60, trust_env=False) as writer:
                index = written
                while not stop.wait(1 / WRITE_RATE):
                    _write(writer, project_id, writers[index % len(writers)], index)
                    index += 1

        background = threading.Thread(target=keep_writing, daemon=True)
        background.start()
        try:
            _ok(
                client.put(
                    f"/v1/projects/{project_id}/tickets/{waiting_ticket}/sessions/{session_id}",
                    json={"involvement": "worker"},
                )
            )
            linked = time.monotonic()
            while _waiting(database, comment_id):
                assert time.monotonic() - linked < OFFER_SECONDS, (
                    f"no pass offered the comment to anyone {OFFER_SECONDS:.0f} s after its "
                    "ticket got a session"
                )
                time.sleep(0.1)
            offered_after = time.monotonic() - linked
            while not _delivered(database, comment_id):
                assert time.monotonic() - linked < DELIVERY_SECONDS, (
                    f"the comment hadn't reached the session {DELIVERY_SECONDS:.0f} s after its "
                    f"ticket got it (state {_states(database)[comment_id]})"
                )
                time.sleep(0.2)
            delivered_after = time.monotonic() - linked
        finally:
            stop.set()
            background.join()
        items = _ok(client.get(f"/v1/sessions/{session_id}/items", params={"limit": 50}))
        states = _states(database)

    print(
        json.dumps(
            {
                "label": "factory_waiting_comment_delivery",
                "offered_s": round(offered_after, 2),
                "delivered_s": round(delivered_after, 2),
            }
        )
    )
    assert "Can someone take this one?" in json.dumps(items)
    # Comments on tickets that still have no session keep waiting.
    assert all(states[other] == NOTIFICATION_PENDING for other in other_ids)
