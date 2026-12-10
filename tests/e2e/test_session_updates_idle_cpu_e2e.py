"""E2E: idle sidebar sockets must not re-read every watched session on every tick.

Each web tab keeps one ``WS /v1/sessions/updates`` socket that watches the
sessions its sidebar shows. Every few seconds the server re-checks those rows,
so a change made anywhere, including on another replica, reaches the sidebar
within one interval. When that re-check re-reads every watched row in full,
separately for every socket, an idle tab costs the server a full session-list
read every interval even when nothing changed, and a user with three tabs pays
it three times.

Both tests run a real server on SQLite and talk to it through raw sockets that
speak the web client's protocol (``watch`` in, ``snapshot`` / ``changed`` /
``removed`` / ``heartbeat`` out).

* ``test_idle_watchers_cost_far_less_than_full_rereads`` seeds 45 sessions,
  then lets one user's three sockets watch them while idle. The server's extra
  CPU over a no-socket control (``/proc`` user+system time of the server and
  any children) is expressed in units of one full watched read, measured on the
  same server through the snapshot each ``watch`` frame triggers. That keeps
  the budget independent of machine speed. A single-socket leg is reported too.
* ``test_watched_rows_stay_fresh_and_quiet`` checks what the sidebar sees: no
  frames while idle, exactly one ``changed`` frame within one interval for a
  title change and a status change, nothing for a usage-only write, the same
  for writes made through a second replica on the same database, and
  ``changed`` items equal to a fresh snapshot of the same rows.

Run: uv run --no-sync pytest tests/e2e/test_session_updates_idle_cpu_e2e.py -v -s
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from websockets.sync.client import ClientConnection, connect

from tests._helpers.live_server import isolated_local_server
from tests._helpers.session import post_session_bundle

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="reads /proc/<pid>/stat for per-process CPU accounting",
)

_REPO = Path(__file__).resolve().parents[2]
# Records the server's pid before the CLI starts, so the test can read its CPU.
_PID_BOOTSTRAP = """
import os
import pathlib

pathlib.Path(os.environ["E2E_SERVER_PID_FILE"]).write_text(str(os.getpid()))

from omnigent.cli import main

main()
"""
_AGENT_YAML = """\
name: idle_sidebar
prompt: You are a friendly assistant.

executor:
  model: gpt-4o-mini
  harness: openai-agents
