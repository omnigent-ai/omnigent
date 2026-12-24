"""Turn the hops tap logs + client turn log into per-hop waterfalls.

    python -m dev.benchmarks.e2e.hops.analyze RUN_DIR [--md OUT.md] [--json OUT.json]

Every stamp is ``time.time_ns()`` from processes on one host. Offsets are from
the client's POST start (t0). Per-hop durations are differences between
consecutive markers; p50/p95 are over the measured turns of each label.
"""

from __future__ import annotations

import argparse
import collections
import glob
import json
import os
import statistics
from collections.abc import Callable
from typing import Any

Record = dict[str, Any]


def load(run_dir: str) -> tuple[dict[str, list[Record]], list[Record]]:
    procs: dict[str, list[Record]] = collections.defaultdict(list)
    for path in glob.glob(os.path.join(run_dir, "tap", "*.jsonl")):
        base = os.path.basename(path)
        role = base.split("-")[0]
        with open(path) as handle:
            lines = handle.read().splitlines()
        if not lines:
            continue
        head = json.loads(lines[0])
        if role == "runner" and "_runner.py" in str(head.get("argv")):
            role = "harness"
        if role == "mockbody":
            role = "mock"
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if "t" in rec and rec.get("k") != "sample":
                procs[role].append(rec)
    for recs in procs.values():
        recs.sort(key=lambda r: r["t"])
    with open(os.path.join(run_dir, "turns.json")) as handle:
        turns = json.load(handle)
    return procs, turns


class Turn:
    """Marker lookup for one client turn window."""

    def __init__(self, procs: dict[str, list[Record]], turn: Record) -> None:
        self.turn = turn
        self.t0 = turn["t0"]
        self.t_end = turn["t_end"]
        self.lo = self.t0 - 1_000_000
        self.hi = self.t_end + 2_000_000
        self.procs = {
            role: [r for r in recs if self.lo <= r["t"] <= self.hi] for role, recs in procs.items()
        }
        self.client = [
            {"k": "sse", "t": stamp, "ty": etype, "status": status}
            for stamp, etype, status in turn["events"]
        ]

    def first(
        self, role: str, kind: str, pred: Callable[[Record], bool] = lambda r: True, after=None
    ) -> Record | None:
        start = self.t0 if after is None else after
        recs = self.client if role == "client" else self.procs.get(role, [])
        for rec in recs:
            if rec["t"] >= start and rec.get("k") == kind and pred(rec):
                return rec
        return None

    def all(self, role: str, kind: str, pred: Callable[[Record], bool] = lambda r: True):
        recs = self.client if role == "client" else self.procs.get(role, [])
        return [r for r in recs if r.get("k") == kind and self.t0 <= r["t"] <= self.t_end and pred(r)]


def _is_events_post(rec: Record) -> bool:
    return rec.get("m") == "POST" and str(rec.get("p", "")).endswith("/events")


def _url_has(fragment: str) -> Callable[[Record], bool]:
    return lambda r: fragment in str(r.get("u", ""))


def _ty(name: str) -> Callable[[Record], bool]:
    return lambda r: r.get("ty") == name


def _status(name: str) -> Callable[[Record], bool]:
    return lambda r: r.get("ty") == "session.status" and r.get("status") == name


