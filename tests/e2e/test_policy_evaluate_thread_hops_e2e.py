"""E2E: native policy evaluations keep a small worker-thread hop budget and the same answers.

Native harnesses call ``POST /v1/sessions/{id}/policies/evaluate`` from their tool-call
hooks, once per tool call, and the tool waits for the answer. Each ``asyncio.to_thread``
hop costs two handoffs of the interpreter lock plus a wait in the default executor's
queue, which dominates the request on a busy server.

This boots a real ``omnigent server`` on SQLite twice: as it ships, and with a deployment
connection factory for the policy LLM (one that returns no connection). A server
bootstrap wraps ``asyncio.to_thread`` with a counter that calls straight through, and
every HTTP request records the hops started in its context, including those of the tasks
it awaits (the engine build and the state writes).

On each server, one session has a tool-call counter policy and one has none. After a
warm-up call, every ``Bash`` tool-call evaluation must make at most ``MAX_HOPS`` hops
with the counter and ``MAX_FAST_PATH_HOPS`` without, and still answer ALLOW, with the
counter counting every call. A scheduled-task create with no settings must still be
refused by the always-on scheduled-task guard.

Run:
    uv run --no-sync pytest tests/e2e/test_policy_evaluate_thread_hops_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.live_server import isolated_local_server
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
_ROUTE = "/v1/sessions/{session_id}/policies/evaluate"
# Hops one evaluation that reaches the engine may make: the access check, the
# engine's inputs, the engine build, the counter policy and its state write.
MAX_HOPS = 5
# Hops one evaluation no policy applies to may make: the access check and the
# engine's inputs.
MAX_FAST_PATH_HOPS = 2
_CALLS = 3
_COUNTER_HANDLER = "omnigent.policies.builtins.safety.max_tool_calls_per_session"
# The warm-up call and the measured calls are allowed; the next one is over the limit.
_COUNTER_LIMIT = 1 + _CALLS
_BASH_CALL: dict[str, Any] = {
    "event": {"type": "PHASE_TOOL_CALL", "data": {"name": "Bash", "arguments": {"command": "ls"}}}
}
_EMPTY_SCHEDULED_TASK_CREATE: dict[str, Any] = {
    "event": {
        "type": "PHASE_TOOL_CALL",
        "data": {"name": "sys_scheduled_task_create", "arguments": {}},
    }
}
_DEPLOYMENTS = {
    "as shipped": {},
    "with a connection factory": {"E2E_POLICY_CONNECTION_FACTORY": "1"},
}

_COUNT_THREAD_HOPS_BOOTSTRAP = """
import asyncio
import contextvars
import functools
import json
import os

import starlette.routing

_HOPS_FILE = os.environ["E2E_THREAD_HOPS_FILE"]
_request = contextvars.ContextVar("e2e_thread_hops", default=None)
_to_thread = asyncio.to_thread


def _name(func):
    while isinstance(func, functools.partial):
        func = func.func
    return getattr(func, "__qualname__", None) or type(func).__name__


def _counting_to_thread(func, /, *args, **kwargs):
    # Counted when the coroutine is created, in whichever of the request's tasks creates it.
    record = _request.get()
    if record is not None:
        record["hops"].append(_name(func))
    return _to_thread(func, *args, **kwargs)


asyncio.to_thread = _counting_to_thread
_handle = starlette.routing.Route.handle


async def _handle_counting(self, scope, receive, send):
    if scope["type"] != "http":
        return await _handle(self, scope, receive, send)
    record = {"hops": []}
    token = _request.set(record)
    try:
        await _handle(self, scope, receive, send)
    finally:
        _request.reset(token)
        row = {
            "method": scope["method"],
            "route": self.path,
            "path": scope["path"],
            "hops": list(record["hops"]),
        }
        with open(_HOPS_FILE, "a") as hops_file:
            hops_file.write(json.dumps(row) + "\\n")


starlette.routing.Route.handle = _handle_counting

if os.environ.get("E2E_POLICY_CONNECTION_FACTORY"):
    from omnigent.runtime.caps import RuntimeCaps

    _caps_init = RuntimeCaps.__init__

    def _no_connection():
        return None

    def _caps_init_with_factory(self, *args, **kwargs):
        _caps_init(self, *args, **kwargs)
        if self.policy_llm_connection_factory is None:
            self.policy_llm_connection_factory = _no_connection

    RuntimeCaps.__init__ = _caps_init_with_factory

from omnigent.cli import main

main()
"""


@dataclass(frozen=True)
class Evaluation:
    """One measured evaluation: which server and session, its hops and its verdict."""

    deployment: str
    session: str
    hops: list[str]
    verdict: str


@dataclass(frozen=True)
class Runs:
    """Everything the module's servers measured and answered."""

    evaluations: list[Evaluation]
    # Per deployment: the counter session's answer once over its limit.
    over_limit: dict[str, dict[str, Any]]
    # Per deployment: the no-policy session's answer to an empty scheduled-task create.
    refusals: dict[str, dict[str, Any]]


