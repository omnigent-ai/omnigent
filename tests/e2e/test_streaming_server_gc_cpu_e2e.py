"""E2E server-CPU budget: cyclic GC while the server relays streamed replies.

Every open chat tab holds an SSE stream, and every token an agent streams is relayed
to each of them. Relaying allocates, so the server's cyclic garbage collector runs
throughout; each full (generation-2) collection walks every tracked object the server
still holds, including the large, permanent heap it built at import and startup
(modules, routes, schemas, stores).

This boots a real ``omnigent server`` on SQLite, a real host, and openai-agents
sessions on runners the host launches, all answering from the mock LLM with long
replies streamed one word per delta. Two SSE subscribers per session read
``GET /v1/sessions/{id}/stream`` while each session runs back-to-back turns for a
fixed window. The server's bootstrap installs a ``gc.callbacks`` timer (test-owned,
identical on every branch) that books each collection's thread CPU and wall pause by
generation; the test reads it at the window's edges.

Correctness always runs: every turn completes, both subscribers of a session receive
the same deltas, each reply arrives exactly as the mock scripted it and is persisted
as the session's assistant message, cyclic garbage made after startup is still
collected, the server's RSS stays flat, and ``OMNIGENT_SERVER_GC_FREEZE=0`` leaves the
startup heap tracked.

The budget is on full collections: their CPU per delivered delta, counting every
full collection in the window. Young (generation 0 and 1) collections never visit the
old generation, so the startup heap doesn't change their cost; it is reported with
the total but not budgeted, since that common, load-sensitive share would only blur
the comparison. The window must deliver at least ``MIN_BUDGET_DELTAS`` deltas and run
at least one full collection, so the budget never passes on a window that observed
nothing. The budget is a constant, identical on every branch. CPU time depends on the
machine, so the budget assertion runs only with ``OMNIGENT_CPU_BUDGETS=1``, which also
raises the load to 20 sessions for 60 s:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest \
        tests/e2e/test_streaming_server_gc_cpu_e2e.py -q -s -p no:randomly
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import shutil
import signal
import statistics
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.cpu_budget import (
    cpu_budgets_enabled,
    idle_cpu_rate,
    process_tree_cpu_s,
    requires_cpu_budgets,
    server_pid,
)
from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests.e2e.conftest import configure_mock_llm

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="reads /proc for server CPU and RSS accounting",
)

FULL_LOAD = cpu_budgets_enabled()
SESSIONS = 20 if FULL_LOAD else 3
SUBSCRIBERS_PER_SESSION = 2
WINDOW_S = 60.0 if FULL_LOAD else 8.0
WARMUP_S = 10.0 if FULL_LOAD else 0.0
IDLE_WINDOW_S = 5.0
REPLY_WORDS = 600
# Pause between the mock's SSE events: a 600-word reply streams over about 6 s.
CHUNK_DELAY_S = 0.01
TURN_TIMEOUT_S = 180.0

# Server CPU in full (generation-2) collections, all threads, per delta delivered to a
# subscriber.
FULL_GC_CPU_BUDGET_US_PER_DELTA = 18.0
# The budget is judged only on a window that saw enough work: at least this many delivered
# deltas (about 50 turns; a full-load window delivers 100k-170k) and one full collection.
MIN_BUDGET_DELTAS = 60_000
# RSS growth over the measured window, after warmup.
RSS_GROWTH_LIMIT_MB = 64.0

_PROBE_ENV = "SERVER_GC_PROBE_DIR"
_DELTA = "response.output_text.delta"
_WORDS = ("alpha", "beta", "gamma", "runner", "host", "session", "stream", "cache")

# Test-owned gc.callbacks timer, run in the server before the CLI; identical on every branch.
# Two clock reads per collection, no heap walk (protocol: GcProbe).
_GC_PROBE_BOOTSTRAP = r"""
import gc as _gc
import json as _json
import os as _os
import threading as _threading
import time as _time
import weakref as _weakref