def text_markers(tr: Turn) -> list[tuple[str, int | None]]:
    """Ordered (marker, ns) list for a plain streamed-text turn."""
    m: list[tuple[str, int | None]] = []

    def add(name: str, rec: Record | None, field: str = "t") -> int | None:
        value = rec.get(field) if rec else None
        m.append((name, value))
        return value

    add("client POST sent", {"t": tr.t0})
    s_post = tr.first("server", "asgi", _is_events_post)
    t = add("server: POST /events handler entered", s_post)
    fwd = tr.first(
        "server", "http_out", lambda r: "//runner/" in r["u"] and r["u"].endswith("/events"), t
    )
    t = add("server: dispatch to runner (tunnel request) starts", fwd)
    r_in = tr.first("runner", "asgi", _is_events_post, t)
    t = add("runner: POST /events handler entered", r_in)
    h_req = tr.first("runner", "http_out", _url_has("harness.local"), t)
    t = add("runner: forwards to harness subprocess", h_req)
    h_in = tr.first("harness", "asgi", _is_events_post, t)
    t = add("harness: POST /events entered (executor start)", h_in)
    add("client: 202 for POST received", {"t": tr.turn["t_post_done"]})
    pol = tr.first("runner", "http_out", _url_has("policies/evaluate"), t)
    t = add("runner: pre-LLM policy check -> server HTTP starts", pol)
    add("server: policy handler entered", tr.first("server", "asgi", lambda r: "policies/evaluate" in r.get("p", ""), t))
    t = add("runner: policy verdict back", pol, "t1")
    verdict = tr.first("runner", "http_out", _url_has("harness.local"), t)
    t = add("runner: verdict forwarded to harness", verdict)
    xf = tr.first("harness", "sdk_transform", after=t)
    t = add("harness: openai SDK request-body transform starts", xf) or t
    t = add("harness: openai SDK request-body transform done", xf, "t1") or t
    llm = tr.first("harness", "http_out", _url_has("/v1/responses"), t)
    t = add("harness: LLM request sent", llm)
    add("mock LLM: request received", tr.first("mock", "asgi", lambda r: r.get("p") == "/v1/responses", t))
    tok = tr.first("mock", "mock_yield", after=t)
    t = add("mock LLM: first token bytes written", tok)
    rd = tr.first("runner", "rpub", _ty("response.output_text.delta"), t)
    t = add("runner: first delta published (from harness)", rd)
    fe = tr.first("runner", "fenc", lambda r: r.get("f") == "ResponseBodyFrame", t)
    t = add("runner: first delta tunnel frame encoded", fe)
    fd = tr.first("server", "fdec", lambda r: r.get("f") == "ResponseBodyFrame", t)
    t = add("server: first delta tunnel frame decoded", fd)
    fo = tr.first("server", "fanout", _ty("response.output_text.delta"), t)
    t = add("server: first delta fanned out", fo)
    cd = tr.first("client", "sse", _ty("response.output_text.delta"), t)
    t = add("client: first delta received (TTFT)", cd)
    rc = tr.first("runner", "rpub", _ty("response.completed"), rd["t"] if rd else t)
    t = add("runner: response.completed published", rc)
    ri = tr.first("runner", "rpub", _status("idle"), t)
    add("runner: session idle published", ri)
    od = tr.first("server", "fanout", _ty("response.output_item.done"), t)
    add("server: assistant item persisted+fanned out", od)
    sc = tr.first("server", "fanout", _ty("response.completed"), t)
    t = add("server: response.completed fanned out", sc)
    si = tr.first("server", "fanout", _status("idle"), t)
    t = add("server: idle fanned out", si)
    add("client: idle received (turn end)", {"t": tr.t_end})
    return m


