"""JS coverage of a cold load: how much of the shipped JS runs before the sidebar
(or a session transcript) is visible. Usage: coverage.py [--dist DIR] [--session]"""
from __future__ import annotations
import argparse, asyncio, json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from playwright.async_api import async_playwright
from dev.benchmarks.e2e.webui.env import DEFAULT_DIST, WebUIEnvironment
from dev.benchmarks.e2e.webui.run import CHROMIUM, PROBE, wait_visible

async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", type=Path, default=DEFAULT_DIST)
    ap.add_argument("--out", type=Path, default=Path("/tmp/webui-coverage.json"))
    a = ap.parse_args()
    async with WebUIEnvironment(a.dist, with_runner=False) as env:
        agent = await env.ensure_agent("webui-bench")
        sid = await env.create_session(await env.agent_id(agent))
        await env.client.patch(f"/v1/sessions/{sid}", json={"title": "Coverage marker"})
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(executable_path=CHROMIUM, args=["--no-sandbox"])
            page = await browser.new_page()
            await page.add_init_script(PROBE)
            cdp = await page.context.new_cdp_session(page)
            await cdp.send("Profiler.enable")
            await cdp.send("Debugger.enable")
            sources: dict[str, str] = {}
            await cdp.send("Profiler.startPreciseCoverage", {"callCount": False, "detailed": True})
            await page.goto(f"{env.base_url}/", wait_until="commit")
            await wait_visible(page, "Coverage marker", 60_000)
            result = (await cdp.send("Profiler.takePreciseCoverage"))["result"]
            entries = []
            for script in result:
                if "/assets/" not in script["url"]:
                    continue
                src = (await cdp.send("Debugger.getScriptSource", {"scriptId": script["scriptId"]}))["scriptSource"]
                entries.append({"url": script["url"], "source": src, "functions": script["functions"]})
            total = used = 0
            rows = []
            for e in entries:
                if "/assets/" not in e["url"]:
                    continue
                size = len(e.get("source") or "")
                ranges = []
                for fn in e["functions"]:
                    for r in fn["ranges"]:
                        ranges.append((r["startOffset"], r["endOffset"], r["count"]))
                # Bytes covered by count>0 ranges minus nested count==0 ranges (approximation:
                # block coverage; uncovered nested blocks are subtracted).
                covered = bytearray(size)
                for s, t, c in sorted(ranges, key=lambda x: -(x[1] - x[0])):
                    val = 1 if c > 0 else 0
                    covered[s:t] = bytes([val]) * (t - s)
                u = sum(covered)
                total += size; used += u
                rows.append((e["url"].rsplit("/", 1)[-1], size, u))
            rows.sort(key=lambda r: -(r[1] - r[2]))
            out = {"scripts": len(rows), "total_bytes": total, "executed_bytes": used,
                   "executed_pct": round(100 * used / max(total, 1), 1),
                   "largest_unused": [{"file": f, "bytes": s, "executed": u} for f, s, u in rows[:20]]}
            a.out.write_text(json.dumps(out, indent=1))
            print(json.dumps(out, indent=1))
            await browser.close()

asyncio.run(main())
