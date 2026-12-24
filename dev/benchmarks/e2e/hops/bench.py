"""Per-hop latency breakdown of one warm turn and one tool-call turn.

Boots the shared bench stack (server + runner + mock LLM, openai-agents harness)
with a timing tap on PYTHONPATH (``tap/sitecustomize.py``) and drives turns the
way the web UI does: subscribe ``GET /v1/sessions/{id}/stream``, POST the
message to ``/v1/sessions/{id}/events``, read SSE until ``idle``. Every process
writes ``time.time_ns()`` stamps; ``analyze.py`` turns them into a waterfall.

    uv run --no-sync python -m dev.benchmarks.e2e.hops.bench --turns 30 --out DIR
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from dev.benchmarks.omnigent.environment import BenchEnvironment

_HERE = Path(__file__).resolve().parent
_TAP = _HERE / "tap"
_PROMPT = "Say hello."
_REPLY = "Hello there, this is a mock benchmark reply."
# The tool turn reads a ~1 KB workspace file through the runner (sys_os_read).
_TOOL_FILE = "hops_target.txt"
_TOOL_FILE_CONTENT = "benchmark file content line\n" * 40


class TappedEnvironment(BenchEnvironment):
    """Bench stack whose subprocesses load the hops timing tap."""

    def __init__(self, tap_dir: Path, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.tap_dir = tap_dir

    def _spawn(self, args: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        env = dict(kwargs.get("env") or os.environ)
        joined = " ".join(args)
        if "mock_llm_server.py" in joined:
            role = "mock"
            args = [sys.executable, str(_HERE / "stamped_mock.py"), args[-1]]
        elif " server " in f" {joined} ":
            role = "server"
        elif "runner._entry" in joined:
            role = "runner"
        else:
            role = "child"
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = os.pathsep.join(p for p in (str(_TAP), existing) if p)
        if role == "mock":
            repo = str(_HERE.parents[3])
            env["PYTHONPATH"] = os.pathsep.join((str(_TAP), repo))
        env["HOPS_TAP_DIR"] = str(self.tap_dir)
        env["HOPS_ROLE"] = role
        kwargs["env"] = env
        return super()._spawn(args, **kwargs)


def _cpu_snapshot(env: BenchEnvironment) -> dict[str, float]:
    """CPU seconds (user+sys) per bench process role, children folded into role."""
    import psutil

    out: dict[str, float] = {}
    roles = {
        "server": env._server_proc,
        "runner": env._runner_proc,
        "mock": env._mock_proc,
    }
    for role, proc in roles.items():
        if proc is None:
            continue
        try:
            parent = psutil.Process(proc.pid)
            times = parent.cpu_times()
            out[role] = times.user + times.system
            for child in parent.children(recursive=True):
                try:
                    ct = child.cpu_times()
                    key = "harness" if role == "runner" else f"{role}_child"
                    out[key] = out.get(key, 0.0) + ct.user + ct.system
                except psutil.Error:
                    pass
        except psutil.Error:
            pass
    return out


class ClaudeSdkEnvironment(TappedEnvironment):
    """Tapped stack whose agent runs the claude-sdk harness against the mock."""

    def _agent_bundle(self, name: str) -> bytes:
        import io
        import tarfile

        import yaml

        bundle = super()._agent_bundle(name)
        with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as tar:
            member = tar.getmember("config.yaml")
            config = yaml.safe_load(tar.extractfile(member).read())  # type: ignore[union-attr]
        # The Claude CLI appends /v1/messages itself.
        config["executor"]["auth"]["base_url"] = self.mock_url
        config["executor"]["connection"]["base_url"] = self.mock_url
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            payload = yaml.safe_dump(config).encode()
            info = tarfile.TarInfo("config.yaml")
            info.size = len(payload)
            tar.addfile(info, io.BytesIO(payload))
        return buf.getvalue()


def _now() -> int:
    return time.time_ns()


class SessionStream:
    """One long-lived SSE subscription per session, like the web UI's EventSource."""

    def __init__(self, env: BenchEnvironment, session_id: str) -> None:
        self.env = env
        self.session_id = session_id
        self.queue: asyncio.Queue[tuple[int, str, str | None]] = asyncio.Queue()
        self.connected = asyncio.Event()
        self.task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> SessionStream:
        self.task = asyncio.create_task(self._reader())
        await asyncio.wait_for(self.connected.wait(), 30)
        await asyncio.sleep(0.3)  # let subscribe-time snapshot events drain
        while not self.queue.empty():
            self.queue.get_nowait()
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self.task is not None:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def _reader(self) -> None:
        etype = ""
        async with self.env.client.stream(  # type: ignore[union-attr]
            "GET", f"/v1/sessions/{self.session_id}/stream", timeout=600
        ) as resp:
            self.connected.set()
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    etype = line[6:].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                stamp = _now()
                status = None
                try:
                    data = json.loads(line[5:].strip())
                    etype = str(data.get("type", etype))
                    if etype == "session.status":
                        status = data.get("status") or (data.get("data") or {}).get("status")
                except ValueError:
                    pass
                self.queue.put_nowait((stamp, etype, status))


