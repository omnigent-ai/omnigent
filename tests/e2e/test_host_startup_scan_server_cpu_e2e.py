"""E2E server-CPU budget: the startup scan of a connected managed host.

A server-provisioned (managed) sandbox host gets a startup worker on the replica that
holds its tunnel. It recovers saved startup inputs, launches and settlements that
another replica left to this one, so each pass looks over the host's sessions, and it
keeps passing while the host stays connected: a quarter second apart while it finds
work, backing off to every 30 seconds while it doesn't. Almost none of a host's
sessions ever have anything to recover, so a pass should cost what its sessions with
startup work cost, not what every session the host was ever bound to costs.

This boots a real ``omnigent server`` on SQLite. In its database it registers two
managed hosts the way a managed launch does (``HostStore.register_managed_host`` keeps
the hash of a launch token), binds 32 idle sessions to one and 2,000 to the other, and
connects a real host daemon for each in turn with its token in ``OMNIGENT_HOST_TOKEN``.
The tunnel registers that host as server-managed, so the server starts its startup
worker, as for a managed sandbox.

Per host it waits until the worker's backoff has reached its idle cadence, then counts
the instructions every server thread retires over a fixed window
(:mod:`tests._helpers.instruction_count`), and the server's ``/proc`` CPU time and the
host daemon's alongside (:mod:`tests._helpers.cpu_budget`). The control is batches of
bare ``GET /health``, which reads no store, counted the same way. The budget is the
extra a window costs on the larger history, in control batches:

    (window instructions at 2,000 sessions - at 32 sessions) / instructions per control batch

A server bootstrap counts the statements the server runs by query name, so each window
also reports how many page reads and session reads the worker made.

Correctness always runs. On the larger host, a startup label written straight to the
database without waking anyone (as a create on another replica leaves it) is cleared
by the worker within its cadence. With the worker's page reads slowed down, requests
the server answers meanwhile stay fast and none of those reads runs on the event loop.

The budget is a constant, identical on every branch, and runs only with
``OMNIGENT_CPU_BUDGETS=1`` where ``perf_event_open`` may count the server's threads:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest \
        tests/e2e/test_host_startup_scan_server_cpu_e2e.py -q -s
"""

from __future__ import annotations

import json
import os
import secrets
import statistics
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from omnigent.host.identity import HOST_TOKEN_ENV_VAR
from omnigent.stores.conversation_store import STARTUP_LABEL
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from tests._helpers.cpu_budget import process_tree_cpu_s, requires_cpu_budgets, server_pid
from tests._helpers.host import Host, isolated_host
from tests._helpers.instruction_count import count_process, instruction_counting_unavailable
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe

pytestmark = [
    pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="reads /proc/<pid>/stat for server CPU accounting",
    ),
    # The budget waits out the backoff ramp and a window per host.
    pytest.mark.timeout(900),
]

SMALL_HISTORY = 32
LARGE_HISTORY = 2000
# Waits of 0.5, 1, 2, 4, 8 and 16 seconds take the idle backoff to its 30-second
# cadence; the passes between them come on top.
SETTLE_S = 35.0
WINDOW_S = 60.0
CONTROL_PATH = "/health"
CONTROL_BATCHES = 3
CONTROLS_PER_BATCH = 200
WARMUP_CONTROLS = 50
# Which host is measured first; a proof alternates it between runs.
ORDER_ENV = "E2E_HOST_SCAN_ORDER"

# Window instructions the 2,000-session host adds over the 32-session one, in
# instructions per batch of CONTROLS_PER_BATCH ``GET /health`` requests. Calibrated on
# separate server starts: a scan that reads every session one by one measured 111-117,
# one that reads only sessions with startup work measured 1.0-1.3.
INSTRUCTION_RATIO_BUDGET = 10.0

RECOVERY_TIMEOUT_S = 120.0
RECOVERY_HISTORY = LARGE_HISTORY
OFF_LOOP_HISTORY = 1200
# The fault and the bound of the session-message responsiveness E2E: a page read on the
# event loop would hold every other request for PAGE_READ_DELAY_S, twice the bound.
PAGE_READ_DELAY_S = 1.0
MAX_PROBE_LATENCY_S = 0.5
MIN_PROBE_CALLS = 10

