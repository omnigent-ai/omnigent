"""Network-condition benchmark: RTT sweep, per-hop attribution, dropped connections.

Every hop that crosses a real network in production (client, runner, host)
runs through a :class:`~.fault_proxy.FaultProxy`. Usage::

    uv run --no-sync python -m dev.benchmarks.e2e.network.run --phase all \\
        --samples 15 --out /mnt/project-files/perf-bench/network/

Phases:
- ``latency``: each op at RTT 0/20/80/200 ms on all proxied hops; reports the
  slope (ms added per ms RTT) = sequential round trips on the critical path.
- ``attribution``: the same turn ops at one RTT on the client hop only and on the
  runner+host hops only, to say which hop owns the round trips.
- ``trace``: one warm turn at 100 ms RTT with per-chunk proxy traces.
- ``drops``: black-hole / RST the runner and host hops around a warm session.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import statistics
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

import httpx

from dev.benchmarks.omnigent.environment import _sse_session_status
from dev.benchmarks.omnigent.journeys import ALL_JOURNEYS, run_latency
from dev.benchmarks.omnigent.measure import RunResult

from .environment import NetworkBenchEnvironment

_PROMPT = "Say hello."
_REPLY = "Hello there, this is a mock benchmark reply."
_STOCK_OPS = (
    "get_session",
    "list_sessions",
    "load_conversation_history",
    "warm_turn",
    "time_to_first_token",
    "interrupt",
    "session_cold_start",
)
_OPEN_STREAM_OPS = ("post_ack", "ttft_open_stream", "turn_open_stream")
_TURN_OPS = (
    "warm_turn",
    "time_to_first_token",
    "interrupt",
    "session_cold_start",
    *_OPEN_STREAM_OPS,
)
_PROXIED_HOPS = ["client", "runner", "host"]


# ── open-stream ops (UI keeps one SSE stream; time only the per-turn path) ──


class StreamTap:
    """Holds one session SSE stream open and surfaces (event, status) pairs."""

    def __init__(self, env: NetworkBenchEnvironment, session_id: str) -> None:
        self.env = env
        self.session_id = session_id
        self.events: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self.seen_running = False

    async def start(self) -> None:
        connected = asyncio.Event()

        async def _read() -> None:
            etype = ""
            assert self.env.client is not None
            async with self.env.client.stream(
                "GET", f"/v1/sessions/{self.session_id}/stream", timeout=None
            ) as resp:
                connected.set()
                async for line in resp.aiter_lines():
                    if line.startswith("event:"):
                        etype = line[6:].strip()
                    elif line.startswith("data:"):
                        status = _sse_session_status(line[5:].strip())
                        await self.events.put((etype, status))

        self._task = asyncio.create_task(_read())
        await asyncio.wait_for(connected.wait(), 60)

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(BaseException):
                await self._task

    def drain(self) -> None:
        self.seen_running = False
        while not self.events.empty():
            self.events.get_nowait()

    async def post(self) -> None:
        assert self.env.client is not None
        resp = await self.env.client.post(
            f"/v1/sessions/{self.session_id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": _PROMPT}]},
            },
        )
        resp.raise_for_status()

    async def wait_for(self, until: str, timeout: float = 120) -> None:
        deadline = time.monotonic() + timeout
        while True:
            etype, status = await asyncio.wait_for(
                self.events.get(), max(0.01, deadline - time.monotonic())
            )
            if status in ("running", "waiting"):
                self.seen_running = True
            if status == "failed":
                raise RuntimeError("turn failed")
            if until == "first_delta" and etype in (
                "response.output_text.delta",
                "response.output_item.done",
            ):
                return
            if status == "idle" and self.seen_running:
                return


async def _new_tap(env: NetworkBenchEnvironment) -> StreamTap:
    name = await env.ensure_agent()
    await env.set_mock_fallback(_REPLY, stream=True)
    agent_id = await env.agent_id(name)
    session_id = await env.create_bound_session(agent_id)
    await env.drive_turn(session_id, _PROMPT)
    tap = StreamTap(env, session_id)
    await tap.start()
    return tap


async def run_open_stream_op(
    env: NetworkBenchEnvironment, op: str, samples: int, warmup: int = 2
) -> RunResult:
    """``post_ack``: POST /events response. ``ttft_open_stream``: POST -> first
    delta. ``turn_open_stream``: POST -> idle. All on an already-open stream."""
    result = RunResult()
    tap = await _new_tap(env)
    try:
        for i in range(warmup + samples):
            tap.drain()
            start = time.perf_counter()
            try:
                await tap.post()
                acked = time.perf_counter()
                if op == "ttft_open_stream":
                    await tap.wait_for("first_delta")
                done = time.perf_counter()
                # Always let the turn settle before the next sample (untimed).
                await tap.wait_for("idle")
                if op == "turn_open_stream":
                    done = time.perf_counter()
            except Exception as exc:  # noqa: BLE001
                if i >= warmup:
                    result.record_failure(repr(exc)[:120])
                continue
            if i >= warmup:
                end = acked if op == "post_ack" else done
                result.latencies_ms.append((end - start) * 1000)
    finally:
        await tap.stop()
    return result


async def measure_op(env: NetworkBenchEnvironment, op: str, samples: int) -> RunResult:
    if op in _OPEN_STREAM_OPS:
        return await run_open_stream_op(env, op, samples)
    journey = ALL_JOURNEYS[op]
    warmup = 1 if op == "session_cold_start" else 2
    return await run_latency(journey, env, iterations=samples, warmup=warmup)


def _summ(result: RunResult) -> dict[str, Any]:
    lat = sorted(result.latencies_ms)
    return {
        "n": len(lat),
        "p50": round(statistics.median(lat), 1) if lat else None,
        "p95": round(result.percentile(95), 1) if lat else None,
        "mean": round(statistics.fmean(lat), 1) if lat else None,
        "failures": result.failures,
        "http_requests_per_op": (
            round(result.http_requests / len(lat), 2) if result.http_requests and lat else None
        ),
        "routes": result.route_requests,
        "raw_ms": [round(x, 1) for x in result.latencies_ms],
    }


def _slope(points: list[tuple[float, float]]) -> float | None:
    if len(points) < 2:
        return None
    xs, ys = zip(*points, strict=True)
    mx, my = statistics.fmean(xs), statistics.fmean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    return round(sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / den, 2)


def _set_rtt(env: NetworkBenchEnvironment, per_hop: dict[str, float]) -> None:
    for hop in _PROXIED_HOPS:
        env.hub.set_link([hop], rtt_ms=per_hop.get(hop, 0.0))


# ── phases ───────────────────────────────────────────────────


async def phase_latency(
    env: NetworkBenchEnvironment, rtts: list[float], samples: int, ops: list[str]
) -> dict[str, Any]:
    table: dict[str, dict[str, Any]] = {op: {} for op in ops}
    for rtt in rtts:
        _set_rtt(env, dict.fromkeys(_PROXIED_HOPS, rtt))
        await asyncio.sleep(0.2)
        for op in ops:
            res = _summ(await measure_op(env, op, samples))
            table[op][str(int(rtt))] = res
            print(
                f"[latency] rtt={rtt:>4} {op:28s} p50={res['p50']} p95={res['p95']} "
                f"n={res['n']} fail={res['failures']}",
                flush=True,
            )
    for by_rtt in table.values():
        pts = [(float(r), v["p50"]) for r, v in by_rtt.items() if v["p50"] is not None]
        by_rtt["slope_p50"] = _slope(pts)
    _set_rtt(env, {})
    return table


async def phase_attribution(
    env: NetworkBenchEnvironment, rtt: float, samples: int, ops: list[str]
) -> dict[str, Any]:
    scenarios = {
        "none": {},
        "client_only": {"client": rtt},
        "runner_host_only": {"runner": rtt, "host": rtt},
    }
    out: dict[str, Any] = {"rtt_ms": rtt}
    for label, per_hop in scenarios.items():
        _set_rtt(env, per_hop)
        await asyncio.sleep(0.2)
        out[label] = {}
        for op in ops:
            res = _summ(await measure_op(env, op, samples))
            out[label][op] = res
            print(
                f"[attr] {label:18s} {op:28s} p50={res['p50']} n={res['n']} "
                f"fail={res['failures']}",
                flush=True,
            )
    for op in ops:
        base = out["none"][op]["p50"]
        for label in ("client_only", "runner_host_only"):
            p50 = out[label][op]["p50"]
            if base is not None and p50 is not None:
                out[label][op]["rtts_added"] = round((p50 - base) / rtt, 2)
    _set_rtt(env, {})
    return out


async def phase_trace(env: NetworkBenchEnvironment, rtt: float) -> dict[str, Any]:
    """Record per-chunk timelines on each hop for one open-stream turn."""
    tap = await _new_tap(env)
    _set_rtt(env, dict.fromkeys(_PROXIED_HOPS, rtt))
    try:
        for _ in range(2):  # warm
            tap.drain()
            await tap.post()
            await tap.wait_for("idle")
        tap.drain()
        for proxy in env.hub.proxies.values():
            proxy.trace = []
        t0 = time.monotonic()
        await tap.post()
        t_ack = time.monotonic()
        await tap.wait_for("first_delta")
        t_first = time.monotonic()
        await tap.wait_for("idle")
        t_idle = time.monotonic()
        traces = {}
        for name, proxy in env.hub.proxies.items():
            traces[name] = [
                {"t_ms": round((t - t0) * 1000, 1), "conn": c, "dir": d, "bytes": n, "head": h}
                for (t, c, d, n, h) in (proxy.trace or [])
            ]
            proxy.trace = None
    finally:
        _set_rtt(env, {})
        await tap.stop()
    return {
        "rtt_ms": rtt,
        "ack_ms": round((t_ack - t0) * 1000, 1),
        "first_delta_ms": round((t_first - t0) * 1000, 1),
        "idle_ms": round((t_idle - t0) * 1000, 1),
        "traces": traces,
    }


async def phase_trace_cold(env: NetworkBenchEnvironment, rtt: float) -> dict[str, Any]:
    """Per-chunk timelines on each hop for one session_cold_start sample."""
    name = await env.ensure_agent()
    await env.set_mock_fallback(_REPLY, stream=True)
    agent_id = await env.agent_id(name)
    # One untimed cold start absorbs first-launch costs.
    warm = await env.cold_start_first_delta(agent_id, _PROMPT)
    await env.stop_session_runner(warm)
    _set_rtt(env, dict.fromkeys(_PROXIED_HOPS, rtt))
    await asyncio.sleep(0.5)
    for proxy in env.hub.proxies.values():
        proxy.trace = []
    t0 = time.monotonic()
    session_id = await env.cold_start_first_delta(agent_id, _PROMPT)
    total = time.monotonic() - t0
    traces = {}
    for name, proxy in env.hub.proxies.items():
        traces[name] = [
            {"t_ms": round((t - t0) * 1000, 1), "conn": c, "dir": d, "bytes": n, "head": h}
            for (t, c, d, n, h) in (proxy.trace or [])
        ]
        proxy.trace = None
    _set_rtt(env, {})
    with contextlib.suppress(Exception):
        await env.stop_session_runner(session_id)
    return {"rtt_ms": rtt, "total_ms": round(total * 1000, 1), "traces": traces}


async def phase_restart_history(
    env: NetworkBenchEnvironment, sizes: list[int], rtts: list[float], samples: int
) -> dict[str, Any]:
    """session_cold_restart on sessions holding N history items, at several RTTs.

    The relaunched runner pages history 100 items per sequential request, so
    this measures how cold-restart latency scales with N x RTT.
    """
    agent_id = await _agent(env)
    out: dict[str, Any] = {}
    for size in sizes:
        session_id = await env.create_hosted_session(agent_id)
        await env.drive_turn(session_id, _PROMPT)
        _set_rtt(env, {})
        await env.seed_items(session_id, size)
        await env.drive_turn(session_id, _PROMPT)
        out[str(size)] = {}
        for rtt in rtts:
            _set_rtt(env, dict.fromkeys(_PROXIED_HOPS, rtt))
            result = RunResult()
            routes: dict[str, int] = {}
            for _ in range(samples):
                await env.stop_session_runner(session_id)
                before = await env.server_request_snapshot()
                start = time.perf_counter()
                try:
                    await env.cold_restart_first_delta(session_id, _PROMPT)
                except Exception as exc:  # noqa: BLE001
                    result.record_failure(repr(exc)[:120])
                    continue
                result.latencies_ms.append((time.perf_counter() - start) * 1000)
                after = await env.server_request_snapshot()
                for route, count in after.routes.items():
                    delta = count - before.routes.get(route, 0)
                    if delta > 0 and "server-metrics" not in route:
                        routes[route] = routes.get(route, 0) + delta
                await env._wait_idle(session_id)
            summary = _summ(result)
            summary["routes_per_op"] = {
                k: round(v / max(1, result.n_success), 1) for k, v in sorted(routes.items())
            }
            out[str(size)][str(int(rtt))] = summary
            item_reqs = summary["routes_per_op"].get("GET /v1/sessions/{session_id}/items")
            print(
                f"[restart] items={size} rtt={rtt} p50={summary['p50']} n={summary['n']} "
                f"items_reqs/op={item_reqs} fail={summary['failures']}",
                flush=True,
            )
        _set_rtt(env, {})
        with contextlib.suppress(Exception):
            await env.stop_session_runner(session_id)
        for value in out[str(size)].values():
            value.pop("routes", None)
        pts = [(float(r), v["p50"]) for r, v in out[str(size)].items() if v["p50"] is not None]
        out[str(size)]["slope_p50"] = _slope(pts)
    return out


async def phase_tool_turn(
    env: NetworkBenchEnvironment, tool_counts: list[int], rtts: list[float], samples: int
) -> dict[str, Any]:
    """POST -> idle on an open stream for a turn whose model makes K tool calls.

    Each scripted step calls ``sys_os_read``; the per-step slope shows how many
    sequential runner<->server round trips one tool step costs.
    """
    tap = await _new_tap(env)
    out: dict[str, Any] = {}
    try:
        for count in tool_counts:
            out[str(count)] = {}
            for rtt in rtts:
                _set_rtt(env, dict.fromkeys(_PROXIED_HOPS, rtt))
                result = RunResult()
                routes: dict[str, int] = {}
                for i in range(samples + 1):
                    script: list[dict[str, object]] = [
                        {
                            "tool_calls": [
                                {
                                    "call_id": f"call_{i}_{step}",
                                    "name": "sys_os_read",
                                    "arguments": json.dumps({"path": "bench_tool_target.txt"}),
                                }
                            ]
                        }
                        for step in range(count)
                    ]
                    script.append({"text": _REPLY, "stream": True})
                    await env.configure_mock(script)
                    tap.drain()
                    before = await env.server_request_snapshot()
                    start = time.perf_counter()
                    try:
                        await tap.post()
                        await tap.wait_for("idle")
                    except Exception as exc:  # noqa: BLE001
                        if i:
                            result.record_failure(repr(exc)[:120])
                        continue
                    elapsed = (time.perf_counter() - start) * 1000
                    after = await env.server_request_snapshot()
                    if i:  # first sample is warmup
                        result.latencies_ms.append(elapsed)
                        for route, value in after.routes.items():
                            delta = value - before.routes.get(route, 0)
                            if delta > 0 and "server-metrics" not in route:
                                routes[route] = routes.get(route, 0) + delta
                summary = _summ(result)
                summary.pop("routes", None)
                summary["routes_per_op"] = {
                    k: round(v / max(1, result.n_success), 1) for k, v in sorted(routes.items())
                }
                out[str(count)][str(int(rtt))] = summary
                print(
                    f"[tools] k={count} rtt={rtt} p50={summary['p50']} n={summary['n']} "
                    f"routes={summary['routes_per_op']} fail={summary['failures']}",
                    flush=True,
                )
            pts = [(float(r), v["p50"]) for r, v in out[str(count)].items() if v["p50"]]
            out[str(count)]["slope_p50"] = _slope(pts)
    finally:
        _set_rtt(env, {})
        with contextlib.suppress(Exception):
            await env.configure_mock([])
        await tap.stop()
    return out


async def _open_session_page(page: Any, url: str, turns: int) -> None:
    from playwright.async_api import expect

    await page.goto(url, wait_until="domcontentloaded")
    composer = page.get_by_role("textbox", name="Message the agent", exact=True)
    await expect(composer).to_be_editable(timeout=60_000)
    await expect(page.get_by_text(f"Review complete {turns - 1}.", exact=True)).to_be_visible(
        timeout=60_000
    )


async def phase_browser(
    env: NetworkBenchEnvironment, rtts: list[float], samples: int
) -> dict[str, Any]:
    """Open a populated session in Chromium through the ``browser`` hop.

    ``cold``: fresh context (empty cache). ``warm``: new tab in a context that
    already loaded the app (immutable assets cached). Timed from navigation to
    the last transcript item visible and the composer editable (the end
    condition of dev/benchmarks/ui). No CPU throttle. HTTP/1.1 (plain server).
    """
    from playwright.async_api import async_playwright

    from dev.benchmarks.ui.run import _TRANSCRIPT_TURNS, seed_conversation

    session_id = await seed_conversation(env)
    url = f"{env.hub.url('browser')}/c/{session_id}"
    chrome = Path("/opt/pw-browsers/chromium-1243/chrome-linux64/chrome")
    out: dict[str, Any] = {"session_items": _TRANSCRIPT_TURNS * 2}
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(executable_path=chrome if chrome.exists() else None)
        try:
            for variant in ("cold", "warm"):
                out[variant] = {}
                for rtt in rtts:
                    env.hub.set_link(["browser"], rtt_ms=rtt)
                    result = RunResult()
                    requests: list[int] = []
                    api_requests: list[int] = []
                    warm_context = None
                    if variant == "warm":
                        warm_context = await browser.new_context(
                            viewport={"width": 1440, "height": 900}
                        )
                        prime = await warm_context.new_page()
                        await _open_session_page(prime, url, _TRANSCRIPT_TURNS)
                        await prime.close()
                    for i in range(samples + 1):
                        context = warm_context or await browser.new_context(
                            viewport={"width": 1440, "height": 900}
                        )
                        page = await context.new_page()
                        seen: list[str] = []
                        page.on("request", lambda req, seen=seen: seen.append(req.url))
                        start = time.perf_counter()
                        try:
                            await _open_session_page(page, url, _TRANSCRIPT_TURNS)
                            elapsed = (time.perf_counter() - start) * 1000
                            if i:
                                result.latencies_ms.append(elapsed)
                                requests.append(len(seen))
                                api_requests.append(sum(1 for u in seen if "/v1/" in u))
                        except Exception as exc:  # noqa: BLE001
                            if i:
                                result.record_failure(repr(exc)[:160])
                        finally:
                            await page.close()
                            if warm_context is None:
                                await context.close()
                    if warm_context is not None:
                        await warm_context.close()
                    summary = _summ(result)
                    summary.pop("routes", None)
                    summary["requests_per_open"] = (
                        statistics.median(requests) if requests else None
                    )
                    summary["api_requests_per_open"] = (
                        statistics.median(api_requests) if api_requests else None
                    )
                    out[variant][str(int(rtt))] = summary
                    print(
                        f"[browser] {variant} rtt={rtt} p50={summary['p50']} "
                        f"p95={summary['p95']} n={summary['n']} "
                        f"reqs={summary['requests_per_open']} "
                        f"api={summary['api_requests_per_open']} fail={summary['failures']}",
                        flush=True,
                    )
                pts = [(float(r), v["p50"]) for r, v in out[variant].items() if v.get("p50")]
                out[variant]["slope_p50"] = _slope(pts)
        finally:
            env.hub.set_link(["browser"], rtt_ms=0)
            await browser.close()
    return out


# ── drops ────────────────────────────────────────────────────
#
# Fault targets. Host-launched runners reach the server through the host proxy
# (they inherit the host's server URL), so faults pick connections by class:
#   runner  -> the session's host-launched runner only (tunnel + HTTP)
#   host    -> the host daemon's tunnel only
#   machine -> host + its runners (a laptop losing Wi-Fi)
#   cli_runner -> the boot runner bound by PATCH (no host), on its own proxy
_TARGETS: dict[str, tuple[list[str], list[str] | None]] = {
    "runner": (["host"], ["runner"]),
    "host": (["host"], ["host"]),
    "machine": (["host"], None),
    "cli_runner": (["runner"], None),
}


def _fault(env: NetworkBenchEnvironment, target: str, mode: str) -> None:
    names, classes = _TARGETS[target]
    if mode == "rst":
        env.hub.reset_all(names, classes=classes)
    else:
        env.hub.blackhole(names, None, classes=classes)


def _restore(env: NetworkBenchEnvironment, target: str, *, then_reset: bool) -> None:
    names, classes = _TARGETS[target]
    env.hub.restore(names, classes=classes, then_reset=then_reset)


async def _session_runner_online(env: NetworkBenchEnvironment, session_id: str) -> bool:
    assert env.client is not None
    try:
        resp = await env.client.get(f"/v1/sessions/{session_id}", timeout=5)
        return resp.status_code == 200 and resp.json().get("runner_online") is True
    except (httpx.HTTPError, ValueError):
        return False


async def _host_online(env: NetworkBenchEnvironment) -> bool:
    assert env.client is not None
    try:
        resp = await env.client.get("/v1/hosts", timeout=5)
        for host in resp.json().get("hosts", []):
            if host.get("host_id") == env.host_id:
                return host.get("status") == "online"
    except (httpx.HTTPError, ValueError):
        pass
    return False


class _Watch:
    """Polls a reachability predicate every 50 ms; records state transitions."""

    def __init__(self, probe: Callable[[], Awaitable[bool]], t0: float) -> None:
        self.probe = probe
        self.t0 = t0
        self.transitions: list[tuple[float, bool]] = []
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        last: bool | None = None
        while True:
            state = await self.probe()
            if state != last:
                self.transitions.append((round(time.monotonic() - self.t0, 2), state))
                last = state
            await asyncio.sleep(0.05)

    def summary(self, fault_at: float, restore_at: float) -> dict[str, Any]:
        offline = [ts for ts, st in self.transitions if not st and ts >= fault_at]
        if not offline:
            return {"server_saw_offline_after_fault_s": None, "online_after_restore_s": 0.0}
        back = [ts for ts, st in self.transitions if st and ts > offline[0]]
        return {
            "server_saw_offline_after_fault_s": round(offline[0] - fault_at, 2),
            "online_after_restore_s": round(back[0] - restore_at, 2) if back else None,
        }

    async def stop(self) -> None:
        self._task.cancel()
        with contextlib.suppress(BaseException):
            await self._task


async def _timed_turn(env: NetworkBenchEnvironment, session_id: str, cap: float) -> dict[str, Any]:
    start = time.monotonic()
    try:
        await asyncio.wait_for(env.drive_turn(session_id, _PROMPT, timeout=cap), cap + 5)
        return {"outcome": "completed", "s": round(time.monotonic() - start, 2)}
    except TimeoutError:
        return {"outcome": "hung", "s": round(time.monotonic() - start, 2)}
    except Exception as exc:  # noqa: BLE001
        return {"outcome": f"failed: {exc!r}"[:160], "s": round(time.monotonic() - start, 2)}


async def _agent(env: NetworkBenchEnvironment) -> str:
    name = await env.ensure_agent()
    await env.set_mock_fallback(_REPLY, stream=True)
    return await env.agent_id(name)


async def _warm_session(env: NetworkBenchEnvironment, target: str) -> str:
    agent_id = await _agent(env)
    if target == "cli_runner":
        session_id = await env.create_bound_session(agent_id)
    else:
        session_id = await env.create_hosted_session(agent_id)
    await env.drive_turn(session_id, _PROMPT)
    return session_id


async def _cleanup_session(env: NetworkBenchEnvironment, target: str, session_id: str) -> None:
    if target != "cli_runner":
        with contextlib.suppress(Exception):
            await env.stop_session_runner(session_id)


async def _wait_until(probe: Callable[[], Awaitable[bool]], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and not await probe():
        await asyncio.sleep(0.2)


async def drop_idle(
    env: NetworkBenchEnvironment, target: str, mode: str, seconds: float, cap: float = 150
) -> dict[str, Any]:
    """Fault a warm session's runner path with no turn in flight; time recovery.

    *mode*: ``rst``; ``blackhole`` (TCP survives); ``blackhole_then_rst``
    (connections die at restore, like a NAT/Wi-Fi change).
    """
    session_id = await _warm_session(env, target)
    t0 = time.monotonic()
    watch = _Watch(lambda: _session_runner_online(env, session_id), t0)
    await asyncio.sleep(0.3)
    fault_at = time.monotonic() - t0
    _fault(env, target, mode)
    if mode != "rst":
        await asyncio.sleep(seconds)
        _restore(env, target, then_reset=(mode == "blackhole_then_rst"))
    restore_at = time.monotonic() - t0
    turn = await _timed_turn(env, session_id, cap)
    await _wait_until(lambda: _session_runner_online(env, session_id), 30)
    await asyncio.sleep(0.2)
    await watch.stop()
    await _cleanup_session(env, target, session_id)
    return {
        "target": target,
        "mode": mode,
        "seconds": seconds,
        "turn_sent_at_restore": turn,
        **watch.summary(fault_at, restore_at),
        "transitions": watch.transitions,
        "restore_at_s": round(restore_at, 2),
    }


async def drop_inflight(
    env: NetworkBenchEnvironment, target: str, mode: str, seconds: float, cap: float = 150
) -> dict[str, Any]:
    """Fault while a turn waits on the LLM; the LLM answers during the fault.

    Reports whether the in-flight turn completes, fails, or hangs.
    """
    session_id = await _warm_session(env, target)
    gated = await env.start_gated_turn(session_id)
    t0 = time.monotonic()
    watch = _Watch(lambda: _session_runner_online(env, session_id), t0)
    fault_at = 0.0
    _fault(env, target, mode)
    await asyncio.sleep(0.3)
    await env._mock_post("/gate/release", {})
    if mode != "rst":
        await asyncio.sleep(max(0.0, seconds - 0.3))
        _restore(env, target, then_reset=(mode == "blackhole_then_rst"))
    restore_at = time.monotonic() - t0
    try:
        await asyncio.wait_for(gated.idle.wait(), cap)
        settle: float | None = round(time.monotonic() - t0 - restore_at, 2)
        outcome = "failed: " + json.dumps(gated.outcome) if gated.outcome else "settled_idle"
    except TimeoutError:
        settle, outcome = None, f"hung>{cap}s"
    assert env.client is not None
    snap_json = (await env.client.get(f"/v1/sessions/{session_id}")).json()
    items = snap_json.get("items", [])
    reply_present = any("mock benchmark reply" in json.dumps(i) for i in items[-4:])
    with contextlib.suppress(Exception):
        await env.configure_mock([])
    gated.reader.cancel()
    await _wait_until(lambda: _session_runner_online(env, session_id), 30)
    await watch.stop()
    follow_up = await _timed_turn(env, session_id, 60)
    await _cleanup_session(env, target, session_id)
    return {
        "target": target,
        "mode": mode,
        "seconds": seconds,
        "inflight_outcome": outcome,
        "inflight_settled_after_restore_s": settle,
        "reply_persisted": reply_present,
        "session_status": snap_json.get("status"),
        "last_task_error": snap_json.get("last_task_error"),
        **watch.summary(fault_at, restore_at),
        "follow_up_turn": follow_up,
        "transitions": watch.transitions,
        "restore_at_s": round(restore_at, 2),
    }


async def drop_post_during(
    env: NetworkBenchEnvironment, target: str, seconds: float, cap: float = 200
) -> dict[str, Any]:
    """The user sends a message 2 s into a black-hole of *seconds*."""
    session_id = await _warm_session(env, target)
    t0 = time.monotonic()
    watch = _Watch(lambda: _session_runner_online(env, session_id), t0)
    _fault(env, target, "blackhole")
    await asyncio.sleep(2)
    turn_task = asyncio.create_task(_timed_turn(env, session_id, cap))
    await asyncio.sleep(seconds - 2)
    _restore(env, target, then_reset=False)
    restore_at = time.monotonic() - t0
    turn = await turn_task
    await _wait_until(lambda: _session_runner_online(env, session_id), 30)
    await watch.stop()
    await _cleanup_session(env, target, session_id)
    return {
        "target": target,
        "seconds": seconds,
        "turn": turn,
        "turn_done_relative_to_restore_s": round(turn["s"] + 2 - restore_at, 2),
        **watch.summary(0.0, restore_at),
        "transitions": watch.transitions,
        "restore_at_s": round(restore_at, 2),
    }


async def _cold_start(env: NetworkBenchEnvironment, cap: float) -> dict[str, Any]:
    agent_id = await _agent(env)
    start = time.monotonic()
    session_id = None
    try:
        session_id = await asyncio.wait_for(
            env.cold_start_first_delta(agent_id, _PROMPT, timeout=cap), cap + 5
        )
        res: dict[str, Any] = {"outcome": "first_token", "s": round(time.monotonic() - start, 2)}
    except TimeoutError:
        res = {"outcome": "hung", "s": round(time.monotonic() - start, 2)}
    except Exception as exc:  # noqa: BLE001
        res = {"outcome": f"failed: {exc!r}"[:160], "s": round(time.monotonic() - start, 2)}
    if session_id is not None:
        with contextlib.suppress(Exception):
            await env.stop_session_runner(session_id)
    return res


async def drop_host(
    env: NetworkBenchEnvironment, mode: str, seconds: float, cap: float = 150
) -> dict[str, Any]:
    """Fault the host tunnel only; time host-online and a new-session cold start.

    ``cold_start_during``: a new session is created 1 s into the black-hole.
    """
    t0 = time.monotonic()
    watch = _Watch(lambda: _host_online(env), t0)
    await asyncio.sleep(0.3)
    fault_at = time.monotonic() - t0
    during = None
    if mode == "rst":
        _fault(env, "host", "rst")
    else:
        _fault(env, "host", "blackhole")
        if mode == "cold_start_during":
            await asyncio.sleep(1)
            during_task = asyncio.create_task(_cold_start(env, cap))
            await asyncio.sleep(max(0.0, seconds - 1))
        else:
            await asyncio.sleep(seconds)
        _restore(env, "host", then_reset=(mode == "blackhole_then_rst"))
        if mode == "cold_start_during":
            during = await during_task
    restore_at = time.monotonic() - t0
    after = await _cold_start(env, cap)
    await _wait_until(lambda: _host_online(env), 30)
    await watch.stop()
    return {
        "target": "host",
        "mode": mode,
        "seconds": seconds,
        "cold_start_during": during,
        "cold_start_sent_at_restore": after,
        **watch.summary(fault_at, restore_at),
        "transitions": watch.transitions,
        "restore_at_s": round(restore_at, 2),
    }


async def phase_drops(
    env: NetworkBenchEnvironment, reps: int, long_s: float, very_long_s: float
) -> dict[str, Any]:
    out: dict[str, list[Any]] = {}

    async def rec(key: str, coro: Awaitable[dict[str, Any]]) -> None:
        try:
            res = await coro
        except Exception as exc:  # noqa: BLE001
            res = {"harness_error": repr(exc)[:300]}
        out.setdefault(key, []).append(res)
        brief = {k: v for k, v in res.items() if k != "transitions"}
        print(f"[drops] {key}: {json.dumps(brief)}", flush=True)
        await _wait_until(lambda: _host_online(env), 60)

    long_key = f"{int(long_s)}s"
    for _ in range(reps):
        await rec("runner_idle_rst", drop_idle(env, "runner", "rst", 0))
        await rec("runner_idle_blackhole_5s", drop_idle(env, "runner", "blackhole", 5))
        await rec("runner_inflight_rst", drop_inflight(env, "runner", "rst", 0))
        await rec("runner_inflight_blackhole_5s", drop_inflight(env, "runner", "blackhole", 5))
        await rec("machine_idle_rst", drop_idle(env, "machine", "rst", 0))
        await rec("cli_runner_idle_rst", drop_idle(env, "cli_runner", "rst", 0))
        await rec("host_rst", drop_host(env, "rst", 0))
        await rec("host_blackhole_5s", drop_host(env, "blackhole", 5))
    for _ in range(max(1, reps - 1)):
        await rec(
            f"runner_idle_blackhole_{long_key}", drop_idle(env, "runner", "blackhole", long_s)
        )
        await rec(
            f"runner_idle_blackhole_then_rst_{long_key}",
            drop_idle(env, "runner", "blackhole_then_rst", long_s),
        )
        await rec(
            f"runner_inflight_blackhole_{long_key}",
            drop_inflight(env, "runner", "blackhole", long_s),
        )
        await rec(
            f"runner_post_during_blackhole_{long_key}", drop_post_during(env, "runner", long_s)
        )
        await rec(
            f"machine_idle_blackhole_then_rst_{long_key}",
            drop_idle(env, "machine", "blackhole_then_rst", long_s),
        )
        await rec(f"host_blackhole_{long_key}", drop_host(env, "blackhole", long_s))
        await rec(
            f"host_cold_start_during_blackhole_{long_key}",
            drop_host(env, "cold_start_during", long_s),
        )
    if very_long_s > 0:
        key = f"{int(very_long_s)}s"
        await rec(
            f"runner_post_during_blackhole_{key}", drop_post_during(env, "runner", very_long_s)
        )
        await rec(
            f"runner_inflight_blackhole_{key}",
            drop_inflight(env, "runner", "blackhole", very_long_s, cap=240),
        )
    return out


# ── main ─────────────────────────────────────────────────────


async def main(args: argparse.Namespace) -> None:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    phases = (
        args.phase.split(",")
        if args.phase != "all"
        else ["latency", "attribution", "trace", "drops"]
    )
    report: dict[str, Any] = {"args": vars(args), "started": time.time()}
    async with NetworkBenchEnvironment(with_runner=True, with_host=True) as env:
        ops = args.ops.split(",") if args.ops else [*_STOCK_OPS, *_OPEN_STREAM_OPS]
        if "latency" in phases:
            rtts = [float(x) for x in args.rtts.split(",")]
            report["latency"] = await phase_latency(env, rtts, args.samples, ops)
        if "attribution" in phases:
            attr_ops = [op for op in ops if op in _TURN_OPS]
            report["attribution"] = await phase_attribution(
                env, args.attr_rtt, args.attr_samples, attr_ops
            )
        if "trace" in phases:
            report["trace"] = await phase_trace(env, args.trace_rtt)
            report["trace_cold"] = await phase_trace_cold(env, args.trace_rtt)
        if "browser" in phases:
            report["browser"] = await phase_browser(
                env, [float(x) for x in args.rtts.split(",")], args.browser_samples
            )
        if "tool_turn" in phases:
            report["tool_turn"] = await phase_tool_turn(
                env,
                [int(x) for x in args.tool_counts.split(",")],
                [float(x) for x in args.history_rtts.split(",")],
                args.tool_samples,
            )
        if "restart_history" in phases:
            report["restart_history"] = await phase_restart_history(
                env,
                [int(x) for x in args.history_sizes.split(",")],
                [float(x) for x in args.history_rtts.split(",")],
                args.history_samples,
            )
        if "drops" in phases:
            report["drops"] = await phase_drops(
                env, args.drop_reps, args.long_drop_s, args.very_long_drop_s
            )
        report["proxy_stats"] = env.hub.stats()
    path = out_dir / f"network-{args.tag or '_'.join(phases)}.json"
    path.write_text(json.dumps(report, indent=1))
    print(f"wrote {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--phase", default="all")
    parser.add_argument("--ops", default="")
    parser.add_argument("--rtts", default="0,20,80,200")
    parser.add_argument("--samples", type=int, default=15)
    parser.add_argument("--attr-rtt", type=float, default=200.0)
    parser.add_argument("--attr-samples", type=int, default=10)
    parser.add_argument("--trace-rtt", type=float, default=100.0)
    parser.add_argument("--drop-reps", type=int, default=3)
    parser.add_argument("--long-drop-s", type=float, default=30.0)
    parser.add_argument("--very-long-drop-s", type=float, default=75.0)
    parser.add_argument("--history-sizes", default="0,500,2000")
    parser.add_argument("--history-rtts", default="0,80,200")
    parser.add_argument("--history-samples", type=int, default=5)
    parser.add_argument("--tool-counts", default="0,5")
    parser.add_argument("--tool-samples", type=int, default=8)
    parser.add_argument("--browser-samples", type=int, default=8)
    parser.add_argument("--tag", default="")
    parser.add_argument("--out", default="/mnt/project-files/perf-bench/network/")
    asyncio.run(main(parser.parse_args()))