_probe_dir = _os.environ["SERVER_GC_PROBE_DIR"]
_main_ident = _threading.main_thread().ident
_stats = {
    "count": [0, 0, 0],
    "cpu_s": [0.0, 0.0, 0.0],
    "pause_s": [0.0, 0.0, 0.0],
    "max_pause_s": [0.0, 0.0, 0.0],
    "main_thread_pause_s": [0.0, 0.0, 0.0],
    "collected": [0, 0, 0],
}
_started = {}
_cycle = {}


def _on_gc(phase, info):
    ident = _threading.get_ident()
    if phase == "start":
        _started[ident] = (_time.thread_time(), _time.perf_counter())
        return
    began = _started.pop(ident, None)
    if began is None:
        return
    pause = _time.perf_counter() - began[1]
    generation = info["generation"]
    _stats["count"][generation] += 1
    _stats["cpu_s"][generation] += _time.thread_time() - began[0]
    _stats["pause_s"][generation] += pause
    _stats["max_pause_s"][generation] = max(_stats["max_pause_s"][generation], pause)
    if ident == _main_ident:
        _stats["main_thread_pause_s"][generation] += pause
    _stats["collected"][generation] += info.get("collected", 0)


class _RuntimeCycle:
    pass


def _make_cycle():
    node = _RuntimeCycle()
    node.self = node
    _cycle["made_at"] = _time.monotonic()
    _weakref.finalize(node, lambda: _cycle.__setitem__("freed_at", _time.monotonic()))


def _rss_bytes():
    with open("/proc/self/statm") as statm:
        return int(statm.read().split()[1]) * _os.sysconf("SC_PAGE_SIZE")


def _answer(label, request):
    if request.get("make_cycle"):
        _make_cycle()
    if request.get("reset_max"):
        _stats["max_pause_s"] = [0.0, 0.0, 0.0]
    snapshot = {
        **{key: list(value) for key, value in _stats.items()},
        "rss_bytes": _rss_bytes(),
        "cycle_made": "made_at" in _cycle,
        "cycle_freed": "freed_at" in _cycle,
    }
    if request.get("freeze_count"):
        snapshot["frozen"] = _gc.get_freeze_count()
    path = _os.path.join(_probe_dir, "snap-" + label + ".json")
    with open(path + ".tmp", "w") as out:
        _json.dump(snapshot, out)
    _os.replace(path + ".tmp", path)


def _serve():
    while True:
        _time.sleep(0.05)
        for name in _os.listdir(_probe_dir):
            if name.startswith("req-") and name.endswith(".json"):
                path = _os.path.join(_probe_dir, name)
                with open(path) as request:
                    body = _json.load(request)
                _os.unlink(path)
                _answer(name[4:-5], body)


_gc.callbacks.append(_on_gc)
_threading.Thread(target=_serve, name="test-gc-probe", daemon=True).start()

from omnigent.cli import main

main()
"""


class GcProbe:
    """Reads the server's GC counters through the bootstrap's request files.

    A thread in the server answers each ``req-<label>.json`` with ``snap-<label>.json``.
    Only a ``freeze_count`` request reads ``gc.get_freeze_count()``, which walks the frozen
    set, so the test asks for it once, after the window.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._seq = 0

    def snapshot(
        self, *, make_cycle: bool = False, reset_max: bool = False, freeze_count: bool = False
    ) -> dict[str, Any]:
        self._seq += 1
        label = f"{self._seq:03d}"
        request = self.directory / f"req-{label}.json"
        request.with_suffix(".tmp").write_text(
            json.dumps(
                {"make_cycle": make_cycle, "reset_max": reset_max, "freeze_count": freeze_count}
            )
        )
        os.replace(request.with_suffix(".tmp"), request)
        answer = self.directory / f"snap-{label}.json"
        deadline = time.monotonic() + 30
        while not answer.exists():
            assert time.monotonic() < deadline, "server GC probe did not answer"
            time.sleep(0.02)
        return json.loads(answer.read_text())


