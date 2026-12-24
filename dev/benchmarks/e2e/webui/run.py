"""Web UI end-to-end benchmark: production SPA in headless Chromium against a real
server + runner + mock LLM, under CPU throttling, slow networks and an outage.

    flock /tmp/perfbench.lock uv run --no-sync dev/benchmarks/e2e/webui/run.py \
        --out /mnt/project-files/perf-bench/webui/

Journeys (all timings are in-page performance.now(), i.e. renderer clock):
  cold_load     fresh context, navigate "/" -> sidebar session row visible
  warm_load     same context reload (HTTP cache warm) -> sidebar visible
  open_small    fresh context, navigate /c/<20-item session> -> last message visible
  open_huge     fresh context, navigate /c/<2,000+ item session> -> last message visible
  switch        in-app sidebar clicks between the two already-opened sessions
  stream        send in the composer -> first token painted -> last token -> turn done
  offline       stream with a 10 s offline window mid-stream (separate pass)
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import gzip
import json
import math
import re
import statistics
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

import httpx
from playwright.async_api import Browser, BrowserContext, Page, async_playwright, expect

from dev.benchmarks.e2e.webui.env import DEFAULT_DIST, Fixture, WebUIEnvironment, seed, set_title

PROBE = Path(__file__).with_name("probe.js").read_text()
CHROMIUM = "/opt/pw-browsers/chromium"

# CDP Network.emulateNetworkConditions: latency is per request RTT added by
# DevTools; throughput in bytes/s. DevTools throttling does not delay
# WebSocket frames after the handshake (documented limitation).
NETWORKS: dict[str, dict[str, Any] | None] = {
    "none": None,
    "fast3g": {"offline": False, "latency": 150, "downloadThroughput": 1.6e6 / 8, "uploadThroughput": 0.75e6 / 8},
    "rtt400": {"offline": False, "latency": 400, "downloadThroughput": 1.6e6 / 8, "uploadThroughput": 0.75e6 / 8},
}
CONDITIONS = {
    "none": (1, "none"),
    "cpu4x": (4, "none"),
    "cpu6x": (6, "none"),
    "fast3g": (1, "fast3g"),
    "rtt400": (1, "rtt400"),
}
STREAM_WORDS = 300
PARAGRAPH_WORDS = 40
VIEWPORT = {"width": 1440, "height": 900}


def token_prefix(index: int) -> str:
    letters = "".join(chr(ord("a") + (index // 26**k) % 26) for k in range(3))
    return f"q{letters}w"


def stream_text(prefix: str, words: int = STREAM_WORDS) -> str:
    """300 unique tokens in 40-word paragraphs (a typical streamed markdown answer)."""
    out = []
    for i in range(words):
        out.append(f"{prefix}{i:03d}")
        out.append("\n\n" if (i + 1) % PARAGRAPH_WORDS == 0 else " ")
    return "".join(out).strip()


def pct(values: list[float], q: float) -> float | None:
    values = sorted(v for v in values if v is not None)
    if not values:
        return None
    k = (len(values) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


class Tab:
    """A page with the probe, a CDP session, conditions, and a request log."""

    def __init__(self, context: BrowserContext, page: Page, cdp: Any, condition: str) -> None:
        self.context = context
        self.page = page
        self.cdp = cdp
        self.condition = condition
        self.requests: list[dict[str, Any]] = []
        self._t0 = time.perf_counter()
        page.on("request", self._on_request)
        page.on("requestfinished", self._on_finished)

    def _on_request(self, request: Any) -> None:
        self.requests.append(
            {
                "url": request.url,
                "method": request.method,
                "type": request.resource_type,
                "obj": request,
                "finished": False,
            }
        )

    def _on_finished(self, request: Any) -> None:
        for row in reversed(self.requests):
            if row["obj"] is request:
                row["finished"] = True
                break

    def mark(self) -> int:
        return len(self.requests)

    async def request_summary(self, since: int) -> dict[str, Any]:
        rows = self.requests[since:]
        by_type: Counter[str] = Counter()
        encoded = 0
        encodings: Counter[str] = Counter()
        api_bytes = 0
        for row in rows:
            by_type[row["type"]] += 1
            if not row["finished"]:
                continue
            try:
                sizes = await row["obj"].sizes()
                resp = await row["obj"].response()
                headers = await resp.all_headers() if resp else {}
            except Exception:
                continue
            body = sizes.get("responseBodySize", 0)
            encoded += body + sizes.get("responseHeadersSize", 0)
            if row["type"] in ("fetch", "xhr"):
                api_bytes += body
            if row["type"] in ("script", "stylesheet", "fetch", "document"):
                encodings[f"{row['type']}:{headers.get('content-encoding', 'identity')}"] += 1
        return {
            "requests": len(rows),
            "by_type": dict(by_type),
            "bytes_on_wire": encoded,
            "api_body_bytes": api_bytes,
            "encodings": dict(encodings),
        }

    async def set_network(self, offline: bool = False) -> None:
        cpu, net = CONDITIONS[self.condition]
        conditions = NETWORKS[net]
        if offline:
            base = conditions or {"latency": 0, "downloadThroughput": -1, "uploadThroughput": -1}
            await self.cdp.send("Network.emulateNetworkConditions", {**base, "offline": True})
        elif conditions:
            await self.cdp.send("Network.emulateNetworkConditions", conditions)
        else:
            await self.cdp.send(
                "Network.emulateNetworkConditions",
                {"offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1},
            )


async def open_tab(browser: Browser, condition: str, context: BrowserContext | None = None) -> Tab:
    context = context or await browser.new_context(viewport=VIEWPORT)
    await context.add_init_script(PROBE)
    page = await context.new_page()
    cdp = await context.new_cdp_session(page)
    await cdp.send("Network.enable")
    await cdp.send("Performance.enable")
    cpu, _ = CONDITIONS[condition]
    await cdp.send("Emulation.setCPUThrottlingRate", {"rate": cpu})
    tab = Tab(context, page, cdp, condition)
    await tab.set_network()
    return tab


RESOURCE_JS = """(since) => performance.getEntriesByType('resource')
  .filter(e => e.startTime >= since)
  .map(e => ({name: e.name, type: e.initiatorType, start: e.startTime, end: e.responseEnd,
              transfer: e.transferSize, encoded: e.encodedBodySize, decoded: e.decodedBodySize}))"""


def waves(entries: list[dict[str, Any]], until: float) -> int:
    """Upper bound on sequential request waves: longest chain of requests where each
    starts after the previous one finished, among requests finished before *until*."""
    done = sorted((e for e in entries if e["end"] and e["end"] <= until), key=lambda e: e["start"])
    depth: list[int] = []
    for i, entry in enumerate(done):
        best = 0
        for j in range(i):
            if done[j]["end"] <= entry["start"] and depth[j] > best:
                best = depth[j]
        depth.append(best + 1)
    return max(depth, default=0)


def resource_stats(entries: list[dict[str, Any]], until: float) -> dict[str, Any]:
    before = [e for e in entries if e["start"] <= until]
    by: dict[str, dict[str, int]] = {}
    for e in before:
        kind = e["type"] if e["type"] in ("script", "link", "fetch", "css", "xmlhttprequest") else "other"
        if e["name"].endswith(".js"):
            kind = "js"
        elif e["name"].endswith(".css"):
            kind = "css"
        row = by.setdefault(kind, {"count": 0, "transfer": 0, "encoded": 0, "decoded": 0})
        row["count"] += 1
        row["transfer"] += e["transfer"] or 0
        row["encoded"] += e["encoded"] or 0
        row["decoded"] += e["decoded"] or 0
    return {"requests_started": len(before), "by_kind": by, "waves": waves(entries, until)}


async def longtasks_between(page: Page, start: float, end: float) -> dict[str, Any]:
    tasks = await page.evaluate(
        "([s, e]) => __wb.longtasks.filter(t => t.start >= s && t.start <= e)", [start, end]
    )
    durations = [t["duration"] for t in tasks]
    return {
        "count": len(durations),
        "total_ms": round(sum(durations), 1),
        "max_ms": round(max(durations, default=0), 1),
        # Total blocking time: the part of each long task beyond 50 ms.
        "tbt_ms": round(sum(max(0.0, d - 50) for d in durations), 1),
    }


async def wait_visible(page: Page, marker: str, timeout_ms: int) -> float:
    found = await page.evaluate("([m, t]) => __wb.awaitVisible(m, t)", [marker, timeout_ms])
    if found is None:
        raise RuntimeError(f"marker {marker!r} not visible within {timeout_ms} ms")
    return float(found)


class DropProxy:
    """TCP proxy in front of the server so a "dropped connection" really severs
    established sockets (CDP offline emulation leaves open streams flowing)."""

    def __init__(self, upstream_port: int) -> None:
        self.upstream_port = upstream_port
        self.port = 0
        self.down = False
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.AbstractServer | None = None
        self.connections = 0

    async def __aenter__(self) -> DropProxy:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.sever()
        assert self._server is not None
        self._server.close()

    def sever(self) -> None:
        for writer in list(self._writers):
            writer.transport.abort()
        self._writers.clear()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.down:
            writer.transport.abort()
            return
        self.connections += 1
        try:
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self.upstream_port)
        except OSError:
            writer.transport.abort()
            return
        self._writers.update((writer, up_writer))

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            except (OSError, asyncio.IncompleteReadError):
                pass
            finally:
                dst.transport.abort() if self.down else dst.close()

        await asyncio.gather(pipe(reader, up_writer), pipe(up_reader, writer))
        self._writers.discard(writer)
        self._writers.discard(up_writer)


# ── journeys ──────────────────────────────────────────────────────────────


async def journey_load(browser: Browser, env: WebUIEnvironment, fx: Fixture, condition: str, timeout: int) -> tuple[dict, dict]:
    tab = await open_tab(browser, condition)
    try:
        await tab.page.goto(f"{env.base_url}/", wait_until="commit", timeout=timeout)
        sidebar = await wait_visible(tab.page, fx.sidebar_marker, timeout)
        paints = await tab.page.evaluate("() => __wb.paints")
        fcp = next((p["start"] for p in paints if p["name"] == "first-contentful-paint"), None)
        entries = await tab.page.evaluate(RESOURCE_JS, 0)
        cold = {
            "sidebar_ms": round(sidebar, 1),
            "fcp_ms": round(fcp, 1) if fcp else None,
            "before_fcp": resource_stats(entries, fcp or sidebar),
            "before_sidebar": resource_stats(entries, sidebar),
            "longtasks": await longtasks_between(tab.page, 0, sidebar),
            "network": await tab.request_summary(0),
        }
        await tab.page.wait_for_timeout(1000)
        mark = tab.mark()
        await tab.page.reload(wait_until="commit", timeout=timeout)
        sidebar_warm = await wait_visible(tab.page, fx.sidebar_marker, timeout)
        entries = await tab.page.evaluate(RESOURCE_JS, 0)
        warm = {
            "sidebar_ms": round(sidebar_warm, 1),
            "before_sidebar": resource_stats(entries, sidebar_warm),
            "longtasks": await longtasks_between(tab.page, 0, sidebar_warm),
            "network": await tab.request_summary(mark),
        }
        return cold, warm
    finally:
        await tab.context.close()


async def journey_open(browser: Browser, env: WebUIEnvironment, session_id: str, marker: str, condition: str, timeout: int) -> dict:
    tab = await open_tab(browser, condition)
    try:
        await tab.page.goto(f"{env.base_url}/c/{session_id}", wait_until="commit", timeout=timeout)
        visible = await wait_visible(tab.page, marker, timeout)
        entries = await tab.page.evaluate(RESOURCE_JS, 0)
        metrics = await tab.cdp.send("Performance.getMetrics")
        m = {x["name"]: x["value"] for x in metrics["metrics"]}
        return {
            "visible_ms": round(visible, 1),
            "resources": resource_stats(entries, visible),
            "longtasks": await longtasks_between(tab.page, 0, visible),
            "network": await tab.request_summary(0),
            "dom_nodes": int(m.get("Nodes", 0)),
            "js_heap_mb": round(m.get("JSHeapUsedSize", 0) / 1e6, 1),
            "script_ms": round(m.get("ScriptDuration", 0) * 1000),
            "layout_style_ms": round((m.get("LayoutDuration", 0) + m.get("RecalcStyleDuration", 0)) * 1000),
        }
    finally:
        await tab.context.close()


async def click_session(page: Page, title: str) -> None:
    await page.get_by_text(title, exact=True).first.click()


async def journey_switch(browser: Browser, env: WebUIEnvironment, fx: Fixture, condition: str, rounds: int, timeout: int) -> dict:
    tab = await open_tab(browser, condition)
    page = tab.page
    try:
        await page.goto(f"{env.base_url}/c/{fx.small}", wait_until="commit", timeout=timeout)
        await wait_visible(page, fx.small_last, timeout)
        await click_session(page, "Bench huge session")
        first_open_start = await page.evaluate("() => performance.now()")
        first_huge = await wait_visible(page, fx.huge_last, timeout) - first_open_start
        samples: dict[str, list[float]] = {"to_small": [], "to_huge": []}
        per: list[dict[str, Any]] = []
        for _ in range(rounds):
            for key, title, marker in (
                ("to_small", "Bench small session", fx.small_last),
                ("to_huge", "Bench huge session", fx.huge_last),
            ):
                await page.wait_for_timeout(300)
                mark = tab.mark()
                start = await page.evaluate("() => performance.now()")
                await click_session(page, title)
                visible = await wait_visible(page, marker, timeout)
                samples[key].append(round(visible - start, 1))
                entries = await page.evaluate(RESOURCE_JS, start)
                per.append(
                    {
                        "to": key,
                        "ms": round(visible - start, 1),
                        "waves": waves(entries, visible),
                        "longtasks": await longtasks_between(page, start, visible),
                        "network": await tab.request_summary(mark),
                    }
                )
        return {"first_in_app_open_huge_ms": round(first_huge, 1), "samples": samples, "detail": per}
    finally:
        await tab.context.close()


def frame_stats(frames: list[float]) -> dict[str, Any]:
    gaps = [b - a for a, b in zip(frames, frames[1:], strict=False)]
    dropped = sum(max(0, round(g / (1000 / 60)) - 1) for g in gaps)
    return {
        "frames": len(frames),
        "dropped": dropped,
        "max_gap_ms": round(max(gaps, default=0), 1),
        "p95_gap_ms": round(pct(gaps, 0.95) or 0, 1),
    }


async def tokens_rendered(page: Page, prefix: str) -> dict[str, Any]:
    text = await page.evaluate("() => document.body.innerText")
    counts = Counter(int(m) for m in re.findall(prefix + r"(\d{3})", text))
    missing = [i for i in range(STREAM_WORDS) if counts.get(i, 0) == 0]
    dup = sum(v - 1 for v in counts.values() if v > 1)
    return {"distinct": len(counts), "missing": len(missing), "duplicates": dup}


async def stream_turn(
    tab: Tab,
    env: WebUIEnvironment,
    prefix: str,
    chunk_delay: float,
    timeout: int,
    offline_at_token: int | None = None,
    offline_s: float = 10.0,
    proxy: DropProxy | None = None,
) -> dict[str, Any]:
    page = tab.page
    await env.configure_mock([{"text": stream_text(prefix), "stream": True, "chunk_delay": chunk_delay}])
    composer = page.get_by_role("textbox", name="Message the agent", exact=True)
    await expect(composer).to_be_editable(timeout=timeout)
    first, last = f"{prefix}000", f"{prefix}{STREAM_WORDS - 1:03d}"
    await page.evaluate(
        "([p, a, b]) => { __wb.watchTokens(p); __wb.watch([a, b]); __wb.startFrames(); }",
        [prefix, first, last],
    )
    await composer.fill(f"Please stream {prefix}")
    await page.wait_for_timeout(200)
    mark = tab.mark()
    sent = await page.evaluate("() => performance.now()")
    await composer.press("Enter")
    offline: dict[str, Any] = {}
    if offline_at_token is not None:
        await page.wait_for_function(f"() => __wb.maxToken >= {offline_at_token}", timeout=timeout)
        offline["went_offline_ms"] = await page.evaluate("() => performance.now()") - sent
        offline["tokens_painted_before"] = await page.evaluate("() => __wb.maxToken")
        await tab.set_network(offline=True)
        if proxy is not None:
            proxy.down = True
            proxy.sever()
        await asyncio.sleep(offline_s)
        offline["tokens_painted_during"] = await page.evaluate("() => __wb.maxToken")
        if proxy is not None:
            proxy.down = False
        await tab.set_network()
        offline["online_at"] = await page.evaluate("() => performance.now()")
        offline["stream_opens_before_online"] = await page.evaluate("() => __wb.streamOpens || 0")
    await page.wait_for_function(
        "() => __wb.markers[%s] && __wb.markers[%s].painted && !__wb.busy && __wb.busyTimeline.some(x => x[1])"
        % (json.dumps(last), json.dumps(last)),
        timeout=timeout,
    )
    await page.wait_for_timeout(300)
    probe = await page.evaluate(
        "() => ({markers: __wb.markers, busy: __wb.busyTimeline, frames: __wb.stopFrames(),"
        " tokens: __wb.tokenTimeline, tokenText: __wb.tokenText, net: __wb.netTokens,"
        " opens: __wb.streamOpens || 0, errors: __wb.streamErrors || 0})"
    )
    done_painted = next((t for t, busy in probe["busy"] if not busy and t > sent), None)
    first_painted = probe["markers"][first]["painted"] if probe["markers"].get(first) else None
    last_painted = probe["markers"][last]["painted"]
    net_first = probe["net"][0][0] if probe["net"] else None
    net_last = next((t for t, v in probe["net"] if v >= STREAM_WORDS - 1), None)
    tokens = probe["tokens"]
    # Paint lag: for each network arrival, delay until the DOM showed that token.
    lags = []
    for t_net, value in probe["net"]:
        shown = next((t for t, v in tokens if v >= value), None)
        if shown is not None:
            lags.append(shown - t_net)
    result = {
        "send_to_first_token_painted_ms": round(first_painted - sent, 1) if first_painted else None,
        "send_to_first_delta_network_ms": round(net_first - sent, 1) if net_first else None,
        "send_to_last_token_painted_ms": round(last_painted - sent, 1),
        "send_to_last_delta_network_ms": round(net_last - sent, 1) if net_last else None,
        "send_to_done_painted_ms": round(done_painted - sent, 1) if done_painted else None,
        "dom_text_updates": len(tokens),
        "mutated_text_chars_max": max(probe["tokenText"], default=0),
        "network_chunks_with_tokens": len(probe["net"]),
        "paint_lag_p50_ms": round(pct(lags, 0.5) or 0, 1),
        "paint_lag_p95_ms": round(pct(lags, 0.95) or 0, 1),
        "frames": frame_stats([f for f in probe["frames"] if f >= sent]),
        "longtasks": await longtasks_between(page, sent, done_painted or last_painted),
        "stream_reopens": probe["opens"],
        "rendered": await tokens_rendered(page, prefix),
        "network": await tab.request_summary(mark),
    }
    if offline:
        online_at = offline.pop("online_at")
        offline["online_to_last_token_painted_ms"] = round(last_painted - online_at, 1)
        offline["online_to_done_painted_ms"] = round(done_painted - online_at, 1) if done_painted else None
        offline["went_offline_ms"] = round(offline["went_offline_ms"], 1)
        result["offline"] = offline
    return result


async def fresh_stream_session(env: WebUIEnvironment, fx: Fixture, title: str) -> str:
    """A new runner-bound session, so transcripts do not grow across conditions."""
    sid = await env.create_bound_session(await env.agent_id(fx.agent))
    await set_title(env, sid, title)
    return sid


async def journey_stream(browser: Browser, env: WebUIEnvironment, fx: Fixture, condition: str, count: int, start_index: int, timeout: int) -> list[dict]:
    session_id = await fresh_stream_session(env, fx, f"Bench stream {condition}")
    tab = await open_tab(browser, condition)
    try:
        await tab.page.goto(f"{env.base_url}/c/{session_id}", wait_until="commit", timeout=timeout)
        await expect(tab.page.get_by_role("textbox", name="Message the agent", exact=True)).to_be_editable(timeout=timeout)
        await tab.page.wait_for_timeout(1500)
        out = []
        for i in range(count):
            out.append(await stream_turn(tab, env, token_prefix(start_index + i), 0.01, timeout))
        return out
    finally:
        await tab.context.close()


async def journey_offline(browser: Browser, env: WebUIEnvironment, fx: Fixture, chunk_delay: float, index: int, timeout: int, sever: bool) -> dict:
    tab = await open_tab(browser, "none")
    upstream = int(env.base_url.rsplit(":", 1)[1])
    proxy = DropProxy(upstream)
    await proxy.__aenter__()
    try:
        base = f"http://localhost:{proxy.port}" if sever else env.base_url
        session_id = await fresh_stream_session(env, fx, f"Bench offline {index}")
        await tab.page.goto(f"{base}/c/{session_id}", wait_until="commit", timeout=timeout)
        await expect(tab.page.get_by_role("textbox", name="Message the agent", exact=True)).to_be_editable(timeout=timeout)
        await tab.page.wait_for_timeout(1500)
        result = await stream_turn(
            tab, env, token_prefix(index), chunk_delay, timeout, offline_at_token=60,
            proxy=proxy if sever else None,
        )
        result["proxy_connections"] = proxy.connections
        return result
    finally:
        await tab.context.close()
        await proxy.__aexit__()


# ── API payload probe (outside the browser) ───────────────────────────────


async def api_payloads(env: WebUIEnvironment, fx: Fixture) -> list[dict[str, Any]]:
    rows = []
    async with httpx.AsyncClient(base_url=env.base_url, timeout=120) as client:
        for label, path in (
            ("items_huge_page", f"/v1/sessions/{fx.huge}/items?limit=100&order=desc"),
            ("items_small_page", f"/v1/sessions/{fx.small}/items?limit=100&order=desc"),
            ("session_huge", f"/v1/sessions/{fx.huge}?include_items=false&include_liveness=false&include_usage=false&refresh_state=true"),
            ("sessions_list", "/v1/sessions?order=desc&sort_by=updated_at&limit=30&visibility=mine&expand_families=true"),
        ):
            started = time.perf_counter()
            resp = await client.get(path, headers={"Accept-Encoding": "gzip, br"})
            elapsed = (time.perf_counter() - started) * 1000
            raw = resp.content
            rows.append(
                {
                    "label": label,
                    "status": resp.status_code,
                    "content_encoding": resp.headers.get("content-encoding", "identity"),
                    "raw_bytes": len(raw),
                    "gzip6_bytes": len(gzip.compress(raw, 6)),
                    "server_ms": round(elapsed, 1),
                }
            )
    return rows


# ── reporting ─────────────────────────────────────────────────────────────


def summarize(results: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []

    def add(journey: str, condition: str, metric: str, values: list[float]) -> None:
        values = [v for v in values if v is not None]
        if values:
            rows.append(
                {
                    "journey": journey,
                    "condition": condition,
                    "metric": metric,
                    "n": len(values),
                    "p50": round(pct(values, 0.5), 1),
                    "p95": round(pct(values, 0.95), 1),
                }
            )

    for condition, data in results["conditions"].items():
        add("cold_load", condition, "nav->sidebar ms", [s["sidebar_ms"] for s in data.get("cold_load", [])])
        add("cold_load", condition, "FCP ms", [s["fcp_ms"] for s in data.get("cold_load", [])])
        add("cold_load", condition, "waves before sidebar", [s["before_sidebar"]["waves"] for s in data.get("cold_load", [])])
        add("cold_load", condition, "TBT ms before sidebar", [s["longtasks"]["tbt_ms"] for s in data.get("cold_load", [])])
        add("warm_load", condition, "reload->sidebar ms", [s["sidebar_ms"] for s in data.get("warm_load", [])])
        for name in ("open_small", "open_huge"):
            add(name, condition, "nav->last msg ms", [s["visible_ms"] for s in data.get(name, [])])
            add(name, condition, "TBT ms", [s["longtasks"]["tbt_ms"] for s in data.get(name, [])])
            add(name, condition, "waves", [s["resources"]["waves"] for s in data.get(name, [])])
            add(name, condition, "requests", [s["network"]["requests"] for s in data.get(name, [])])
        for sw in data.get("switch", []):
            add("switch", condition, "first in-app open huge ms", [sw["first_in_app_open_huge_ms"]])
        add("switch", condition, "->small ms", [v for sw in data.get("switch", []) for v in sw["samples"]["to_small"]])
        add("switch", condition, "->huge ms", [v for sw in data.get("switch", []) for v in sw["samples"]["to_huge"]])
        st = data.get("stream", [])
        add("stream", condition, "send->first delta (network) ms", [s["send_to_first_delta_network_ms"] for s in st])
        add("stream", condition, "send->first token painted ms", [s["send_to_first_token_painted_ms"] for s in st])
        add("stream", condition, "send->last token painted ms", [s["send_to_last_token_painted_ms"] for s in st])
        add("stream", condition, "send->done painted ms", [s["send_to_done_painted_ms"] for s in st])
        add("stream", condition, "network->paint lag p50 ms", [s["paint_lag_p50_ms"] for s in st])
        add("stream", condition, "DOM text updates /300 tokens", [s["dom_text_updates"] for s in st])
        add("stream", condition, "long tasks during turn", [s["longtasks"]["count"] for s in st])
        add("stream", condition, "TBT ms during turn", [s["longtasks"]["tbt_ms"] for s in st])
        add("stream", condition, "dropped frames", [s["frames"]["dropped"] for s in st])
        add("stream", condition, "requests during turn", [s["network"]["requests"] for s in st])
    for label, data in results.get("offline", {}).items():
        add("offline", label, "online->last token painted ms", [s["offline"]["online_to_last_token_painted_ms"] for s in data])
        add("offline", label, "online->done painted ms", [s["offline"]["online_to_done_painted_ms"] for s in data])
        add("offline", label, "missing tokens", [s["rendered"]["missing"] for s in data])
        add("offline", label, "duplicate tokens", [s["rendered"]["duplicates"] for s in data])
    return rows


def markdown(results: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    out = [
        "# Web UI e2e benchmark (raw)",
        "",
        f"Generated {results['generated_at']}; Chromium {results['browser']}; fixture: "
        f"{results['fixture']['sidebar_sessions']} sessions, small {results['fixture']['small_items']} items, "
        f"huge {results['fixture']['huge_items']} items.",
        "",
        "| journey | condition | metric | n | p50 | p95 |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        out.append(f"| {r['journey']} | {r['condition']} | {r['metric']} | {r['n']} | {r['p50']} | {r['p95']} |")
    out += ["", "## API payloads (httpx, Accept-Encoding: gzip, br)", "", "| endpoint | encoding | raw bytes | gzip-6 bytes | ms |", "|---|---|---|---|---|"]
    for r in results.get("api_payloads", []):
        out.append(f"| {r['label']} | {r['content_encoding']} | {r['raw_bytes']} | {r['gzip6_bytes']} | {r['server_ms']} |")
    return "\n".join(out) + "\n"


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", type=Path, default=DEFAULT_DIST)
    ap.add_argument("--out", type=Path, default=Path("/tmp/webui-bench/"))
    ap.add_argument("--sidebar", type=int, default=60)
    ap.add_argument("--huge-turns", type=int, default=200)
    ap.add_argument("--conditions", default=",".join(CONDITIONS))
    ap.add_argument("--journeys", default="load,open,switch,stream,offline")
    ap.add_argument("-n", type=int, default=5, help="samples per journey per condition")
    ap.add_argument("--n-slow-network", type=int, default=3, help="samples for fast3g/rtt400")
    ap.add_argument("--switch-rounds", type=int, default=3)
    ap.add_argument("--offline-n", type=int, default=3)
    ap.add_argument("--timeout-ms", type=int, default=180_000)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    journeys = set(args.journeys.split(","))
    results: dict[str, Any] = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "conditions": {}, "args": {k: str(v) for k, v in vars(args).items()}}
    raw_path = args.out / "webui-raw.json"

    def save() -> None:
        raw_path.write_text(json.dumps(results, indent=1))
        rows = summarize(results)
        (args.out / "webui-summary.md").write_text(markdown(results, rows))

    async with WebUIEnvironment(args.dist) as env:
        started = time.time()
        fx = await seed(env, sidebar=args.sidebar, huge_turns=args.huge_turns)
        results["fixture"] = dataclasses.asdict(fx)
        results["seed_s"] = round(time.time() - started, 1)
        results["api_payloads"] = await api_payloads(env, fx)
        print("seeded", results["seed_s"], "s", json.dumps(results["api_payloads"]), flush=True)
        stream_index = 0
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=CHROMIUM, args=["--no-sandbox"])
            results["browser"] = browser.version
            for condition in args.conditions.split(","):
                data: dict[str, list] = results["conditions"].setdefault(condition, {})
                n = args.n_slow_network if CONDITIONS[condition][1] != "none" else args.n
                for i in range(n):
                    if "load" in journeys:
                        cold, warm = await journey_load(browser, env, fx, condition, args.timeout_ms)
                        data.setdefault("cold_load", []).append(cold)
                        data.setdefault("warm_load", []).append(warm)
                        print(condition, "load", cold["sidebar_ms"], warm["sidebar_ms"], flush=True)
                    if "open" in journeys:
                        for name, sid, marker in (("open_small", fx.small, fx.small_last), ("open_huge", fx.huge, fx.huge_last)):
                            sample = await journey_open(browser, env, sid, marker, condition, args.timeout_ms)
                            data.setdefault(name, []).append(sample)
                            print(condition, name, sample["visible_ms"], flush=True)
                    save()
                if "switch" in journeys:
                    for _ in range(max(1, n // 2)):
                        sw = await journey_switch(browser, env, fx, condition, args.switch_rounds, args.timeout_ms)
                        data.setdefault("switch", []).append(sw)
                        print(condition, "switch", sw["first_in_app_open_huge_ms"], sw["samples"], flush=True)
                if "stream" in journeys:
                    samples = await journey_stream(browser, env, fx, condition, n, stream_index, args.timeout_ms)
                    stream_index += n
                    data.setdefault("stream", []).extend(samples)
                    for s in samples:
                        print(condition, "stream", s["send_to_first_token_painted_ms"], s["send_to_done_painted_ms"], s["rendered"], flush=True)
                save()
            if "offline" in journeys:
                # done_during_outage: 300 deltas x 10 ms finish while offline.
                # resumes_after_outage: 300 deltas x 50 ms (15 s) still streaming at reconnect.
                # sever=True: TCP proxy aborts open sockets + CDP offline (real drop).
                # cdp_offline_only: DevTools offline emulation alone (open streams survive).
                for label, delay, sever in (
                    ("severed_done_during_outage", 0.01, True),
                    ("severed_resumes_after_outage", 0.05, True),
                    ("cdp_offline_only", 0.05, False),
                ):
                    for _ in range(args.offline_n):
                        sample = await journey_offline(browser, env, fx, delay, stream_index, args.timeout_ms, sever)
                        stream_index += 1
                        results.setdefault("offline", {}).setdefault(label, []).append(sample)
                        print("offline", label, json.dumps(sample["offline"]), sample["rendered"], flush=True)
                        save()
            await browser.close()
    save()
    print((args.out / "webui-summary.md").read_text())


if __name__ == "__main__":
    asyncio.run(main())
