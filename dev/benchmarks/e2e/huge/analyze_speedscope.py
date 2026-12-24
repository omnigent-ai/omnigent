"""Summarize a py-spy speedscope file: top inclusive/self frames (non-idle samples).

    python -m dev.benchmarks.e2e.huge.analyze_speedscope FILE [--top 30] [--filter omnigent]
"""

from __future__ import annotations

import argparse
import json
from collections import Counter

_IDLE = ("select", "epoll", "poll", "_worker", "wait", "sleep", "acquire", "accept", "_run_once", "run", "get", "_drain", "watch")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("path")
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--filter", default="", help="only count frames whose file contains this")
    args = parser.parse_args()
    doc = json.load(open(args.path))
    frames = doc["shared"]["frames"]
    inclusive: Counter[str] = Counter()
    self_time: Counter[str] = Counter()
    total = 0
    for profile in doc["profiles"]:
        for sample, weight in zip(profile["samples"], profile["weights"]):
            if not sample:
                continue
            leaf = frames[sample[-1]]
            if leaf["name"].split(".")[-1] in _IDLE or any(i in leaf["name"] for i in ("epoll", "select")):
                continue
            total += weight
            seen = set()
            for idx in sample:
                f = frames[idx]
                key = f"{f['name']} ({f.get('file', '').split('site-packages/')[-1].split('omnigent/omnigent/')[-1]}:{f.get('line', '')})"
                if args.filter and args.filter not in f.get("file", ""):
                    continue
                if key not in seen:
                    inclusive[key] += weight
                    seen.add(key)
            lf = leaf
            self_time[f"{lf['name']} ({lf.get('file', '').split('site-packages/')[-1]}:{lf.get('line', '')})"] += weight
    print(f"non-idle samples: {total}")
    print("== inclusive")
    for key, w in inclusive.most_common(args.top):
        print(f"{100 * w / total:5.1f}%  {key}")
    print("== self")
    for key, w in self_time.most_common(args.top):
        print(f"{100 * w / total:5.1f}%  {key}")


if __name__ == "__main__":
    main()