def _reply_text(index: int) -> str:
    """The mock's reply number *index*: a unique tag, then REPLY_WORDS words."""
    rng = random.Random(index)
    return " ".join([f"reply-{index:04d}", *(rng.choice(_WORDS) for _ in range(REPLY_WORDS))])


def _agent_yaml(path: Path, *, name: str, model: str, mock_url: str) -> Path:
    path.write_text(
        yaml.safe_dump(
            {
                "name": name,
                "prompt": "You are a terse test assistant.",
                "executor": {
                    "harness": "openai-agents",
                    "model": model,
                    "profile": "",
                    "auth": {
                        "type": "api_key",
                        "api_key": "mock-key",
                        "base_url": f"{mock_url}/v1",
                    },
                },
            }
        )
    )
    return path


@dataclass
class Subscriber:
    """One SSE reader of a session's stream, as an open chat tab holds."""

    session_id: str
    deltas: int = 0
    text: list[str] = field(default_factory=list)
    status: str | None = None
    seen_running: asyncio.Event = field(default_factory=asyncio.Event)
    turn_idle: asyncio.Event = field(default_factory=asyncio.Event)
    connected: asyncio.Event = field(default_factory=asyncio.Event)

    def received(self) -> str:
        return "".join(self.text)


async def _read_stream(client: httpx.AsyncClient, sub: Subscriber) -> None:
    async with client.stream("GET", f"/v1/sessions/{sub.session_id}/stream", timeout=None) as resp:
        resp.raise_for_status()
        sub.connected.set()
        async for line in resp.aiter_lines():
            if not line.startswith("data:"):
                continue
            try:
                event = json.loads(line[5:])
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == _DELTA:
                sub.deltas += 1
                sub.text.append(event.get("delta") or "")
            elif kind == "session.status":
                sub.status = event.get("status")
                if sub.status == "running":
                    sub.seen_running.set()
                elif sub.status in ("idle", "failed") and sub.seen_running.is_set():
                    sub.turn_idle.set()


@dataclass
class Turn:
    session_id: str
    sent: float
    done: float | None = None
    text: str = ""
    status: str | None = None


async def _run_turn(client: httpx.AsyncClient, primary: Subscriber, prompt: str) -> Turn:
    primary.seen_running.clear()
    primary.turn_idle.clear()
    start_chars = len(primary.received())
    turn = Turn(primary.session_id, time.monotonic())
    response = await client.post(
        f"/v1/sessions/{primary.session_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": prompt}]},
        },
    )
    response.raise_for_status()
    try:
        await asyncio.wait_for(primary.turn_idle.wait(), TURN_TIMEOUT_S)
        turn.done = time.monotonic()
    except TimeoutError:
        pass
    turn.status = primary.status
    turn.text = primary.received()[start_chars:]
    return turn


