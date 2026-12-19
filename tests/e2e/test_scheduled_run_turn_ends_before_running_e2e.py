"""E2E: a run whose turn ends before it is recorded ``running`` still succeeds.

A fire records its run ``running`` only after the prompt is sent. A turn that
ends first reaches the completion hook while the run is still ``starting``; the
hook matches only ``running`` runs, so that completion used to be dropped and
the run stayed ``running`` until the 6 h backstop failed it as ``incomplete``.

A real server, a real host daemon and the runner it launches, with the mock
LLM behind it. The server's bootstrap holds the run's ``starting`` → ``running``
write until the turn has ended and the completion hook has run, so the race
happens on every run instead of only when a turn ends within a second.

Run::

    uv run --no-sync pytest tests/e2e/test_scheduled_run_turn_ends_before_running_e2e.py -v
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.live_server import isolated_local_server
from tests._helpers.polling import poll_until
from tests.e2e.conftest import lookup_agent_id, upload_agent

# How long after the held write a run gets to reach its outcome. The hook settles
# a run within milliseconds, so the margin is only for a loaded machine.
_SETTLE_S = 45.0

# Holds a run's ``running`` write until its session's completion hook has run with
# the agent's work recorded, the order a turn that ends within a second produces.
_HOLD_RUNNING_UNTIL_TURN_ENDS = """
import json
import os
import threading

from omnigent.server import session_live_state
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

_EVENTS = os.environ["T2475_EVENTS"]
_HOLD_S = 90.0
_ended = set()
_ended_changed = threading.Condition()


def _note(event, **fields):
    with open(_EVENTS, "a") as out:
        out.write(json.dumps({"event": event, **fields}) + "\\n")


def _mark_turn_end(conversation_id):
    # Queued behind the hook on the same ordered worker, so it runs once the hook has.
    conversation = session_live_state._store.get_conversation(conversation_id)
    labels = conversation.labels if conversation is not None else {}
    run_id = labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
    if run_id and labels.get(SCHEDULED_TASK_ACTIVITY_LABEL_KEY) == run_id:
        _note("hook_ran_after_agent_worked", conversation_id=conversation_id, run_id=run_id)
        with _ended_changed:
            _ended.add(conversation_id)
            _ended_changed.notify_all()


_hook = session_live_state.persist_scheduled_run_completion


def _completion(conversation_id, run_status, **kwargs):
    _hook(conversation_id, run_status, **kwargs)
    if run_status == "succeeded":
        session_live_state.submit("t2475_turn_end", _mark_turn_end, conversation_id)


session_live_state.persist_scheduled_run_completion = _completion

_transition = SqlAlchemyScheduledTaskStore.transition_starting_run


def _held_transition(self, run, **kwargs):
    if kwargs.get("status") == "running":
        conversation_id = kwargs.get("conversation_id") or run.conversation_id
        with _ended_changed:
            ended = _ended_changed.wait_for(lambda: conversation_id in _ended, timeout=_HOLD_S)
        _note("running_write", run_id=run.id, turn_ended_first=ended)
    return _transition(self, run, **kwargs)


SqlAlchemyScheduledTaskStore.transition_starting_run = _held_transition

from omnigent.cli import main

main()
"""


def _write_agent(tmp_path: Path) -> Path:
    """An openai-agents agent the host's runner serves from the mock LLM."""
    agent_dir = tmp_path / "fast-automation-agent"
    agent_dir.mkdir()
    (agent_dir / "fast-automation-agent.yaml").write_text(
        "name: fast-automation-agent\n"
        "executor:\n"
        "  harness: openai-agents\n"
        "  model: gpt-5.4\n"
        "prompt: You are a terse test assistant.\n"
    )
    return agent_dir


def _runs(client: httpx.Client, task_id: str) -> list[dict]:
    response = client.get(f"/v1/scheduled-tasks/{task_id}/runs", params={"limit": 5})
    response.raise_for_status()
    return response.json()["runs"]


def _events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


@pytest.mark.timeout(420)
def test_a_run_whose_turn_ends_before_it_is_recorded_running_succeeds(
    tmp_path: Path, mock_llm_server_url: str
) -> None:
    events = tmp_path / "events.jsonl"
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_HOLD_RUNNING_UNTIL_TURN_ENDS,
            env={"T2475_EVENTS": str(events)},
        ) as base_url,
        httpx.Client(base_url=base_url, timeout=60.0, trust_env=False) as client,
        isolated_host(
            tmp_path / "host",
            base_url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(client, timeout=90),
        ) as host,
    ):
        agent_id = lookup_agent_id(client, upload_agent(client, _write_agent(tmp_path)))
        (tmp_path / "workspace").mkdir()
        created = client.post(
            "/v1/scheduled-tasks",
            json={
                "name": f"fast-turn-{uuid.uuid4().hex[:8]}",
                "prompt": "automation run: say hello",
                # Due once a year, so only "Run now" fires it during the test.
                "rrule": "FREQ=YEARLY;BYMONTH=1;BYMONTHDAY=1;BYHOUR=0;BYMINUTE=0",
                "agent_id": agent_id,
                "host_id": host.host_id,
                "workspace": str(tmp_path / "workspace"),
            },
        )
        assert created.status_code == 200, created.text
        task_id = created.json()["id"]

        client.post(f"/v1/scheduled-tasks/{task_id}/run").raise_for_status()
        poll_until(
            lambda: any(event["event"] == "running_write" for event in _events(events)),
            timeout_s=180,
        )
        held = [event for event in _events(events) if event["event"] == "running_write"]
        # The scenario ran: the turn ended, and the hook ran, before the run was running.
        assert held and held[0]["turn_ended_first"], _events(events)

        deadline = time.monotonic() + _SETTLE_S
        run: dict = {}
        while time.monotonic() < deadline:
            run = _runs(client, task_id)[0]
            if run["status"] not in {"pending", "scheduled", "starting", "running", "queued"}:
                break
            time.sleep(1)
        print(f"run after its turn ended first: {run.get('status')} {run.get('error_code')}")
        assert run["id"] == held[0]["run_id"], (run, held)
        assert run["status"] == "succeeded", (
            f"a run whose turn ended before it was recorded running stayed {run['status']!r} "
            f"{_SETTLE_S:g} s later: {run}"
        )
