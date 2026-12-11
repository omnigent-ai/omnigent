"""E2E: a policy's state write on a slow database doesn't freeze the server.

Native harnesses call ``POST /v1/sessions/{id}/policies/evaluate`` from their
tool-call hooks, once per tool call. When a policy applies, the evaluation
persists the policy's session state, e.g. a tool-call counter. If that write
runs on the server's event loop, a slow database turns every tool call into a
stall of every request and socket message the server handles.

The server is real and runs on SQLite, with the counter policy
``max_tool_calls_per_session`` attached to a session. A bootstrap fault slows
the session-state write: while the test's delay file exists, every
``UPDATE omnigent_conversation_metadata ... session_state`` waits that long, in
whichever thread runs it, and records whether that thread was the server's
event loop. Nothing else is slowed.

- The first test sends a tool-call evaluation with the fault on while a probe
  GETs ``/health`` back to back. The write must not run on the loop, and every
  probe call that overlaps the evaluation must answer within the limit.
- The second test keeps the write order the loop gave: a hook for the same
  session that arrives while another hook's write is held must count from the
  committed state, so both calls are counted and a third is over the limit.
- The third test gives the server a deployment connection factory for the
  policy LLM, the hook a hosting deployment registers to fetch the caller's
  credentials. While its delay file exists the factory waits that long. An
  evaluation must call it off the event loop and keep ``/health`` fast.

Run: uv run --no-sync pytest tests/e2e/test_policy_evaluate_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from contextlib import AbstractContextManager
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.polling import poll_until
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only while the test's file exists.
_SLOW_STATE_WRITES_BOOTSTRAP = """
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_STATE_WRITE_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_STATE_WRITE_HITS_FILE"]
_STATE_WRITE = re.compile(
    r"^\\s*UPDATE omnigent_conversation_metadata SET\\b.*\\bsession_state\\b",
    re.IGNORECASE | re.DOTALL,
)
_loop_threads = set()


@event.listens_for(Engine, "before_cursor_execute")
def _slow_state_writes(conn, cursor, statement, parameters, context, executemany):
    if not _STATE_WRITE.search(statement):
        return
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()} {where}\\n")
    time.sleep(seconds)


_FACTORY_DELAY_FILE = os.environ.get("E2E_CONNECTION_FACTORY_DELAY_FILE")