def _create_session(client: httpx.Client, *, counter: bool) -> str:
    """Create a session from an uploaded openai-agents bundle, optionally with the counter."""
    name = f"policy-eval-hops-{uuid.uuid4().hex[:6]}"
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
    if counter:
        attached = client.post(
            f"/v1/sessions/{session_id}/policies",
            json={
                "name": "count-tool-calls",
                "type": "python",
                "handler": _COUNTER_HANDLER,
                "factory_params": {"limit": _COUNTER_LIMIT},
            },
        )
        attached.raise_for_status()
    return session_id


def _evaluate(client: httpx.Client, session_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """Send one evaluation, as a native ``PreToolUse`` hook does, and return its answer."""
    resp = client.post(f"/v1/sessions/{session_id}/policies/evaluate", json=body)
    resp.raise_for_status()
    answer = resp.json()
    assert isinstance(answer, dict), answer
    return answer


def _evaluation_rows(hops_file: Path, count: int) -> list[dict[str, Any]]:
    """Return the evaluations' hop rows once ``count`` have been recorded.

    The server writes a request's row after its response has gone out, so the
    last row can land just after the client has read the body.
    """
    deadline = time.monotonic() + 30.0
    while True:
        rows: list[dict[str, Any]] = []
        if hops_file.exists():
            rows = [
                row
                for row in (
                    json.loads(line) for line in hops_file.read_text().splitlines() if line.strip()
                )
                if row["method"] == "POST" and row["route"] == _ROUTE
            ]
        if len(rows) >= count or time.monotonic() > deadline:
            return rows
        time.sleep(0.05)


@pytest.fixture(scope="module")
def runs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Runs]:
    """Evaluate tool calls on each deployment's two sessions; the tests judge the results."""
    measured: list[Evaluation] = []
    refusals: dict[str, dict[str, Any]] = {}
    over_limit: dict[str, dict[str, Any]] = {}
    for deployment, extra_env in _DEPLOYMENTS.items():
        root = tmp_path_factory.mktemp("policy-eval-hops")
        hops_file = root / "thread-hops.jsonl"
        with (
            isolated_local_server(
                root / "server",
                bootstrap=_COUNT_THREAD_HOPS_BOOTSTRAP,
                env={"E2E_THREAD_HOPS_FILE": str(hops_file), **extra_env},
                cwd=_REPO,
            ) as base_url,
            httpx.Client(base_url=base_url, trust_env=False, timeout=120.0) as client,
        ):
            sessions = {
                "counter policy": _create_session(client, counter=True),
                "no session policy": _create_session(client, counter=False),
            }
            recorded = 0
            for label, session_id in sessions.items():
                # Warm the agent and policy caches, so the measured calls take the warm path.
                _evaluate(client, session_id, _BASH_CALL)
                recorded += 1
                _evaluation_rows(hops_file, recorded)
                verdicts = [_evaluate(client, session_id, _BASH_CALL) for _ in range(_CALLS)]
                rows = _evaluation_rows(hops_file, recorded + _CALLS)[recorded:]
                recorded += _CALLS
                assert len(rows) == _CALLS, rows
                for row, verdict in zip(rows, verdicts, strict=True):
                    print(json.dumps({"policy_evaluate_hops": f"{deployment} / {label}", **row}))
                    measured.append(
                        Evaluation(deployment, label, list(row["hops"]), str(verdict["result"]))
                    )
            over_limit[deployment] = _evaluate(client, sessions["counter policy"], _BASH_CALL)
            refusals[deployment] = _evaluate(
                client, sessions["no session policy"], _EMPTY_SCHEDULED_TASK_CREATE
            )
    yield Runs(measured, over_limit, refusals)


@pytest.mark.parametrize("deployment", list(_DEPLOYMENTS))
@pytest.mark.parametrize(
    ("session", "max_hops"),
    [("counter policy", MAX_HOPS), ("no session policy", MAX_FAST_PATH_HOPS)],
)
def test_an_evaluation_makes_at_most_max_hops(
    runs: Runs, deployment: str, session: str, max_hops: int
) -> None:
    """Every warm tool-call evaluation makes the same small number of worker-thread hops."""
    evaluations = [
        run for run in runs.evaluations if run.deployment == deployment and run.session == session
    ]
    counts = [len(run.hops) for run in evaluations]
    hops = evaluations[0].hops
    assert len(set(counts)) == 1, f"{session} evaluations made different hop counts: {counts}"
    assert counts[0] <= max_hops, (
        f"POST {_ROUTE} ({deployment}, {session}) made {counts[0]} worker-thread hops per "
        f"request, expected at most {max_hops}: {hops}"
    )


@pytest.mark.parametrize("deployment", list(_DEPLOYMENTS))
def test_the_evaluations_still_answer_the_same(runs: Runs, deployment: str) -> None:
    """The folded reads and the narrowed guards give the same verdicts."""
    verdicts = {run.verdict for run in runs.evaluations if run.deployment == deployment}
    assert verdicts == {"POLICY_ACTION_ALLOW"}, verdicts
    # The counter persisted every allowed call, so the next one is over its limit.
    over_limit = runs.over_limit[deployment]
    assert over_limit["result"] == "POLICY_ACTION_DENY", over_limit
    refusal = runs.refusals[deployment]
    assert refusal["result"] == "POLICY_ACTION_DENY", refusal
    assert "Cannot create a scheduled task" in str(refusal.get("reason")), refusal