"""
# The sidebar's visible rows, and one user's open tabs.
_WATCHED = 45
_SOCKETS = 3
# The server re-checks watched rows on this cadence; changes must arrive within it.
_RESCAN_INTERVAL_S = 4.0
# Slack on top of one interval for the read and the frame to land on a busy box.
_DELIVERY_SLACK_S = 1.5
# Snapshot round trips that define one "full watched read" of CPU.
_UNIT_READS = 20
_CONTROL_WINDOW_S = 30.0
_THREE_SOCKET_WINDOW_S = 60.0
_ONE_SOCKET_WINDOW_S = 30.0
# Lets snapshots and connect-time work settle before a measured window opens.
_SETTLE_S = 2.0
# Budget for the three idle sockets, in full watched reads per minute. A server
# that re-reads every watched row for every socket on every tick spends about
# one full read per socket per tick: ~45 a minute for three sockets at 4 s. A
# server that checks the rows once per user and rebuilds only rows that moved
# spends a fraction of one read per tick.
_MAX_IDLE_READS_PER_MINUTE = 18.0
# The sidebar's own list polls run in every window, so the control nets them out.
_POLL_INTERVAL_S = 2.0


def _bundle() -> bytes:
    """Gzipped agent bundle for the seeded sessions."""
    import gzip

    buf = io.BytesIO()
    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        data = _AGENT_YAML.encode()
        info = tarfile.TarInfo(name="idle_sidebar.yaml")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _seed_sessions(client: httpx.Client, count: int) -> list[str]:
    """Create ``count`` sessions that look like a used sidebar: titles plus context usage."""
    bundle = _bundle()
    ids: list[str] = []
    for index in range(count):
        response = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle,
            metadata={"title": f"feature work {index}"},
        )
        assert response.status_code in (200, 201), response.text
        session_id = response.json()["session_id"]
        # Context-window usage, as a native harness reports it: writes the
        # session's usage and its context labels, both part of a real row.
        usage = client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_session_usage",
                "data": {
                    "context_tokens": 1000 + index,
                    "context_window": 200000,
                    "cumulative_input_tokens": 5000 + index,
                    "cumulative_output_tokens": 700,
                    "cumulative_cost_usd": 0.25,
                },
            },
        )
        assert usage.status_code in (200, 202, 204), usage.text
        ids.append(session_id)
    return ids


def _server_tree_cpu_s(pid: int) -> float:
    """User+system CPU seconds of the server, its reaped children and live descendants."""
    tick = os.sysconf("SC_CLK_TCK")

    def stat_fields(proc_pid: int) -> list[str] | None:
        try:
            raw = Path(f"/proc/{proc_pid}/stat").read_text()
        except (FileNotFoundError, ProcessLookupError):
            return None
        return raw[raw.rindex(")") + 2 :].split()

    fields = stat_fields(pid)
    assert fields is not None, "server process is gone"
    total = sum(int(fields[i]) for i in (11, 12, 13, 14))
    # Live descendants, found by walking parent pids.
    children: dict[int, list[int]] = {}
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            child_fields = stat_fields(int(entry))
            if child_fields is not None:
                children.setdefault(int(child_fields[1]), []).append(int(entry))
    stack = list(children.get(pid, []))
    while stack:
        child = stack.pop()
        child_fields = stat_fields(child)
        if child_fields is not None:
            total += int(child_fields[11]) + int(child_fields[12])
        stack.extend(children.get(child, []))
    return total / tick


@contextlib.contextmanager
def _instructions(pid: int) -> Iterator[dict[str, float | None]]:
    """Count the server's instructions with ``perf stat`` when the host allows it."""
    result: dict[str, float | None] = {"instructions": None}
    perf = shutil.which("perf")
    proc = None
    if perf is not None:
        with contextlib.suppress(OSError):
            proc = subprocess.Popen(
                [perf, "stat", "-x", ",", "-e", "instructions", "-p", str(pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.2)
    try:
        yield result
    finally:
        if proc is not None:
            proc.send_signal(signal.SIGINT)
            with contextlib.suppress(subprocess.TimeoutExpired):
                _, err = proc.communicate(timeout=10)
                for line in err.splitlines():
                    parts = line.split(",")
                    if len(parts) >= 3 and parts[2].startswith("instructions"):
                        with contextlib.suppress(ValueError):
                            result["instructions"] = float(parts[0])


class _Watcher:
    """One updates socket that records every frame it receives, with arrival times."""

    def __init__(self, base_url: str, session_ids: list[str]) -> None:
        url = base_url.replace("http://", "ws://", 1)
        self.socket: ClientConnection = connect(
            f"{url}/v1/sessions/updates", open_timeout=60, max_size=None
        )
        self.frames: list[tuple[float, dict[str, Any]]] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()
        self.snapshot = self.watch(session_ids)

    def _read(self) -> None:
        with contextlib.suppress(Exception):
            for message in self.socket:
                frame = json.loads(message)
                with self._lock:
                    self.frames.append((time.monotonic(), frame))

    def watch(self, session_ids: list[str]) -> dict[str, Any]:
        """Send a watch frame and return the snapshot that answers it."""
        start = len(self.frames)
        self.socket.send(json.dumps({"type": "watch", "session_ids": session_ids}))
        return self.wait_for(lambda frame: frame["type"] == "snapshot", after=start, timeout=60)

    def wait_for(self, predicate: Any, *, after: int, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                for _, frame in self.frames[after:]:
                    if predicate(frame):
                        return frame
            time.sleep(0.02)
        raise AssertionError(f"no matching frame within {timeout:.1f}s; got {self.types(after)}")

    def mark(self) -> int:
        with self._lock:
            return len(self.frames)

    def since(self, index: int) -> list[tuple[float, dict[str, Any]]]:
        with self._lock:
            return list(self.frames[index:])

    def types(self, index: int = 0) -> list[str]:
        return [frame["type"] for _, frame in self.since(index)]

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.socket.close()
        self._thread.join(timeout=5)


@contextlib.contextmanager
def _watchers(base_url: str, count: int, session_ids: list[str]) -> Iterator[list[_Watcher]]:
    watchers = [_Watcher(base_url, session_ids) for _ in range(count)]
    try:
        yield watchers
    finally:
        for watcher in watchers:
            watcher.close()


class _Poller:
    """The sidebar's list poll (``GET /v1/sessions``), timed, on a fixed cadence."""

    def __init__(self, client: httpx.Client) -> None:
        self._client = client
        self.latencies: list[float] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(_POLL_INTERVAL_S):
            start = time.monotonic()
            response = self._client.get("/v1/sessions", params={"limit": 20})
            if response.status_code == 200:
                self.latencies.append(time.monotonic() - start)

    def __enter__(self) -> _Poller:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=30)


def _window(pid: int, seconds: float, client: httpx.Client) -> dict[str, Any]:
    """Measure the server's CPU and instructions over an idle window with list polls running."""
    with _Poller(client) as poller, _instructions(pid) as counted:
        cpu_start = _server_tree_cpu_s(pid)
        wall_start = time.monotonic()
        time.sleep(seconds)
        cpu = _server_tree_cpu_s(pid) - cpu_start
        wall = time.monotonic() - wall_start
    latencies = sorted(poller.latencies)
    return {
        "cpu_s": cpu,
        "wall_s": wall,
        "instructions": counted["instructions"],
        "poll_p50_ms": round(latencies[len(latencies) // 2] * 1e3, 1) if latencies else None,
        "poll_p95_ms": (
            round(latencies[min(len(latencies) - 1, int(len(latencies) * 0.95))] * 1e3, 1)
            if latencies
            else None
        ),
        "polls": len(latencies),
        "load1": round(os.getloadavg()[0], 1),
    }


def _assert_only_heartbeats(watchers: list[_Watcher], marks: list[int], window: str) -> None:
    for number, (watcher, mark) in enumerate(zip(watchers, marks, strict=True)):
        unexpected = [kind for kind in watcher.types(mark) if kind != "heartbeat"]
        assert not unexpected, f"socket {number} got {unexpected} while idle ({window})"


# Seeding plus three measured windows outlasts the suite's default per-test cap.
@pytest.mark.timeout(300)
def test_idle_watchers_cost_far_less_than_full_rereads(tmp_path: Path) -> None:
    """One user's three idle sockets must cost far less than a full read per socket per tick."""
    pid_file = tmp_path / "server.pid"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_PID_BOOTSTRAP,
            env={"E2E_SERVER_PID_FILE": str(pid_file)},
            cwd=_REPO,
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=60.0) as client,
    ):
        pid = int(pid_file.read_text())
        ids = _seed_sessions(client, _WATCHED)

        # Cost unit: one full read of the watched rows, as the snapshot a
        # watch frame triggers. Taken right after connect, before any tick.
        with _watchers(base_url, 1, ids) as (unit_socket,):
            cpu_start = _server_tree_cpu_s(pid)
            for _ in range(_UNIT_READS):
                snapshot = unit_socket.watch(ids)
            unit_cpu_s = (_server_tree_cpu_s(pid) - cpu_start) / _UNIT_READS
        assert len(snapshot["items"]) == _WATCHED
        assert unit_cpu_s > 0, "one full watched read used no measurable CPU"

        control = _window(pid, _CONTROL_WINDOW_S, client)

        with _watchers(base_url, _SOCKETS, ids) as watchers:
            time.sleep(_SETTLE_S)
            marks = [watcher.mark() for watcher in watchers]
            three = _window(pid, _THREE_SOCKET_WINDOW_S, client)
            _assert_only_heartbeats(watchers, marks, "three sockets")
            for number, (watcher, mark) in enumerate(zip(watchers, marks, strict=True)):
                assert "heartbeat" in watcher.types(mark), f"socket {number} went silent"

        with _watchers(base_url, 1, ids) as watchers:
            time.sleep(_SETTLE_S)
            marks = [watcher.mark() for watcher in watchers]
            one = _window(pid, _ONE_SOCKET_WINDOW_S, client)
            _assert_only_heartbeats(watchers, marks, "one socket")

    control_rate = control["cpu_s"] / control["wall_s"]

    def reads_per_minute(window: dict[str, Any]) -> float:
        excess = window["cpu_s"] - control_rate * window["wall_s"]
        return excess / unit_cpu_s * 60.0 / window["wall_s"]

    result = {
        "watched": _WATCHED,
        "unit_cpu_ms": round(unit_cpu_s * 1e3, 2),
        "control": control,
        "three_sockets": {**three, "reads_per_minute": round(reads_per_minute(three), 2)},
        "one_socket": {**one, "reads_per_minute": round(reads_per_minute(one), 2)},
        "budget_reads_per_minute": _MAX_IDLE_READS_PER_MINUTE,
    }
    print("SESSION_UPDATES_IDLE_CPU " + json.dumps(result, sort_keys=True))
    assert reads_per_minute(three) <= _MAX_IDLE_READS_PER_MINUTE, (
        f"three idle sockets cost {reads_per_minute(three):.1f} full watched reads per minute "
        f"of server CPU (budget {_MAX_IDLE_READS_PER_MINUTE}); one read is "
        f"{unit_cpu_s * 1e3:.1f} ms. The server is re-reading every watched row for every "
        f"socket on every tick. Details: {json.dumps(result, sort_keys=True)}"
    )


def _patch_title(client: httpx.Client, session_id: str, title: str) -> None:
    response = client.patch(f"/v1/sessions/{session_id}", json={"title": title})
    assert response.status_code == 200, response.text


def _post_event(client: httpx.Client, session_id: str, body: dict[str, Any]) -> None:
    response = client.post(f"/v1/sessions/{session_id}/events", json=body)
    assert response.status_code in (200, 202, 204), response.text


def _changes_for(
    watcher: _Watcher, mark: int, session_id: str
) -> list[tuple[float, dict[str, Any]]]:
    """``changed`` frames since ``mark`` that carry ``session_id``, with arrival times."""
    return [
        (arrived, item)
        for arrived, frame in watcher.since(mark)
        if frame["type"] == "changed"
        for item in frame["items"]
        if item["id"] == session_id
    ]


def _expect_one_change(
    watchers: list[_Watcher],
    marks: list[int],
    session_id: str,
    started: float,
    check: Any,
    what: str,
) -> list[dict[str, Any]]:
    """Each socket gets exactly one ``changed`` row for the write, within one interval."""
    deadline = _RESCAN_INTERVAL_S + _DELIVERY_SLACK_S
    for watcher, mark in zip(watchers, marks, strict=True):
        watcher.wait_for(
            lambda frame: (
                frame["type"] == "changed"
                and any(item["id"] == session_id for item in frame["items"])
            ),
            after=mark,
            timeout=deadline + 5,
        )
    # One more full interval: a second frame for the same write would land here.
    time.sleep(_RESCAN_INTERVAL_S + 0.5)
    items = []
    for number, (watcher, mark) in enumerate(zip(watchers, marks, strict=True)):
        changes = _changes_for(watcher, mark, session_id)
        assert len(changes) == 1, f"{what}: socket {number} got {len(changes)} changed rows"
        arrived, item = changes[0]
        assert arrived - started <= deadline, (
            f"{what}: socket {number} saw it after {arrived - started:.2f}s "
            f"(interval {_RESCAN_INTERVAL_S}s)"
        )
        assert check(item), f"{what}: socket {number} got {item}"
        others = [
            frame["type"]
            for _, frame in watcher.since(mark)
            if frame["type"] not in ("heartbeat", "changed")
            or (
                frame["type"] == "changed"
                and any(item["id"] != session_id for item in frame["items"])
            )
        ]
        assert not others, f"{what}: socket {number} also got {others}"
        items.append(item)
    return items


def _normalize(stream: list[dict[str, Any]], index_of: dict[str, int]) -> list[Any]:
    """Frame stream shape for a base/branch comparison: types, rows and changed fields."""
    shapes: list[Any] = []
    for frame in stream:
        if frame["type"] in ("changed", "snapshot"):
            shapes.append(
                [frame["type"], sorted(index_of.get(item["id"], -1) for item in frame["items"])]
            )
        elif frame["type"] != "heartbeat":
            shapes.append([frame["type"], frame.get("ids")])
    return shapes


@pytest.mark.timeout(240)
def test_watched_rows_stay_fresh_and_quiet(tmp_path: Path) -> None:
    """Changes reach every socket once within an interval; idle and usage writes send nothing."""
    shared = tmp_path / "shared"
    shared.mkdir()
    stores = [
        "--database-uri",
        f"sqlite:///{shared / 'chat.db'}",
        "--artifact-location",
        str(shared / "artifacts"),
    ]
    with (
        isolated_local_server(tmp_path / "a", extra_args=stores, cwd=_REPO) as replica_a,
        isolated_local_server(tmp_path / "b", extra_args=stores, cwd=_REPO) as replica_b,
        httpx.Client(base_url=replica_a, trust_env=False, timeout=60.0) as client_a,
        httpx.Client(base_url=replica_b, trust_env=False, timeout=60.0) as client_b,
    ):
        ids = _seed_sessions(client_a, 6)
        index_of = {session_id: index for index, session_id in enumerate(ids)}
        with _watchers(replica_a, 2, ids) as watchers:
            # Idle: nothing but heartbeats over more than one interval.
            marks = [watcher.mark() for watcher in watchers]
            time.sleep(_RESCAN_INTERVAL_S * 1.5)
            _assert_only_heartbeats(watchers, marks, "idle")

            latest: dict[str, dict[str, Any]] = {}

            marks = [watcher.mark() for watcher in watchers]
            started = time.monotonic()
            _patch_title(client_a, ids[0], "renamed here")
            items = _expect_one_change(
                watchers,
                marks,
                ids[0],
                started,
                lambda item: item["title"] == "renamed here",
                "title change",
            )
            latest[ids[0]] = items[0]

            marks = [watcher.mark() for watcher in watchers]
            started = time.monotonic()
            _post_event(
                client_a,
                ids[1],
                {"type": "external_session_status", "data": {"status": "running"}},
            )
            items = _expect_one_change(
                watchers,
                marks,
                ids[1],
                started,
                lambda item: item["status"] == "running",
                "status change",
            )
            latest[ids[1]] = items[0]

            # Usage alone (no context-window fields) changes nothing a row shows.
            marks = [watcher.mark() for watcher in watchers]
            _post_event(
                client_a,
                ids[2],
                {
                    "type": "external_session_usage",
                    "data": {
                        "cumulative_input_tokens": 9000,
                        "cumulative_output_tokens": 900,
                        "cumulative_cost_usd": 0.5,
                    },
                },
            )
            time.sleep(_RESCAN_INTERVAL_S * 2 + 1)
            _assert_only_heartbeats(watchers, marks, "usage-only write")

            # Writes through another replica reach this replica's sockets too.
            marks = [watcher.mark() for watcher in watchers]
            started = time.monotonic()
            _patch_title(client_b, ids[3], "renamed elsewhere")
            items = _expect_one_change(
                watchers,
                marks,
                ids[3],
                started,
                lambda item: item["title"] == "renamed elsewhere",
                "title change on another replica",
            )
            latest[ids[3]] = items[0]

            marks = [watcher.mark() for watcher in watchers]
            started = time.monotonic()
            _post_event(
                client_b,
                ids[4],
                {"type": "external_session_status", "data": {"status": "running"}},
            )
            items = _expect_one_change(
                watchers,
                marks,
                ids[4],
                started,
                lambda item: item["status"] == "running",
                "status change on another replica",
            )
            latest[ids[4]] = items[0]

            # Every pushed row equals what a full read returns for it now.
            with _watchers(replica_a, 1, ids) as (fresh,):
                snapshot = {item["id"]: item for item in fresh.snapshot["items"]}
            for session_id, item in latest.items():
                assert item == snapshot[session_id], (
                    f"pushed row for session {index_of[session_id]} differs from a fresh read"
                )
            streams = [
                _normalize([frame for _, frame in watcher.since(0)], index_of)
                for watcher in watchers
            ]
    assert streams[0] == streams[1], "two sockets of one user saw different frame streams"
    print("SESSION_UPDATES_FRAME_STREAM " + json.dumps(streams[0]))