def _slow_connection_factory():
    try:
        with open(_FACTORY_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return None
    where = "loop" if threading.get_ident() in _loop_threads else "worker"
    with open(os.environ["E2E_CONNECTION_FACTORY_HITS_FILE"], "a") as hits:
        hits.write(f"{time.time()} {where}\\n")
    time.sleep(seconds)
    return None


if _FACTORY_DELAY_FILE:
    from omnigent.runtime.caps import RuntimeCaps

    _caps_init = RuntimeCaps.__init__

    def _caps_init_with_factory(self, *args, **kwargs):
        _caps_init(self, *args, **kwargs)
        if self.policy_llm_connection_factory is None:
            self.policy_llm_connection_factory = _slow_connection_factory

    RuntimeCaps.__init__ = _caps_init_with_factory

_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_HANDLER = "omnigent.policies.builtins.safety.max_tool_calls_per_session"
_TOOL_CALL = {
    "event": {"type": "PHASE_TOOL_CALL", "data": {"name": "Bash", "arguments": {"command": "ls"}}}
}
_STATE_WRITE_DELAY_S = 2.0
# A healthy call answers in milliseconds while the evaluation runs; a write on the
# loop holds every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
# Long enough that the second hook reaches its state read well inside the first
# hook's held write, even on a loaded host.
_HELD_WRITE_DELAY_S = 3.0
_CONNECTION_FACTORY_DELAY_S = 2.0


def _create_session(client: httpx.Client, *, limit: int) -> str:
    """Create a session from an uploaded openai-agents bundle with the counter policy."""
    name = f"policy-eval-loop-{uuid.uuid4().hex[:6]}"
    config = {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": name,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    attached = client.post(
        f"/v1/sessions/{session_id}/policies",
        json={
            "name": "count-tool-calls",
            "type": "python",
            "handler": _HANDLER,
            "factory_params": {"limit": limit},
        },
    )
    attached.raise_for_status()
    return session_id


def _evaluate(client: httpx.Client, session_id: str) -> httpx.Response:
    """Send one tool-call evaluation, as a native ``PreToolUse`` hook does."""
    return client.post(f"/v1/sessions/{session_id}/policies/evaluate", json=_TOOL_CALL)


def _verdict(resp: httpx.Response) -> str:
    resp.raise_for_status()
    return str(resp.json()["result"])


def _switch_fault_on(delay_file: Path, seconds: float) -> None:
    """Write the delay file atomically, so a concurrent write never reads it half-written."""
    staged = delay_file.with_suffix(".tmp")
    staged.write_text(str(seconds))
    os.replace(staged, delay_file)


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed state write: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def _server(
    tmp_path: Path, delay_file: Path, hits_file: Path, extra_env: dict[str, str] | None = None
) -> AbstractContextManager[str]:
    """This checkout's server, with the slow-state-write fault installed."""
    return isolated_local_server(
        tmp_path / "server",
        bootstrap=_SLOW_STATE_WRITES_BOOTSTRAP,
        env={
            "E2E_STATE_WRITE_DELAY_FILE": str(delay_file),
            "E2E_STATE_WRITE_HITS_FILE": str(hits_file),
            **(extra_env or {}),
        },
        cwd=_REPO,
    )


def test_a_tool_call_evaluation_with_a_slow_state_write_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "state-write-delay-seconds"
    hits_file = tmp_path / "state-write-hits"
    with (
        _server(tmp_path, delay_file, hits_file) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        session_id = _create_session(client, limit=1_000_000_000)
        # Warm the agent and policy caches, so only the write is slow below.
        assert _verdict(_evaluate(client, session_id)) == "POLICY_ACTION_ALLOW"
        with (
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            _switch_fault_on(delay_file, _STATE_WRITE_DELAY_S)
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            try:
                evaluated = _evaluate(client, session_id)
                ended, ended_wall = ResponsivenessProbe.mark(), time.time()
            finally:
                delay_file.unlink(missing_ok=True)
            window = health.window(started, ended, label="GET /health while evaluating a policy")

    # Positive evidence: the policy allowed the call and its state write went
    # through the slow table inside the request, which waited for it.
    assert _verdict(evaluated) == "POLICY_ACTION_ALLOW"
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    assert during, "no session-state write reached the slowed table during the evaluation"
    took_s = ended_wall - started_wall
    assert took_s >= _STATE_WRITE_DELAY_S, (
        f"the evaluation answered in {took_s:.2f}s, before its {_STATE_WRITE_DELAY_S}s state "
        "write finished"
    )
    print(json.dumps({"state_writes": during, "evaluate_s": round(took_s, 3), **window.as_dict()}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"session-state writes on the event loop while evaluating a policy: {on_loop} "
        f"(expected 0); all writes: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)


def test_a_hook_arriving_during_another_hooks_slow_write_still_counts_both(
    tmp_path: Path,
) -> None:
    """
    Same-session writes keep the order they had on the event loop.

    The second hook arrives while the first hook's state write is held. It must
    read the state that write commits, not the state from before it, or the two
    calls are counted once and the session gets an extra tool call past its limit.
    """
    delay_file = tmp_path / "state-write-delay-seconds"
    hits_file = tmp_path / "state-write-hits"
    responses: dict[str, tuple[httpx.Response, float]] = {}

    def hook(base_url: str, session_id: str, key: str) -> None:
        with httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as own_client:
            resp = _evaluate(own_client, session_id)
        responses[key] = (resp, time.time())

    with (
        _server(tmp_path, delay_file, hits_file) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        session_id = _create_session(client, limit=2)
        _switch_fault_on(delay_file, _HELD_WRITE_DELAY_S)
        hooks = [
            threading.Thread(target=hook, args=(base_url, session_id, key))
            for key in ("first", "second")
        ]
        try:
            hooks[0].start()
            # Wait until the first hook's state write is held by the fault.
            poll_until(lambda: bool(_hits(hits_file)), timeout_s=60, interval_s=0.05)
            first_held_at = _hits(hits_file)[0][0]
            second_sent_at = time.time()
            hooks[1].start()
        finally:
            # Later writes needn't be slow; the first one is already held.
            delay_file.unlink(missing_ok=True)
        for thread in hooks:
            thread.join(timeout=120)
        third = _evaluate(client, session_id)

    # Positive evidence: the second hook was sent while the first hook's write
    # was held, and the first answered only after that.
    first, first_done_at = responses["first"]
    second, _ = responses["second"]
    assert first_held_at <= second_sent_at < first_done_at, (
        first_held_at,
        second_sent_at,
        first_done_at,
    )
    assert _verdict(first) == "POLICY_ACTION_ALLOW"
    assert _verdict(second) == "POLICY_ACTION_ALLOW"
    third_verdict = _verdict(third)
    print(json.dumps({"third": third.json(), "state_writes": _hits(hits_file)}))
    assert third_verdict == "POLICY_ACTION_DENY", (
        "a third tool call was allowed past the session's limit of 2: the second hook, sent "
        "while the first hook's state write was held, counted from the state before that "
        f"write committed, so the two calls were counted once; response: {third.json()}"
    )
    assert "Exceeded 2 tool calls" in third.json().get("reason", ""), third.json()


@pytest.mark.min_server_version("0.26.0")
def test_a_slow_deployment_connection_factory_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    factory_delay_file = tmp_path / "connection-factory-delay-seconds"
    factory_hits_file = tmp_path / "connection-factory-hits"
    with (
        _server(
            tmp_path,
            tmp_path / "state-write-delay-seconds",
            tmp_path / "state-write-hits",
            extra_env={
                "E2E_CONNECTION_FACTORY_DELAY_FILE": str(factory_delay_file),
                "E2E_CONNECTION_FACTORY_HITS_FILE": str(factory_hits_file),
            },
        ) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
    ):
        session_id = _create_session(client, limit=1_000_000_000)
        # Warm the agent and policy caches, so only the factory is slow below.
        assert _verdict(_evaluate(client, session_id)) == "POLICY_ACTION_ALLOW"
        with (
            rest_probe(base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            _switch_fault_on(factory_delay_file, _CONNECTION_FACTORY_DELAY_S)
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            try:
                evaluated = _evaluate(client, session_id)
                ended, ended_wall = ResponsivenessProbe.mark(), time.time()
            finally:
                factory_delay_file.unlink(missing_ok=True)
            window = health.window(
                started, ended, label="GET /health while a policy waits on its connection"
            )

    # Positive evidence: the evaluation called the slowed factory and waited for it.
    assert _verdict(evaluated) == "POLICY_ACTION_ALLOW"
    during = [where for at, where in _hits(factory_hits_file) if started_wall <= at <= ended_wall]
    assert during, "the evaluation never called the deployment's connection factory"
    took_s = ended_wall - started_wall
    assert took_s >= _CONNECTION_FACTORY_DELAY_S, (
        f"the evaluation answered in {took_s:.2f}s, before its "
        f"{_CONNECTION_FACTORY_DELAY_S}s connection lookup finished"
    )
    print(
        json.dumps({"factory_calls": during, "evaluate_s": round(took_s, 3), **window.as_dict()})
    )
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"connection-factory calls on the event loop while evaluating a policy: {on_loop} "
        f"(expected 0); all calls: {during}\n{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
