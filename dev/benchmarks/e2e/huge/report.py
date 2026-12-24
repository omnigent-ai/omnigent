"""Render markdown tables from the huge-benchmark raw JSON files.

    python -m dev.benchmarks.e2e.huge.report /mnt/project-files/perf-bench/huge/raw/
"""

from __future__ import annotations

import json
import sys
from pathlib import Path


def _kb(value: object) -> str:
    return f"{value / 1024:.0f}" if isinstance(value, (int, float)) else "-"


def _row(op: str, s: dict) -> str:
    if "error" in s:
        return f"| {op} | ERROR {s['error'][:60]} |"
    return (
        f"| {op} | {s.get('n')} | {s.get('p50_ms')} | {s.get('p95_ms')} | "
        f"{s.get('server_cpu_p50_ms', '-')} | {s.get('sql_statements', '-')} | "
        f"{s.get('sql_ms_p50', '-')} | {_kb(s.get('raw_bytes'))} | {_kb(s.get('gzip6_bytes'))} | "
        f"{s.get('content_encoding') or 'none'} |"
    )


_HEADER = (
    "| op | n | p50 ms | p95 ms | server CPU p50 ms | SQL stmts | SQL ms p50 | raw KB | gzip6 KB | served enc |\n"
    "|---|---|---|---|---|---|---|---|---|---|"
)


def main(raw_dir: str) -> None:
    raw = Path(raw_dir)
    for path in sorted(raw.glob("*.json")):
        doc = json.loads(path.read_text())
        if "results" in doc:  # turn scaling
            print(f"\n### {path.name}\n")
            print("| session | items | first turn ms | warm n | warm p50 ms | warm p95 ms | server CPU p50 ms | runner CPU p50 ms | SQL stmts/turn | LLM request KB |")
            print("|---|---|---|---|---|---|---|---|---|---|")
            for label, r in doc["results"].items():
                print(
                    f"| {label} | {r.get('seeded_items')} | {r['first_turn_ms']} | {r['n']} | {r['p50_ms']} | "
                    f"{r['p95_ms']} | {r['server_cpu_p50_ms']} | {r['runner_cpu_p50_ms']} | "
                    f"{r['sql_statements_p50']} | {_kb(r['llm_request_bytes_p50'])} |"
                )
            continue
        print(f"\n### {path.name} ({doc.get('database_uri')})\n")
        if "account" in doc:
            print("Account-level ops:\n")
            print(_HEADER)
            for op, s in doc["account"].items():
                if "headers_ms_p50" in s:
                    print(f"| {op} | {s['n']} | {s['p50_ms']} | {s['p95_ms']} | - | - | - | - | - | {s.get('content_encoding') or 'none'} |")
                else:
                    print(_row(op, s))
        for label, ops in (doc.get("sessions") or {}).items():
            print(f"\nSession `{label}` ({ops['items']} items):\n")
            print(_HEADER)
            for op, s in ops.items():
                if not isinstance(s, dict):
                    continue
                if "server_cpu_p50_ms" not in s:
                    print(f"| {op} | {s['n']} | {s['p50_ms']} | {s['p95_ms']} | - | - | - | - | - | - |")
                else:
                    print(_row(op, s))


if __name__ == "__main__":
    main(sys.argv[1])
