"""py-spy the runner process tree during warm turns on a huge-history session.

Reuses a DB prepared by ``bench_turn.py`` (sessions + persisted mock port).

    flock /tmp/perfbench.lock uv run --no-sync python -m dev.benchmarks.e2e.huge.profile_turn \
        --database-uri sqlite:////tmp/huge/turn.db --session-id <id> \
        --py-spy /tmp/huge/spyvenv/bin/py-spy --out /mnt/project-files/perf-bench/huge/profiles/turn_small20000
"""

from __future__ import annotations

import argparse
import asyncio
import subprocess
from pathlib import Path

from dev.benchmarks.e2e.huge.bench_turn import _REPLY, PersistentArtifactsEnv, _artifact_dir


async def run(args: argparse.Namespace) -> None:
    async with PersistentArtifactsEnv(
        with_runner=True,
        database_uri=args.database_uri,
        artifact_dir=_artifact_dir(args.database_uri),
    ) as env:
        await env.set_mock_fallback(_REPLY)
        assert env.client is not None and env._runner_proc is not None
        bound = await env.client.patch(
            f"/v1/sessions/{args.session_id}", json={"runner_id": env.runner_id}
        )
        bound.raise_for_status()
        await env.drive_turn(args.session_id, "warm up")
        spies = []
        for target, pid in (("runner", env._runner_proc.pid), ("server", env._server_proc.pid)):
            out = Path(f"{args.out}.{target}.speedscope.json")
            spies.append(
                subprocess.Popen(
                    [args.py_spy, "record", "-p", str(pid), "--subprocesses", "-r", "100",
                     "-f", "speedscope", "-o", str(out)]
                )
            )
        await asyncio.sleep(1.5)
        for i in range(args.turns):
            await env.drive_turn(args.session_id, f"profiled turn {i}")
        for spy in spies:
            spy.send_signal(2)
            spy.wait(timeout=120)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-uri", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--turns", type=int, default=5)
    parser.add_argument("--py-spy", required=True)
    parser.add_argument("--out", required=True)
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