def tool_markers(tr: Turn) -> list[tuple[str, int | None]]:
    """Ordered markers for a tool-call turn (LLM#1 tool call -> tool -> LLM#2 text)."""
    m: list[tuple[str, int | None]] = []

    def add(name: str, rec: Record | None, field: str = "t") -> int | None:
        value = rec.get(field) if rec else None
        m.append((name, value))
        return value

    add("client POST sent", {"t": tr.t0})
    t = add("server: POST /events handler entered", tr.first("server", "asgi", _is_events_post))
    t = add(
        "server: dispatch to runner starts",
        tr.first("server", "http_out", lambda r: "//runner/" in r["u"] and r["u"].endswith("/events"), t),
    )
    t = add("harness: POST /events entered", tr.first("harness", "asgi", _is_events_post, t))
    pol = tr.first("runner", "http_out", _url_has("policies/evaluate"), t)
    t = add("runner: pre-LLM policy check starts", pol)
    t = add("runner: policy verdict back", pol, "t1")
    t = add("harness: LLM#1 request sent", tr.first("harness", "http_out", _url_has("/v1/responses"), t))
    t = add("mock LLM: tool call bytes written", tr.first("mock", "mock_yield", lambda r: r.get("kind") == "tool", t))
    t = add("runner: function_call item published", tr.first("runner", "rpub", _ty("response.output_item.done"), t))
    mcp = tr.first("runner", "http_out", _url_has("/mcp"), t)
    t = add("runner: tool call -> server POST /mcp starts", mcp)
    t = add("server: /mcp handler entered", tr.first("server", "asgi", lambda r: str(r.get("p", "")).endswith("/mcp"), t))
    t = add("server: -> runner /mcp/execute (tunnel) starts", tr.first("server", "http_out", _url_has("/mcp/execute"), t))
    rx = tr.first("runner", "asgi", lambda r: str(r.get("p", "")).endswith("/mcp/execute"), t)
    t = add("runner: /mcp/execute entered (tool runs)", rx)
    t = add("runner: /mcp/execute done", rx, "t1")
    t = add("runner: server /mcp response back", mcp, "t1")
    t = add("runner: tool result forwarded to harness", tr.first("runner", "http_out", _url_has("harness.local"), t))
    xf = tr.first("harness", "sdk_transform", after=t)
    t = add("harness: openai SDK transform (LLM#2) starts", xf) or t
    t = add("harness: openai SDK transform (LLM#2) done", xf, "t1") or t
    t = add("harness: LLM#2 request sent", tr.first("harness", "http_out", _url_has("/v1/responses"), t))
    t = add("mock LLM: first text token written", tr.first("mock", "mock_yield", lambda r: r.get("kind") == "text", t))
    t = add("runner: first delta published", tr.first("runner", "rpub", _ty("response.output_text.delta"), t))
    t_first_delta = t
    t = add("server: first delta fanned out", tr.first("server", "fanout", _ty("response.output_text.delta"), t))
    t_rd = t_first_delta or t
    t = add("client: first delta received", tr.first("client", "sse", _ty("response.output_text.delta"), t))
    t = add("runner: response.completed published", tr.first("runner", "rpub", _ty("response.completed"), t_rd))
    t = add("server: idle fanned out", tr.first("server", "fanout", _status("idle"), t))
    add("client: idle received (turn end)", {"t": tr.t_end})
    return m


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[idx]


def waterfall(procs, turns, label: str, marker_fn) -> dict[str, Any]:
    rows: dict[str, dict[str, list[float]]] = collections.OrderedDict()
    counts = collections.Counter()
    per_turn_counts: list[dict[str, float]] = []
    selected = [t for t in turns if t["label"] == label]
    for turn in selected:
        tr = Turn(procs, turn)
        markers = marker_fn(tr)
        prev = None
        for name, value in markers:
            row = rows.setdefault(name, {"offset": [], "dur": []})
            if value is None:
                counts[name] += 1
                continue
            row["offset"].append((value - tr.t0) / 1e6)
            if prev is not None:
                row["dur"].append((value - prev) / 1e6)
            prev = value
        per_turn_counts.append(turn_counts(tr, turn))
    out_rows = []
    for name, row in rows.items():
        out_rows.append(
            {
                "hop": name,
                "offset_p50": _pct(row["offset"], 0.5),
                "offset_p95": _pct(row["offset"], 0.95),
                "dur_p50": _pct(row["dur"], 0.5),
                "dur_p95": _pct(row["dur"], 0.95),
                "n": len(row["offset"]),
                "missing": counts[name],
            }
        )
    agg_counts = {}
    if per_turn_counts:
        keys = sorted({k for c in per_turn_counts for k in c})
        agg_counts = {
            k: statistics.median([c.get(k, 0) for c in per_turn_counts]) for k in keys
        }
    return {"label": label, "turns": len(selected), "rows": out_rows, "counts": agg_counts}


