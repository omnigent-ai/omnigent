"""CDP CPU profile of a web UI journey; aggregates self time by function and by file.

    uv run --no-sync dev/benchmarks/e2e/webui/profile.py --dist /tmp/webui-prof --journey stream --cpu 6

Use an unminified build (vite build --minify false) for readable function names.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))

from playwright.async_api import async_playwright, expect

from dev.benchmarks.e2e.webui.env import WebUIEnvironment, seed
from dev.benchmarks.e2e.webui.run import CHROMIUM, open_tab, stream_turn, token_prefix, wait_visible


def aggregate(profile: dict, top: int) -> dict:
    nodes = {n["id"]: n for n in profile["nodes"]}
    deltas = profile["timeDeltas"]
    self_us: Counter[int] = Counter()
    for sample, delta in zip(profile["samples"], deltas[1:] + [0], strict=False):
        self_us[sample] += delta
    by_fn: Counter[str] = Counter()
    by_file: Counter[str] = Counter()
    for node_id, us in self_us.items():
        frame = nodes[node_id]["callFrame"]
        url = frame["url"].rsplit("/", 1)[-1] or "(native)"
        name = frame["functionName"] or "(anonymous)"
        by_fn[f"{name} @ {url}:{frame['lineNumber'] + 1}"] += us
        by_file[url] += us
    # Inclusive time per app function (a frame counted once per stack).
    children: dict[int, list[int]] = {n["id"]: n.get("children", []) for n in profile["nodes"]}
    parent = {c: pid for pid, cs in children.items() for c in cs}
    inclusive: Counter[str] = Counter()
    for node_id, us in self_us.items():
        seen = set()
        cur: int | None = node_id
        while cur is not None:
            frame = nodes[cur]["callFrame"]
            url = frame["url"].rsplit("/", 1)[-1]
            name = frame["functionName"]
            # Skip vendor (minified react-dom etc.) and anonymous frames.
            if url and name and len(name) > 3 and not url.startswith(("streamdown-", "react-", "rolldown")):
                key = f"{name} @ {url}:{frame['lineNumber'] + 1}"
                if key not in seen:
                    seen.add(key)
                    inclusive[key] += us
            cur = parent.get(cur)
    total = sum(self_us.values())
    return {
        "top_inclusive_app": [(k, round(v / 1000)) for k, v in inclusive.most_common(top)],
        "total_ms": round(total / 1000),
        "top_functions": [(k, round(v / 1000)) for k, v in by_fn.most_common(top)],
        "top_files": [(k, round(v / 1000)) for k, v in by_file.most_common(top)],
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", type=Path, required=True)
    ap.add_argument("--journey", choices=["stream", "open", "switch"], default="stream")
    ap.add_argument("--cpu", type=float, default=6)
    ap.add_argument("--huge-turns", type=int, default=200)
    ap.add_argument("--prior-turns", type=int, default=0, help="stream turns before the profiled one")
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--out", type=Path, default=Path("/tmp/webui-profile.json"))
    args = ap.parse_args()
    async with WebUIEnvironment(args.dist) as env:
        fx = await seed(env, sidebar=60, huge_turns=args.huge_turns)
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=CHROMIUM, args=["--no-sandbox"])
            condition = {1: "none", 4: "cpu4x", 6: "cpu6x"}[int(args.cpu)]
            tab = await open_tab(browser, condition)
            page = tab.page
            await tab.cdp.send("Profiler.enable")
            await tab.cdp.send("Profiler.setSamplingInterval", {"interval": 200})
            if args.journey == "open":
                await tab.cdp.send("Profiler.start")
                await page.goto(f"{env.base_url}/c/{fx.huge}", wait_until="commit")
                await wait_visible(page, fx.huge_last, 180_000)
            elif args.journey == "switch":
                await page.goto(f"{env.base_url}/c/{fx.small}", wait_until="commit")
                await wait_visible(page, fx.small_last, 180_000)
                await page.get_by_text("Bench huge session", exact=True).first.click()
                await wait_visible(page, fx.huge_last, 180_000)
                await page.get_by_text("Bench small session", exact=True).first.click()
                await wait_visible(page, fx.small_last, 180_000)
                await page.wait_for_timeout(500)
                await tab.cdp.send("Profiler.start")
                await page.get_by_text("Bench huge session", exact=True).first.click()
                await wait_visible(page, fx.huge_last, 180_000)
            else:
                await page.goto(f"{env.base_url}/c/{fx.stream}", wait_until="commit")
                await expect(page.get_by_role("textbox", name="Message the agent", exact=True)).to_be_editable(timeout=180_000)
                await page.wait_for_timeout(2000)
                for i in range(args.prior_turns):
                    await stream_turn(tab, env, token_prefix(900 + i), 0.0, 180_000)
                await tab.cdp.send("Profiler.start")
                result = await stream_turn(tab, env, token_prefix(0), 0.01, 180_000)
                print(json.dumps({k: v for k, v in result.items() if k != "network"}))
            profile = (await tab.cdp.send("Profiler.stop"))["profile"]
            args.out.with_suffix(".cpuprofile").write_text(json.dumps(profile))
            summary = aggregate(profile, args.top)
            args.out.write_text(json.dumps(summary, indent=1))
            print(json.dumps(summary, indent=1))
            await browser.close()


if __name__ == "__main__":
    asyncio.run(main())