async def drive_turn_logged(
    stream: SessionStream, text: str, label: str, log: list[dict[str, Any]]
) -> dict[str, Any]:
    """UI-shaped turn on a live stream: POST the message, read SSE until idle."""
    env = stream.env
    assert env.client is not None
    while not stream.queue.empty():  # stragglers from the previous turn
        stream.queue.get_nowait()
    events: list[tuple[int, str, str | None]] = []
    cpu_before = _cpu_snapshot(env)
    body = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
    }
    t0 = _now()
    posted = await env.client.post(f"/v1/sessions/{stream.session_id}/events", json=body)
    t1 = _now()
    posted.raise_for_status()
    seen_running = False
    while True:
        stamp, etype, status = await asyncio.wait_for(stream.queue.get(), 120)
        events.append((stamp, etype, status))
        if status in ("running", "waiting"):
            seen_running = True
        elif status == "failed":
            snap = await env.client.get(f"/v1/sessions/{stream.session_id}")
            raise RuntimeError(f"turn failed: {snap.json().get('last_task_error')}")
        elif status == "idle" and seen_running:
            break
    t_end = events[-1][0]
    cpu_after = _cpu_snapshot(env)
    record = {
        "cpu_s": {k: cpu_after.get(k, 0.0) - v for k, v in cpu_before.items()},
        "label": label,
        "sid": stream.session_id,
        "t0": t0,
        "t_post_done": t1,
        "t_end": t_end,
        "events": events,
    }
    log.append(record)
    # Let trailing post-idle work settle so it doesn't bleed into the next turn.
    await asyncio.sleep(0.15)
    return record


async def _tool_name(env: BenchEnvironment) -> str:
    """Pick a cheap runner-side tool from the tools the agent advertises."""
    import httpx

    async with httpx.AsyncClient(timeout=5) as client:
        resp = await client.get(f"{env.mock_url}/mock/requests")
    names: list[str] = []
    for req in resp.json().get("requests", []):
        for tool in req.get("tools") or []:
            name = tool.get("name") or (tool.get("function") or {}).get("name")
            if name and name not in names:
                names.append(name)
    return json.dumps(names)


async def _new_stream_session(
    env: BenchEnvironment, agent_id: str, log: list[dict[str, Any]], tool_file: bool = False
) -> SessionStream:
    session_id = await env.create_bound_session(agent_id)
    stream = SessionStream(env, session_id)
    await stream.__aenter__()
    await drive_turn_logged(stream, _PROMPT, "warmup-session", log)
    if tool_file:
        await env.write_runner_file(session_id, _TOOL_FILE, _TOOL_FILE_CONTENT)
    return stream