async def _drive(
    base_url: str,
    session_ids: list[str],
    *,
    seconds: float,
    on_start: Any = None,
    on_end: Any = None,
) -> dict[str, Any]:
    """Open the subscribers, run back-to-back turns for *seconds*, then read results."""
    limits = httpx.Limits(max_connections=200, max_keepalive_connections=100)
    clients = [
        httpx.AsyncClient(base_url=base_url, timeout=60, trust_env=False, limits=limits)
        for _ in range(SUBSCRIBERS_PER_SESSION)
    ]
    subscribers = [[Subscriber(sid) for _ in clients] for sid in session_ids]
    readers = [
        asyncio.create_task(_read_stream(clients[index], sub))
        for subs in subscribers
        for index, sub in enumerate(subs)
    ]
    try:
        await asyncio.wait_for(
            asyncio.gather(*(sub.connected.wait() for subs in subscribers for sub in subs)), 60
        )
        await asyncio.sleep(1.0)
        delivered0 = [[sub.deltas for sub in subs] for subs in subscribers]
        text0 = [[len(sub.received()) for sub in subs] for subs in subscribers]
        started = on_start() if on_start else None
        wall0 = time.monotonic()
        stop = wall0 + seconds
        turns: list[Turn] = []

        async def loop(subs: list[Subscriber]) -> None:
            # At least one turn each, so a zero-length warmup still launches every runner.
            while True:
                turns.append(
                    await _run_turn(clients[0], subs[0], f"stream {uuid.uuid4().hex[:8]}")
                )
                if turns[-1].done is None or time.monotonic() >= stop:
                    return

        await asyncio.gather(*(loop(subs) for subs in subscribers))
        # Every subscriber has the whole of every turn before the window closes.
        catch_up = time.monotonic() + 60
        while any(
            len(sub.received()) < len(subs[0].received()) for subs in subscribers for sub in subs
        ):
            if time.monotonic() > catch_up:
                break
            await asyncio.sleep(0.05)
        wall = time.monotonic() - wall0
        ended = on_end() if on_end else None
        per_session_text = [
            [sub.received()[start:] for sub, start in zip(subs, starts, strict=True)]
            for subs, starts in zip(subscribers, text0, strict=True)
        ]
        delivered = sum(
            sub.deltas - before
            for subs, befores in zip(subscribers, delivered0, strict=True)
            for sub, before in zip(subs, befores, strict=True)
        )
        return {
            "turns": turns,
            "wall_s": wall,
            "deltas": delivered,
            "per_session_text": per_session_text,
            "started": started,
            "ended": ended,
        }
    finally:
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
        for client in clients:
            await client.aclose()


def _rss_mb(pid: int) -> float:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) / 1024
    raise AssertionError(f"no VmRSS for {pid}")