def turn_counts(tr: Turn, turn: Record) -> dict[str, float]:
    """Per-turn tallies: HTTP requests, tunnel frames, SQL statements, sleeps, CPU."""
    c: dict[str, float] = {}
    c["turn_ms"] = (tr.t_end - tr.t0) / 1e6
    deltas_client = [e for e in tr.client if e["ty"] == "response.output_text.delta"]
    if deltas_client:
        c["ttft_ms"] = (deltas_client[0]["t"] - tr.t0) / 1e6
    c["client_sse_events"] = len(tr.client)
    for role in ("server", "runner", "harness", "mock"):
        c[f"{role}.http_in"] = len(tr.all(role, "asgi"))
        c[f"{role}.http_out"] = len(tr.all(role, "http_out"))
    c["tunnel_frames.server->runner"] = len(tr.all("server", "fenc"))
    c["tunnel_frames.runner->server"] = len(tr.all("runner", "fenc"))
    c["tunnel_bytes.runner->server"] = sum(r.get("n", 0) for r in tr.all("runner", "fenc"))
    sql = tr.all("server", "sql")
    c["server.sql_statements"] = len(sql)
    c["server.sql_writes"] = sum(1 for r in sql if r.get("v") in ("INSERT", "UPDATE", "DELETE"))
    c["server.sql_pragma"] = sum(1 for r in sql if r.get("v") == "PRAGMA")
    c["server.db_sessions(BEGIN|first PRAGMA)"] = sum(
        1 for r in sql if r.get("v") == "PRAGMA" and str(r.get("at", [""])[0]).endswith("1130:_configure_sqlite_session")
    )
    c["server.sql_time_ms"] = sum((r["t1"] - r["t"]) for r in sql) / 1e6
    c["server.fanout_events"] = len(tr.all("server", "fanout"))
    c["runner.published_events"] = len(tr.all("runner", "rpub"))
    # Per-delta: frames, DB writes between first and last delta fan-out.
    fo = tr.all("server", "fanout", _ty("response.output_text.delta"))
    rd = tr.all("runner", "rpub", _ty("response.output_text.delta"))
    if fo and rd:
        lo, hi = rd[0]["t"], fo[-1]["t"]
        c["deltas"] = len(rd)
        c["delta_window.runner_frames"] = len(
            [r for r in tr.all("runner", "fenc") if lo <= r["t"] <= hi]
        )
        c["delta_window.sql_writes"] = len(
            [r for r in sql if lo <= r["t"] <= hi and r.get("v") in ("INSERT", "UPDATE", "DELETE")]
        )
        c["delta_window.sql_statements"] = len([r for r in sql if lo <= r["t"] <= hi])
    for key, value in (turn.get("cpu_s") or {}).items():
        c[f"cpu_ms.{key}"] = value * 1000
    return c


def sleeps_on_path(procs, turns, labels) -> list[dict[str, Any]]:
    """Positive asyncio.sleep calls that ENDED inside a measured turn, by call site."""
    agg: dict[tuple[str, str], list[float]] = collections.defaultdict(list)
    n = 0
    for turn in turns:
        if turn["label"] not in labels:
            continue
        n += 1
        for role, recs in procs.items():
            for r in recs:
                if r.get("k") == "sleep" and turn["t0"] <= r.get("t1", 0) <= turn["t_end"]:
                    agg[(role, r["at"])].append(r["d"])
    rows = [
        {"role": role, "at": at, "per_turn": len(v) / max(n, 1), "delay_s": statistics.median(v)}
        for (role, at), v in agg.items()
    ]
    return sorted(rows, key=lambda r: -r["per_turn"])