_STORE = "omnigent.conversation_store."
# The worker's reads of a page of the host's sessions, before and after it filtered them.
PAGE_READS = frozenset(
    _STORE + name
    for name in (
        "list_host_conversations",
        "list_host_startup_work",
        "list_host_startup_work_flags",
    )
)
# The filtered page's reads, slowed by the off-loop check.
SLOWED_READS = frozenset(
    _STORE + name for name in ("list_host_startup_work", "list_host_startup_work_flags")
)
# One per session the worker reads on its own.
SESSION_READ = _STORE + "select_conversation_by_id"

# Installed before the CLI starts. Counting by query name is the same few operations
# per statement on every build; a published snapshot lets the test read the counts.
_BOOTSTRAP = f"""
import asyncio
import json
import os
import threading
import time
from collections import Counter

from sqlalchemy import event
from sqlalchemy.engine import Engine

from omnigent.db.query_context import current_query_name

_COUNTS_FILE = os.environ["E2E_STATEMENT_COUNTS_FILE"]
_DELAY_FILE = os.environ["E2E_PAGE_READ_DELAY_FILE"]
_ON_LOOP_FILE = os.environ["E2E_PAGE_READ_ON_LOOP_FILE"]
_SLOWED = frozenset({sorted(SLOWED_READS)!r})
_counts = Counter()
_lock = threading.Lock()


@event.listens_for(Engine, "before_cursor_execute")
def _observe(conn, cursor, statement, parameters, context, executemany):
    # A pool checkout's connection setup runs under the read's name, but isn't a read.
    if statement.lstrip()[:6].upper() == "PRAGMA":
        return
    name = current_query_name() or "unnamed"
    with _lock:
        _counts[name] += 1
    if name not in _SLOWED:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        with open(_ON_LOOP_FILE, "a") as on_loop:
            on_loop.write(name + "\\n")
    try:
        with open(_DELAY_FILE) as delay:
            time.sleep(float(delay.read()))
    except FileNotFoundError:
        pass


def _publish():
    while True:
        time.sleep(0.2)
        with _lock:
            snapshot = dict(_counts)
        with open(_COUNTS_FILE + ".tmp", "w") as published:
            json.dump(snapshot, published)
        os.replace(_COUNTS_FILE + ".tmp", _COUNTS_FILE)


threading.Thread(target=_publish, name="e2e-statement-counts", daemon=True).start()

from omnigent.cli import main

main()
"""


@dataclass(frozen=True)
class _Server:
    base_url: str
    db_uri: str
    pid: int
    root: Path
    counts_file: Path
    delay_file: Path
    on_loop_file: Path

    def counts(self) -> dict[str, int]:
        """The server's statements so far, by query name, as last published."""
        try:
            return json.loads(self.counts_file.read_text())
        except FileNotFoundError:
            return {}


@dataclass(frozen=True)
class _ManagedHost:
    label: str
    host_id: str
    name: str
    token: str
    session_ids: list[str]


@contextmanager
def _server(tmp_path: Path) -> Iterator[_Server]:
    root = tmp_path / "server"
    counts_file = tmp_path / "statement-counts.json"
    delay_file = tmp_path / "page-read-delay-s"
    on_loop_file = tmp_path / "page-reads-on-loop"
    with isolated_local_server(
        root,
        bootstrap=_BOOTSTRAP,
        env={
            "E2E_STATEMENT_COUNTS_FILE": str(counts_file),
            "E2E_PAGE_READ_DELAY_FILE": str(delay_file),
            "E2E_PAGE_READ_ON_LOOP_FILE": str(on_loop_file),
        },
    ) as base_url:
        db_path = root / "chat.db"
        yield _Server(
            base_url=base_url,
            db_uri=f"sqlite:///{db_path}",
            pid=server_pid(db_path),
            root=root,
            counts_file=counts_file,
            delay_file=delay_file,
            on_loop_file=on_loop_file,
        )