class _PerfCounters:
    """``perf stat`` instructions and cycles of *pid* over a window, when perf is usable."""

    EVENTS = ("instructions", "cycles")

    def __init__(self, pid: int, out: Path) -> None:
        self.out = out
        self.proc: subprocess.Popen[bytes] | None = None
        perf = shutil.which("perf")
        if perf and FULL_LOAD:
            self.proc = subprocess.Popen(
                [
                    perf,
                    "stat",
                    "-e",
                    ",".join(self.EVENTS),
                    "-x",
                    ",",
                    "-o",
                    str(out),
                    "-p",
                    str(pid),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    def stop(self) -> dict[str, float]:
        if self.proc is None:
            return {}
        self.proc.send_signal(signal.SIGINT)
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=10)
            return {}
        try:
            lines = self.out.read_text().splitlines()
        except OSError:  # perf exited without counting; the counts are diagnostics only
            return {}
        counts = {}
        for line in lines:
            fields = line.split(",")
            if len(fields) > 2 and fields[0].isdigit():
                event = next((e for e in self.EVENTS if fields[2].startswith(e)), None)
                if event:
                    counts[event] = float(fields[0])
        return counts


@dataclass
class Measured:
    """Everything the module's assertions read."""

    turns: list[Turn]
    replies: dict[str, int]
    per_session_text: list[list[str]]
    persisted: dict[str, list[str]]
    deltas: int
    wall_s: float
    gc_cpu_s: float
    gc_start: dict[str, Any]
    gc_end: dict[str, Any]
    final: dict[str, Any]
    server_cpu_s: float
    host_cpu_s: float
    perf_counts: dict[str, float]
    idle_cores: float
    rss_start_mb: float
    rss_end_mb: float
    report: dict[str, Any]


def _assistant_texts(client: httpx.Client, session_id: str) -> list[str]:
    response = client.get(
        f"/v1/sessions/{session_id}/items", params={"limit": 1000, "order": "asc"}
    )
    response.raise_for_status()
    texts = []
    for item in response.json()["data"]:
        if item.get("type") == "message" and item.get("role") == "assistant":
            texts.append("".join(part.get("text", "") for part in item.get("content") or []))
    return texts


@pytest.fixture(scope="module")
def measured(
    tmp_path_factory: pytest.TempPathFactory, mock_llm_server_url: str
) -> Iterator[Measured]:
    tmp_path = tmp_path_factory.mktemp("streaming-gc-cpu")
    probe_dir = tmp_path / "gc-probe"
    probe_dir.mkdir()
    model = f"gc-stream-{uuid.uuid4().hex[:8]}"
    # Enough scripted replies for every turn the warmup and window can start.
    reply_count = int(SESSIONS * (2 + (WARMUP_S + WINDOW_S) / 4) * 2)
    replies = {_reply_text(index): index for index in range(reply_count)}
    configure_mock_llm(
        mock_llm_server_url,
        [{"text": text, "stream": True, "chunk_delay": CHUNK_DELAY_S} for text in replies],
        key=model,
    )
    agent = _agent_yaml(
        tmp_path / "agent.yaml", name=model, model=model, mock_url=mock_llm_server_url
    )
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_GC_PROBE_BOOTSTRAP,
            env={_PROBE_ENV: str(probe_dir)},
            extra_args=["--agent", str(agent)],
        ) as base_url,
        isolated_host(tmp_path / "host", base_url, env={"OPENAI_API_KEY": "mock-key"}) as host,
        httpx.Client(base_url=base_url, timeout=60, trust_env=False) as client,
    ):
        pid = server_pid(tmp_path / "server" / "chat.db")
        probe = GcProbe(probe_dir)
        host.wait_online(client, timeout=180)
        listed = client.get("/v1/agents", params={"limit": 100, "order": "asc"}).json()["data"]
        agent_id = next(a["id"] for a in listed if a["name"] == model)
        session_ids = []
        for index in range(SESSIONS):
            workspace = tmp_path / "workspaces" / f"s{index:02d}"
            workspace.mkdir(parents=True)
            created = client.post(
                "/v1/sessions",
                json={
                    "agent_id": agent_id,
                    "host_id": host.host_id,
                    "workspace": str(workspace),
                    "title": f"gc stream {index}",
                },
            )
            assert created.status_code in (200, 201), created.text
            session_ids.append(created.json()["id"])
        # One full turn per session launches its runner; then a short unmeasured stream.
        warm = asyncio.run(_drive(base_url, session_ids, seconds=WARMUP_S))
        assert all(turn.status == "idle" for turn in warm["turns"]), [
            (turn.session_id, turn.status) for turn in warm["turns"] if turn.status != "idle"
        ]
        idle_cores = idle_cpu_rate(pid, IDLE_WINDOW_S)

        edges: dict[str, Any] = {}

        def window_start() -> None:
            edges["rss0"] = _rss_mb(pid)
            edges["gc0"] = probe.snapshot(make_cycle=True, reset_max=True)
            edges["cpu0"] = process_tree_cpu_s(pid)
            edges["host0"] = process_tree_cpu_s(host.proc.pid)
            edges["perf"] = _PerfCounters(pid, tmp_path / "perf.csv")

        def window_end() -> None:
            edges["perf_counts"] = edges["perf"].stop()
            edges["cpu1"] = process_tree_cpu_s(pid)
            edges["host1"] = process_tree_cpu_s(host.proc.pid)
            edges["gc1"] = probe.snapshot()
            edges["rss1"] = _rss_mb(pid)

        run = asyncio.run(
            _drive(
                base_url, session_ids, seconds=WINDOW_S, on_start=window_start, on_end=window_end
            )
        )
        final = probe.snapshot(freeze_count=True)
        persisted = {sid: _assistant_texts(client, sid) for sid in session_ids}

    gc0, gc1 = edges["gc0"], edges["gc1"]
    gc_cpu_s = sum(gc1["cpu_s"]) - sum(gc0["cpu_s"])
    deltas = run["deltas"]
    turns: list[Turn] = run["turns"]
    latencies = sorted(turn.done - turn.sent for turn in turns if turn.done is not None)
    server_cpu_s = edges["cpu1"] - edges["cpu0"]
    host_cpu_s = edges["host1"] - edges["host0"]
    per_window = 60.0 / run["wall_s"]
    perf_counts: dict[str, float] = edges["perf_counts"]
    report = {
        "sessions": SESSIONS,
        "subscribers": SUBSCRIBERS_PER_SESSION,
        "window_s": round(run["wall_s"], 2),
        "turns": len(turns),
        "deltas": deltas,
        "deltas_per_s": round(deltas / run["wall_s"], 1),
        "gc_cpu_us_per_delta": round(gc_cpu_s * 1e6 / max(deltas, 1), 2),
        "gc_cpu_s": round(gc_cpu_s, 3),
        "full_gc_cpu_us_per_delta": round(
            (gc1["cpu_s"][2] - gc0["cpu_s"][2]) * 1e6 / max(deltas, 1), 2
        ),
        "gc_cpu_us_per_delta_by_generation": [
            round((gc1["cpu_s"][g] - gc0["cpu_s"][g]) * 1e6 / max(deltas, 1), 2) for g in range(3)
        ],
        "collections_by_generation": [gc1["count"][g] - gc0["count"][g] for g in range(3)],
        "gc_share_of_server_cpu": round(gc_cpu_s / server_cpu_s, 4) if server_cpu_s else None,
        "server_cpu_us_per_delta": round(server_cpu_s * 1e6 / max(deltas, 1), 2),
        "server_cpu_s": round(server_cpu_s, 3),
        "host_tree_cpu_us_per_delta": round(host_cpu_s * 1e6 / max(deltas, 1), 2),
        "server_instructions_per_delta": (
            round(perf_counts["instructions"] / max(deltas, 1))
            if "instructions" in perf_counts
            else None
        ),
        "server_cycles_per_delta": (
            round(perf_counts["cycles"] / max(deltas, 1)) if "cycles" in perf_counts else None
        ),
        "server_ipc": (
            round(perf_counts["instructions"] / perf_counts["cycles"], 3)
            if perf_counts.get("cycles") and "instructions" in perf_counts
            else None
        ),
        "gen2_count": gc1["count"][2] - gc0["count"][2],
        "gen2_pause_ms_per_60s": round(
            (gc1["pause_s"][2] - gc0["pause_s"][2]) * 1000 * per_window, 1
        ),
        "gen2_main_thread_pause_ms_per_60s": round(
            (gc1["main_thread_pause_s"][2] - gc0["main_thread_pause_s"][2]) * 1000 * per_window, 1
        ),
        "gen2_max_pause_ms": round(gc1["max_pause_s"][2] * 1000, 1),
        "collected": sum(gc1["collected"]) - sum(gc0["collected"]),
        "frozen": final.get("frozen"),
        "rss_start_mb": round(edges["rss0"], 1),
        "rss_end_mb": round(edges["rss1"], 1),
        "idle_cores": round(idle_cores, 4),
        "turn_p50_s": round(statistics.median(latencies), 2) if latencies else None,
        "turn_p95_s": round(latencies[int(0.95 * (len(latencies) - 1))], 2) if latencies else None,
        "loadavg": [round(value, 1) for value in os.getloadavg()],
    }
    print(f"[server-gc-cpu] {json.dumps(report)}")
    yield Measured(
        turns=turns,
        replies=replies,
        per_session_text=run["per_session_text"],
        persisted=persisted,
        deltas=deltas,
        wall_s=run["wall_s"],
        gc_cpu_s=gc_cpu_s,
        gc_start=gc0,
        gc_end=gc1,
        final=final,
        server_cpu_s=server_cpu_s,
        host_cpu_s=host_cpu_s,
        perf_counts=perf_counts,
        idle_cores=idle_cores,
        rss_start_mb=edges["rss0"],
        rss_end_mb=edges["rss1"],
        report=report,
    )