def sql_by_caller(procs, turns, label) -> list[tuple[str, float]]:
    agg = collections.Counter()
    n = 0
    for turn in turns:
        if turn["label"] != label:
            continue
        n += 1
        for r in procs.get("server", []):
            if r.get("k") == "sql" and turn["t0"] <= r["t"] <= turn["t_end"] and r.get("v") != "PRAGMA":
                at = r.get("at") or ["?"]
                agg[f"{r['v']} {r['tb']} @ {at[0]}"] += 1
    return [(k, v / max(n, 1)) for k, v in agg.most_common(25)]


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def to_markdown(result: dict[str, Any]) -> str:
    lines = []
    for wf in result["waterfalls"]:
        lines.append(f"### {wf['label']} turn ({wf['turns']} turns)\n")
        lines.append("| # | hop (marker reached) | offset p50 ms | offset p95 | step p50 ms | step p95 | n |")
        lines.append("|---|---|---|---|---|---|---|")
        for index, row in enumerate(wf["rows"]):
            lines.append(
                f"| {index} | {row['hop']} | {_fmt(row['offset_p50'])} | {_fmt(row['offset_p95'])} | "
                f"{_fmt(row['dur_p50'])} | {_fmt(row['dur_p95'])} | {row['n']} |"
            )
        lines.append("\nPer-turn tallies (median):\n")
        lines.append("| metric | median |")
        lines.append("|---|---|")
        for key, value in wf["counts"].items():
            lines.append(f"| {key} | {value:.1f} |")
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_dir")
    parser.add_argument("--md")
    parser.add_argument("--json")
    args = parser.parse_args()
    procs, turns = load(args.run_dir)
    result = {
        "waterfalls": [
            waterfall(procs, turns, "text", text_markers),
            waterfall(procs, turns, "tool", tool_markers),
        ],
        "sleeps": sleeps_on_path(procs, turns, {"text", "tool"}),
        "sql_by_caller_text": sql_by_caller(procs, turns, "text"),
        "sql_by_caller_tool": sql_by_caller(procs, turns, "tool"),
    }
    ttft_path = os.path.join(args.run_dir, "ttft_journey.json")
    if os.path.exists(ttft_path):
        with open(ttft_path) as handle:
            raw = json.load(handle)
        result["ttft_journey"] = {}
        for key, samples in raw.items():
            result["ttft_journey"][key] = {
                "n": len(samples),
                "total_p50": _pct([s["total_ms"] for s in samples], 0.5),
                "total_p95": _pct([s["total_ms"] for s in samples], 0.95),
                "wait_idle_p50": _pct([s["wait_idle_ms"] for s in samples], 0.5),
                "wait_idle_p95": _pct([s["wait_idle_ms"] for s in samples], 0.95),
            }
    md = to_markdown(result)
    md += "\n### asyncio.sleep calls completing inside measured turns\n\n| role | call site | per turn | delay s |\n|---|---|---|---|\n"
    for row in result["sleeps"][:25]:
        md += f"| {row['role']} | {row['at']} | {row['per_turn']:.2f} | {row['delay_s']} |\n"
    md += "\n### Server SQL (non-PRAGMA) per text turn by caller\n\n| statement @ caller | per turn |\n|---|---|\n"
    for key, value in result["sql_by_caller_text"]:
        md += f"| {key} | {value:.1f} |\n"
    for key, tj in result.get("ttft_journey", {}).items():
        md += (
            f"\n### time_to_first_token journey reproduction: {key} (n={tj['n']})\n\n"
            f"total p50 {_fmt(tj['total_p50'])} ms / p95 {_fmt(tj['total_p95'])} ms; of which "
            f"_wait_idle p50 {_fmt(tj['wait_idle_p50'])} ms / p95 {_fmt(tj['wait_idle_p95'])} ms\n"
        )
    print(md)
    if args.md:
        with open(args.md, "w") as handle:
            handle.write(md)
    if args.json:
        with open(args.json, "w") as handle:
            json.dump(result, handle, indent=1)


if __name__ == "__main__":
    main()