async def run(args: argparse.Namespace) -> None:
    out = Path(args.out)
    tap_dir = out / "tap"
    if tap_dir.exists():
        shutil.rmtree(tap_dir)
    tap_dir.mkdir(parents=True)
    log: list[dict[str, Any]] = []
    env_cls = ClaudeSdkEnvironment if args.harness == "claude-sdk" else TappedEnvironment
    env_kwargs: dict[str, Any] = {"with_runner": True}
    if args.harness != "openai-agents":
        env_kwargs["harness"] = args.harness
        env_kwargs["model"] = args.model
    async with env_cls(tap_dir, **env_kwargs) as env:
        name = await env.ensure_agent()
        await env.set_mock_fallback(_REPLY, stream=True)
        agent_id = await env.agent_id(name)
        stream = await _new_stream_session(env, agent_id, log)
        for index in range(args.warmup):
            await drive_turn_logged(stream, _PROMPT, f"warmup{index}", log)
        tools = json.loads(await _tool_name(env))
        for index in range(args.turns):
            if index and index % 25 == 0:  # bound history like the journeys do
                await stream.__aexit__()
                stream = await _new_stream_session(env, agent_id, log)
            await drive_turn_logged(stream, _PROMPT, "text", log)
        await stream.__aexit__()
        tool = args.tool
        if tool and args.tool_turns:
            stream = await _new_stream_session(env, agent_id, log, tool_file=True)
            for index in range(args.tool_turns):
                if index and index % 25 == 0:
                    await stream.__aexit__()
                    stream = await _new_stream_session(env, agent_id, log, tool_file=True)
                await env.configure_mock(
                    [
                        {
                            "tool_calls": [
                                {
                                    "call_id": f"call_{index}",
                                    "name": tool,
                                    "arguments": args.tool_args,
                                }
                            ]
                        },
                        {"text": _REPLY, "stream": True},
                    ]
                )
                await drive_turn_logged(stream, _PROMPT, "tool", log)
            await stream.__aexit__()
        # Reproduce the time_to_first_token journey exactly (incl. its timer).
        if args.ttft_journey:
            journey_samples = []
            ttft_session = await env.create_bound_session(agent_id)
            await env.drive_turn(ttft_session, _PROMPT)
            for _ in range(args.ttft_journey):
                start = _now()
                await env._wait_idle(ttft_session)
                waited = _now()
                await env._post_and_await_first_delta(
                    ttft_session, _PROMPT, wait_idle_first=False
                )
                journey_samples.append(
                    {"total_ms": (_now() - start) / 1e6, "wait_idle_ms": (waited - start) / 1e6}
                )
            # And the same op with the previous turn settled first (untimed wait).
            settled_samples = []
            for _ in range(args.ttft_journey):
                await env._wait_idle(ttft_session)
                await asyncio.sleep(0.2)
                start = _now()
                await env._post_and_await_first_delta(
                    ttft_session, _PROMPT, wait_idle_first=False
                )
                settled_samples.append({"total_ms": (_now() - start) / 1e6, "wait_idle_ms": 0.0})
            (out / "ttft_journey.json").write_text(
                json.dumps({"journey": journey_samples, "settled": settled_samples})
            )
        import httpx

        async with httpx.AsyncClient(timeout=10) as mock_client:
            captured = (await mock_client.get(f"{env.mock_url}/mock/requests")).json()["requests"]
        turn_requests = [r for r in captured if isinstance(r, dict) and r.get("tools")]
        if turn_requests:
            (out / "llm_request.json").write_text(json.dumps(turn_requests[-1]))
        meta = {"tool": tool, "tools": tools, "harness": env.harness, "model": env.model}
        (out / "meta.json").write_text(json.dumps(meta))
    (out / "turns.json").write_text(json.dumps(log))
    print(f"wrote {out}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--turns", type=int, default=30)
    parser.add_argument("--tool-turns", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=3)
    parser.add_argument("--ttft-journey", type=int, default=20)
    parser.add_argument("--tool", default="sys_os_read")
    parser.add_argument("--tool-args", default=json.dumps({"path": _TOOL_FILE}))
    parser.add_argument("--out", default="/tmp/hops-run")
    parser.add_argument("--harness", default="openai-agents")
    parser.add_argument("--model", default="claude-sonnet-4-5")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