def test_every_turn_streams_its_scripted_reply_to_both_subscribers(measured: Measured) -> None:
    """Each turn completes with one scripted reply, delivered whole to both subscribers."""
    assert measured.turns, "no turns ran in the window"
    failed = [(turn.session_id, turn.status) for turn in measured.turns if turn.status != "idle"]
    assert not failed, f"turns that did not end idle: {failed}"
    used = [measured.replies.get(turn.text) for turn in measured.turns]
    assert None not in used, "a turn's streamed text is not one of the mock's replies"
    assert len(set(used)) == len(used), "a scripted reply was streamed twice"
    for texts in measured.per_session_text:
        assert texts[0], "a session streamed nothing in the window"
        assert all(text == texts[0] for text in texts), (
            "subscribers of one session saw different deltas"
        )
    words_per_reply = REPLY_WORDS + 1
    assert measured.deltas == len(measured.turns) * words_per_reply * SUBSCRIBERS_PER_SESSION


def test_streamed_replies_are_persisted(measured: Measured) -> None:
    """The session's stored assistant messages end with the replies its subscribers saw."""
    by_session: dict[str, list[str]] = {}
    for turn in measured.turns:
        by_session.setdefault(turn.session_id, []).append(turn.text)
    for session_id, streamed in by_session.items():
        stored = measured.persisted[session_id]
        assert stored[-len(streamed) :] == streamed, (
            f"{session_id} stored replies differ from the stream"
        )


