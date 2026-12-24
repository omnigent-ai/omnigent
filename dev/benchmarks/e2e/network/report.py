"""Render README.md from the network benchmark JSON files in a results dir.

    uv run --no-sync python -m dev.benchmarks.e2e.network.report /mnt/project-files/perf-bench/network/
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any


def _load(out: Path, tag: str) -> dict[str, Any] | None:
    path = out / f"network-{tag}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _latency_table(lat: dict[str, Any]) -> list[str]:
    rtts = sorted({k for v in lat.values() for k in v if k.isdigit()}, key=int)
    head = "| op | " + " | ".join(f"RTT {r} p50 / p95 (n)" for r in rtts) + " | slope (RTTs) |"
    lines = [head, "|---" * (len(rtts) + 2) + "|"]
    for op, by in lat.items():
        cells = []
        for r in rtts:
            v = by.get(r)
            cells.append(f"{v['p50']} / {v['p95']} ({v['n']})" if v and v["p50"] else "-")
        lines.append(f"| {op} | " + " | ".join(cells) + f" | **{by.get('slope_p50')}** |")
    return lines


def main(out: Path) -> None:
    lines = ["# Network benchmark: RTT sweep, per-hop attribution, dropped connections", ""]
    lat = _load(out, "latency")
    if lat:
        lines += ["## RTT sweep (all proxied hops at the RTT) -- MEASURED", ""]
        lines += _latency_table(lat["latency"]) + [""]
    attr = _load(out, "attribution")
    if attr:
        a = attr["attribution"]
        lines += [f"## Hop attribution at RTT {a['rtt_ms']} ms -- MEASURED", ""]
        lines += ["| op | base p50 | client-only RTTs | runner+host-only RTTs |", "|---|---|---|---|"]
        for op, v in a["none"].items():
            c = a["client_only"][op].get("rtts_added")
            r = a["runner_host_only"][op].get("rtts_added")
            lines.append(f"| {op} | {v['p50']} | {c} | {r} |")
        lines.append("")
    for tag in ("browser", "tool_turn", "restart_history"):
        data = _load(out, tag)
        if not data:
            continue
        lines += [f"## {tag} -- MEASURED", "", "```"]
        body = data[tag]
        for key, val in body.items():
            if isinstance(val, dict):
                for sub, v in val.items():
                    if isinstance(v, dict):
                        extra = v.get("requests_per_open") or v.get("routes_per_op", "")
                        lines.append(f"{key} rtt={sub}: p50={v['p50']} p95={v['p95']} n={v['n']} {extra}")
                    else:
                        lines.append(f"{key} {sub}={v}")
            else:
                lines.append(f"{key}={val}")
        lines += ["```", ""]
    drops = _load(out, "drops")
    if drops:
        lines += ["## Dropped connections -- MEASURED", ""]
        for key, runs in drops["drops"].items():
            lines.append(f"### {key}")
            for run in runs:
                brief = {k: v for k, v in run.items() if k != "transitions"}
                lines.append(f"- `{json.dumps(brief)}`")
            lines.append("")
    (out / "README.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
