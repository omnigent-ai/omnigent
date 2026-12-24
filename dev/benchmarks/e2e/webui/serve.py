"""Boot the fixture and keep it up (exploration): writes /tmp/webui-serve.json."""
from __future__ import annotations
import argparse, asyncio, dataclasses, json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
from dev.benchmarks.e2e.webui.env import DEFAULT_DIST, WebUIEnvironment, seed

async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sidebar", type=int, default=10)
    ap.add_argument("--huge-turns", type=int, default=20)
    a = ap.parse_args()
    async with WebUIEnvironment(DEFAULT_DIST) as env:
        t = time.time()
        fx = await seed(env, sidebar=a.sidebar, huge_turns=a.huge_turns)
        out = {"base": env.base_url, "mock": env.mock_url, "tmp": str(env._tmp), **dataclasses.asdict(fx)}
        Path("/tmp/webui-serve.json").write_text(json.dumps(out, indent=1))
        print("ready", round(time.time() - t, 1), json.dumps(out), flush=True)
        await asyncio.sleep(10**7)
asyncio.run(main())