def test_runtime_cyclic_garbage_is_still_collected(measured: Measured) -> None:
    """GC keeps freeing cycles made after startup; nothing turns collection off."""
    assert measured.gc_end["cycle_made"] is True
    assert measured.gc_end["cycle_freed"] is True, (
        "a reference cycle made after startup was never freed"
    )
    assert measured.report["collected"] > 0, "no cyclic garbage was collected during streaming"


def test_server_rss_stays_flat_while_streaming(measured: Measured) -> None:
    """Streaming after warmup does not grow the server's resident memory."""
    growth = measured.rss_end_mb - measured.rss_start_mb
    assert growth <= RSS_GROWTH_LIMIT_MB, (
        f"server RSS grew {growth:.1f} MB over the window "
        f"({measured.rss_start_mb:.1f} -> {measured.rss_end_mb:.1f} MB)"
    )


@requires_cpu_budgets
def test_streaming_server_full_gc_cpu_within_budget(measured: Measured) -> None:
    """Server CPU in full collections per delivered delta stays under the budget."""
    assert measured.deltas >= MIN_BUDGET_DELTAS, (
        f"only {measured.deltas} deltas delivered; {json.dumps(measured.report)}"
    )
    assert measured.report["gen2_count"] >= 1, (
        f"no full collection ran in the window; {json.dumps(measured.report)}"
    )
    full_gc_cpu_s = measured.gc_end["cpu_s"][2] - measured.gc_start["cpu_s"][2]
    per_delta = full_gc_cpu_s * 1e6 / measured.deltas
    assert per_delta <= FULL_GC_CPU_BUDGET_US_PER_DELTA, (
        f"server full-GC CPU {per_delta:.1f} us per delivered delta > budget "
        f"{FULL_GC_CPU_BUDGET_US_PER_DELTA} us; {json.dumps(measured.report)}"
    )


def test_gc_freeze_opt_out_leaves_startup_heap_tracked(tmp_path: Path) -> None:
    """With ``OMNIGENT_SERVER_GC_FREEZE=0`` the server freezes nothing at startup."""
    # The interpreter's own permanent generation, before any code runs.
    interpreter_frozen = int(
        subprocess.run(
            [sys.executable, "-c", "import gc; print(gc.get_freeze_count())"],
            capture_output=True,
            check=True,
            text=True,
        ).stdout
    )
    probe_dir = tmp_path / "gc-probe"
    probe_dir.mkdir()
    with isolated_local_server(
        tmp_path / "server",
        bootstrap=_GC_PROBE_BOOTSTRAP,
        env={_PROBE_ENV: str(probe_dir), "OMNIGENT_SERVER_GC_FREEZE": "0"},
    ) as base_url:
        httpx.get(f"{base_url}/health", timeout=10, trust_env=False).raise_for_status()
        frozen = GcProbe(probe_dir).snapshot(freeze_count=True)["frozen"]
    assert frozen == interpreter_frozen, f"{frozen} objects frozen with the opt-out set"
