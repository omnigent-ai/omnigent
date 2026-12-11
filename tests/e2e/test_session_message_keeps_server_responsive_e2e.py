"""E2E: posting a message while the database is slow doesn't freeze the server.

``POST /v1/sessions/{id}/events`` checks at several points whether the session
runs a native terminal harness. Unless a wrapper label settles it, each check
reads the session's agent from the agent store. If those reads run on the
server's event loop, a slow database turns one user's message into a stall of
every request and socket message the server handles.

The server, runner and openai-agents harness are real; only the model endpoint
is scripted. A bootstrap fault makes the database slow to read agents: once the
test writes the delay file, every statement that reads the ``agents`` table
waits that long before it runs, in whichever thread runs it, as a loaded
database would. Everything else stays fast. The test sends one message while
a probe GETs ``/health`` back to back, as any other request the server handles
meanwhile would. Every probe call that overlaps the post must answer within the
limit. The probe touches no database: the chat view's snapshot GET and the
sidebar's ``watch`` read the agent too, so they wait on the slow database
whether or not the loop is free.

Run: uv run --no-sync pytest tests/e2e/test_session_message_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import (
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
)
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
)

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only after the test writes the file.
_SLOW_AGENT_READS_BOOTSTRAP = """
import os
import re
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_AGENT_READ_DELAY_FILE"]
_READS_AGENTS = re.compile(r"\\bFROM agents\\b", re.IGNORECASE)


@event.listens_for(Engine, "before_cursor_execute")
def _slow_agent_reads(conn, cursor, statement, parameters, context, executemany):
    if not _READS_AGENTS.search(statement):
        return
    try:
        with open(_DELAY_FILE) as delay:
            time.sleep(float(delay.read()))
    except FileNotFoundError:
        pass


from omnigent.cli import main

main()
"""
_AGENT_READ_DELAY_S = 1.0
# A posted message reads the agent several times, so the post takes several
# seconds at this delay. A healthy call answers in milliseconds meanwhile; with
# the reads on the event loop, an overlapping call waits for one or two of them.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
# The reply waits until the test has switched the fault off, so the turn's own
# completion work never runs against the slow database.
_REPLY_DELAY_S = 2.0
_TURN_TIMEOUT_S = 120.0


def _openai_agents_session(
    client: httpx.Client, *, runner_id: str, mock_url: str, model: str
) -> str:
    """Create a runner-bound openai-agents session whose model calls go to the mock."""
    config = {
        "spec_version": 1,
        "name": model,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": model,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock_url}/v1"},
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = created.json()["session_id"]
    bind_session_runner(client.patch, "", session_id, runner_id)
    return str(session_id)


def _response_id_of(client: httpx.Client, session_id: str, item_id: str) -> str:
    """Return the turn id the server stamped on a posted user item."""
    snapshot = client.get(f"/v1/sessions/{session_id}")
    snapshot.raise_for_status()
    for item in snapshot.json().get("items", []):
        if item.get("id") == item_id:
            return str(item["response_id"])
    raise AssertionError(f"posted item {item_id!r} is not in session {session_id!r}")


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[tuple[ServerRunner, Path]]:
    """Yield a dedicated server and runner, and the server's delay file."""
    delay_file = tmp_path / "agent-read-delay-seconds"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_SLOW_AGENT_READS_BOOTSTRAP,
        server_env={"E2E_AGENT_READ_DELAY_FILE": str(delay_file)},
        server_cwd=_REPO,
        health_timeout=120,
    ) as owned:
        owned.start_runner(cwd=_REPO)
        yield owned, delay_file


def test_a_message_posted_while_agent_reads_are_slow_keeps_other_requests_fast(
    stack: tuple[ServerRunner, Path], isolated_mock_llm_server_url: str
) -> None:
    owned, delay_file = stack
    mock_url = isolated_mock_llm_server_url
    model = f"mock-loop-message-{uuid.uuid4().hex[:6]}"
    with httpx.Client(base_url=owned.base_url, trust_env=False, timeout=120.0) as client:
        session_id = _openai_agents_session(
            client, runner_id=owned.runner_id, mock_url=mock_url, model=model
        )
        configure_mock_llm(
            mock_url,
            [{"text": "warmed up"}, {"text": "slow-db reply", "delay": _REPLY_DELAY_S}],
            key=model,
        )
        # A first turn at full speed, so the measured post is an ordinary one.
        warm = send_user_message_to_session(client, session_id=session_id, content="Hello.")
        warmed = poll_session_until_terminal(
            client, session_id=session_id, response_id=warm, timeout=_TURN_TIMEOUT_S
        )
        assert warmed["status"] == "completed", (warmed.get("status"), warmed.get("error"))

        with (
            rest_probe(owned.base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            delay_file.write_text(str(_AGENT_READ_DELAY_S))
            started = ResponsivenessProbe.mark()
            posted = client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Say something."}],
                    },
                },
            )
            ended = ResponsivenessProbe.mark()
            delay_file.unlink()
            window = health.window(started, ended, label="GET /health during POST message")

        # Positive evidence: the slow reads really ran, and the message became a turn.
        posted.raise_for_status()
        assert ended - started >= 3 * _AGENT_READ_DELAY_S, ended - started
        turn = poll_session_until_terminal(
            client,
            session_id=session_id,
            response_id=_response_id_of(client, session_id, posted.json()["item_id"]),
            timeout=_TURN_TIMEOUT_S,
        )
        assert turn["status"] == "completed", (turn.get("status"), turn.get("error"))
        assert "slow-db reply" in json.dumps(turn["output"]), turn["output"]

    print(json.dumps({"post_s": round(ended - started, 3)}))
    print(json.dumps(window.as_dict()))
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