def _managed_host(server: _Server, label: str, sessions: int, *, first: int) -> _ManagedHost:
    """Register a managed host with a launch token and bind *sessions* idle sessions to it."""
    host_id = uuid4().hex
    name = f"managed-{host_id[:8]}"
    token = secrets.token_urlsafe(32)
    HostStore(server.db_uri).register_managed_host(
        host_id=host_id,
        name=name,
        user_id="local",
        token=token,
        provider="e2e",
        sandbox_id=f"sb-{host_id[:12]}",
        token_expires_at=int(time.time()) + 7200,
    )
    store = SqlAlchemyConversationStore(server.db_uri)
    session_ids = [
        store.create_conversation(
            conversation_id=f"{index:032x}",
            agent_id=uuid4().hex,
            runner_id=uuid4().hex,
            host_id=host_id,
            workspace="/workspace",
        ).id
        for index in range(first, first + sessions)
    ]
    return _ManagedHost(label, host_id, name, token, session_ids)


def _host_status(client: httpx.Client, host_id: str) -> str | None:
    response = client.get("/v1/hosts", timeout=10)
    response.raise_for_status()
    for row in response.json().get("hosts", []):
        if row.get("host_id") == host_id:
            return row.get("status")
    return None


@contextmanager
def _connected(server: _Server, tmp_path: Path, host: _ManagedHost) -> Iterator[Host]:
    """Run a real host daemon with the managed host's launch token until the block ends."""
    with httpx.Client(base_url=server.base_url, trust_env=False) as client:
        with isolated_host(
            tmp_path / f"host-{host.label}",
            server.base_url,
            env={HOST_TOKEN_ENV_VAR: host.token},
            host_id=host.host_id,
            name=host.name,
        ) as daemon:
            daemon.wait_online(client, timeout=90, require_readiness=False)
            yield daemon
        # Its worker stops with the tunnel; the next measurement must not overlap it.
        _wait_until(lambda: _host_status(client, host.host_id) != "online", timeout_s=30)


