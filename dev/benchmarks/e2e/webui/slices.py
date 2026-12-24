"""Split a .cpuprofile into busy slices (>= --min-ms of continuous non-idle samples)
and list the top app frames (inclusive) per slice. Usage: slices.py file.cpuprofile"""
from __future__ import annotations
import argparse, json
from collections import Counter

ap = argparse.ArgumentParser()
ap.add_argument("profile")
ap.add_argument("--min-ms", type=float, default=50)
ap.add_argument("--top", type=int, default=8)
a = ap.parse_args()
p = json.load(open(a.profile))
nodes = {n["id"]: n for n in p["nodes"]}
parent = {c: n["id"] for n in p["nodes"] for c in n.get("children", [])}
idle = {nid for nid, n in nodes.items() if n["callFrame"]["functionName"] in ("(idle)", "(program)")}
t = p["startTime"]
slices, cur = [], None
for sample, delta in zip(p["samples"], p["timeDeltas"]):
    t += delta
    if sample in idle:
        if cur and (t - cur["end"]) > 4000:  # 4 ms gap ends a slice
            slices.append(cur); cur = None
        continue
    if cur is None:
        cur = {"start": t, "end": t, "samples": []}
    cur["end"] = t
    cur["samples"].append(sample)
if cur: slices.append(cur)
t0 = p["startTime"]
for s in slices:
    dur = (s["end"] - s["start"]) / 1000
    if dur < a.min_ms: continue
    inc = Counter()
    for sample in s["samples"]:
        seen, n = set(), sample
        while n is not None:
            f = nodes[n]["callFrame"]; url = f["url"].rsplit("/", 1)[-1]; name = f["functionName"]
            if url and name and len(name) > 3 and not url.startswith(("streamdown-", "react-", "rolldown")):
                k = f"{name}@{url.split('-')[0]}:{f['lineNumber']+1}"
                if k not in seen: seen.add(k); inc[k] += 1
            n = parent.get(n)
    n = len(s["samples"])
    print(f"[{(s['start']-t0)/1000:8.0f} ms] {dur:6.0f} ms  " + "; ".join(f"{k} {100*v//n}%" for k, v in inc.most_common(a.top)))