def _wait_until(predicate: Callable[[], object], *, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    assert predicate(), f"condition not met within {timeout_s}s"


def _reads(server: _Server, names: frozenset[str]) -> int:
    counts = server.counts()
    return sum(counts.get(name, 0) for name in names)


def _measure_window(server: _Server, daemon: Host) -> dict[str, Any]:
    """Count the server over one connected window; report the worker's reads in it."""
    reads_before = server.counts()
    server_cpu = process_tree_cpu_s(server.pid)
    host_cpu = process_tree_cpu_s(daemon.proc.pid)
    started = time.monotonic()
    counts, _ = count_process(server.pid, lambda: time.sleep(WINDOW_S))
    wall = time.monotonic() - started
    server_cpu = process_tree_cpu_s(server.pid) - server_cpu
    host_cpu = process_tree_cpu_s(daemon.proc.pid) - host_cpu
    time.sleep(0.5)  # one more published snapshot
    reads_after = server.counts()

    def delta(names: frozenset[str]) -> int:
        return sum(reads_after.get(name, 0) - reads_before.get(name, 0) for name in names)

    return {
        "instructions": counts.instructions,
        "cycles": counts.cycles,
        "server_cpu_s": round(server_cpu, 3),
        "host_cpu_s": round(host_cpu, 3),
        "wall_s": round(wall, 3),
        "page_reads": delta(PAGE_READS),
        "session_reads": delta(frozenset({SESSION_READ})),
        "statements": sum(reads_after.values()) - sum(reads_before.values()),
        "loadavg": [round(value, 1) for value in os.getloadavg()],
    }


def _control_batch(server: _Server, client: httpx.Client) -> int:
    def run() -> None:
        for _ in range(CONTROLS_PER_BATCH):
            client.get(CONTROL_PATH).raise_for_status()

    counts, _ = count_process(server.pid, run)
    return counts.instructions


@requires_cpu_budgets
def test_host_scan_server_cpu_stays_flat_as_the_host_history_grows(tmp_path: Path) -> None:
    order = os.environ.get(ORDER_ENV, "small-first")
    assert order in ("small-first", "large-first"), order
    with _server(tmp_path) as server:
        unavailable = instruction_counting_unavailable(server.pid)
        if unavailable is not None:
            pytest.skip(f"cannot count server instructions: {unavailable}")
        hosts = [
            _managed_host(server, "small", SMALL_HISTORY, first=1),
            _managed_host(server, "large", LARGE_HISTORY, first=1001),
        ]
        if order == "large-first":
            hosts.reverse()
        windows: dict[str, dict[str, Any]] = {}
        with httpx.Client(base_url=server.base_url, trust_env=False, timeout=30) as client:
            for _ in range(WARMUP_CONTROLS):
                client.get(CONTROL_PATH).raise_for_status()
            controls = [_control_batch(server, client)]
            for host in hosts:
                with _connected(server, tmp_path, host) as daemon:
                    time.sleep(SETTLE_S)
                    windows[host.label] = _measure_window(server, daemon)
                controls.append(_control_batch(server, client))
    assert len(controls) == CONTROL_BATCHES
    control = statistics.median(controls)
    ratio = (windows["large"]["instructions"] - windows["small"]["instructions"]) / control
    print(
        json.dumps(
            {
                "order": order,
                "ratio": round(ratio, 3),
                "budget": INSTRUCTION_RATIO_BUDGET,
                "control_instructions": controls,
                "windows": windows,
            }
        )
    )
    # Positive evidence: each host's worker read its pages during its own window.
    assert windows["small"]["page_reads"] > 0 and windows["large"]["page_reads"] > 0, windows
    assert ratio <= INSTRUCTION_RATIO_BUDGET, (
        f"a {LARGE_HISTORY}-session host's connected minute cost {ratio:.2f} control batches "
        f"more than a {SMALL_HISTORY}-session host's (budget {INSTRUCTION_RATIO_BUDGET})"
    )


def test_managed_host_recovers_startup_work_written_without_a_wake(tmp_path: Path) -> None:
    """A startup another replica left to this host is settled among its idle history."""
    with _server(tmp_path) as server:
        host = _managed_host(server, "large", RECOVERY_HISTORY, first=1)
        store = SqlAlchemyConversationStore(server.db_uri)
        # Sorts after the rest of the host's history, the worst place for a pass that walks it.
        session_id = host.session_ids[-1]
        with _connected(server, tmp_path, host):
            _wait_until(lambda: _reads(server, PAGE_READS) > 0, timeout_s=60)
            # Bound, nothing left to deliver: the worker's job is to clear the label.
            store.set_labels(session_id, {STARTUP_LABEL: "ready"})
            written = time.monotonic()
            _wait_until(
                lambda: STARTUP_LABEL not in store.get_labels(session_id, (STARTUP_LABEL,)),
                timeout_s=RECOVERY_TIMEOUT_S,
            )
            latency = time.monotonic() - written
            time.sleep(0.5)  # one more published snapshot
            counts = server.counts()
    print(
        json.dumps(
            {
                "recovered_after_s": round(latency, 3),
                "page_reads": sum(counts.get(name, 0) for name in PAGE_READS),
                "session_reads": counts.get(SESSION_READ, 0),
            }
        )
    )


def test_host_scan_page_reads_stay_off_the_event_loop(tmp_path: Path) -> None:
    """Slow page reads delay only the worker: other requests stay fast meanwhile.

    The worker reads and filters a page of the host's sessions in one store call. A fault
    holds each of that call's statements, in whichever thread runs it, as a slow database
    would, and records any that runs on a thread with a running event loop.
    """
    with _server(tmp_path) as server:
        host = _managed_host(server, "large", OFF_LOOP_HISTORY, first=1)
        with (
            rest_probe(server.base_url, CONTROL_PATH) as call,
            ResponsivenessProbe(call, name="health") as health,
        ):
            health.wait_for_samples(5)
            server.delay_file.write_text(str(PAGE_READ_DELAY_S))
            started = ResponsivenessProbe.mark()
            try:
                with _connected(server, tmp_path, host):
                    # A read counts as it starts: once the seventh has, the first two pages'
                    # three reads each have run under the fault.
                    _wait_until(lambda: _reads(server, SLOWED_READS) >= 7, timeout_s=90)
            finally:
                ended = ResponsivenessProbe.mark()
                server.delay_file.unlink(missing_ok=True)
            window = health.window(started, ended, label="GET /health while page reads are slow")
        on_loop = server.on_loop_file.read_text() if server.on_loop_file.exists() else ""
    print(json.dumps(window.as_dict()))
    assert on_loop == "", f"page reads ran on the event loop:\n{on_loop}"
    assert ended - started >= 6 * PAGE_READ_DELAY_S, ended - started
    assert_responsive(window, max_latency_s=MAX_PROBE_LATENCY_S, min_samples=MIN_PROBE_CALLS)
