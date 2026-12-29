"""E2E: recording finished turns' usage while the database is slow doesn't freeze the server.

When a runner-relayed turn ends, the server adds its token usage and cost to the
session's totals: it reads the session and its agent to price the turn, then
writes the new totals. If that runs on the server's event loop, a slow database
turns every finished turn into a stall of every request and socket message the
server handles.

The server, runner and openai-agents harness are real; only the model endpoint
is scripted, and it reports token usage like a real one. A bootstrap fault makes
the database slow for the usage bookkeeping: once the test writes the delay
file, every statement that reads the ``agents`` table or touches session
metadata (where the totals live) waits that long, in whichever thread runs it.
Three sessions send a message at once, the replies are held until the fault is
on, and the turns then end while a probe GETs ``/health`` back to back. Every
probe call that overlaps the turn ends must answer within the limit. The probe
touches no database; the chat snapshot and the sidebar ``watch`` read the slowed
tables, so they wait on the database whether or not the loop is free.

Run: uv run --no-sync pytest tests/e2e/test_turn_end_usage_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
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
_SLOW_USAGE_STORE_BOOTSTRAP = """
import os
import re
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_USAGE_STORE_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_USAGE_STORE_HITS_FILE"]
_SLOW = re.compile(r"\\bFROM agents\\b|\\bomnigent_conversation_metadata\\b", re.IGNORECASE)


@event.listens_for(Engine, "before_cursor_execute")
def _slow_usage_store(conn, cursor, statement, parameters, context, executemany):
    if not _SLOW.search(statement):
        return
    try:
        with open(_DELAY_FILE) as delay:
            seconds = float(delay.read())
    except FileNotFoundError:
        return
    with open(_HITS_FILE, "a") as hits:
        hits.write(f"{time.time()}\\n")
    time.sleep(seconds)


from omnigent.cli import main

main()
"""
_STORE_DELAY_S = 0.5
_SESSIONS = 3
# Recording one turn's usage runs several slowed statements, so each turn end
# takes seconds at this delay. A healthy call answers in milliseconds meanwhile;
# with the bookkeeping on the event loop, an overlapping call waits for all of it.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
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


def _recorded_tokens(client: httpx.Client, session_id: str) -> int:
    """Return the session's recorded total tokens, summed over its models."""
    response = client.get(f"/v1/sessions/{session_id}", params={"include_usage": "true"})
    response.raise_for_status()
    by_model = response.json().get("usage_by_model") or {}
    return sum(int(usage.get("total_tokens") or 0) for usage in by_model.values())


def _hits_file(delay_file: Path) -> Path:
    """The file the fault appends each delayed statement's wall-clock time to."""
    return delay_file.with_name("usage-store-delay-hits")


def _release_reply(mock_url: str, gate: str, deadline: float) -> None:
    """Release one held reply once its request has reached the mock."""
    while time.monotonic() < deadline:
        released = httpx.post(f"{mock_url}/gate/release", params={"gate": gate}, timeout=5.0)
        released.raise_for_status()
        if released.json()["released"]:
            return
        time.sleep(0.05)
    raise AssertionError(f"reply {gate} never reached the mock")


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[tuple[ServerRunner, Path]]:
    """Yield a dedicated server and runner, and the server's delay file."""
    delay_file = tmp_path / "usage-store-delay-seconds"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_SLOW_USAGE_STORE_BOOTSTRAP,
        server_env={
            "E2E_USAGE_STORE_DELAY_FILE": str(delay_file),
            "E2E_USAGE_STORE_HITS_FILE": str(_hits_file(delay_file)),
        },
        server_cwd=_REPO,
        health_timeout=120,
    ) as owned:
        owned.start_runner(cwd=_REPO)
        yield owned, delay_file


def test_turns_ending_while_the_usage_store_is_slow_keep_other_requests_fast(
    stack: tuple[ServerRunner, Path], isolated_mock_llm_server_url: str
) -> None:
    owned, delay_file = stack
    mock_url = isolated_mock_llm_server_url
    with httpx.Client(base_url=owned.base_url, trust_env=False, timeout=120.0) as client:
        sessions = []
        for index in range(_SESSIONS):
            model = f"mock-loop-usage-{index}-{uuid.uuid4().hex[:6]}"
            session_id = _openai_agents_session(
                client, runner_id=owned.runner_id, mock_url=mock_url, model=model
            )
            configure_mock_llm(
                mock_url,
                [
                    {"text": f"warmed up {index}"},
                    # Held until the fault and probe are on, so the turn ends under them.
                    {"text": f"slow-db reply {index}", "block": True, "gate": f"usage-{index}"},
                ],
                key=model,
            )
            # A first turn at full speed, so the measured turns are ordinary ones.
            warm = send_user_message_to_session(client, session_id=session_id, content="Hello.")
            warmed = poll_session_until_terminal(
                client, session_id=session_id, response_id=warm, timeout=_TURN_TIMEOUT_S
            )
            assert warmed["status"] == "completed", (warmed.get("status"), warmed.get("error"))
            sessions.append(session_id)
        tokens_before = {sid: _recorded_tokens(client, sid) for sid in sessions}
        assert all(tokens_before.values()), tokens_before

        with (
            rest_probe(owned.base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            turns: dict[str, str] = {}

            def post(session_id: str) -> None:
                with httpx.Client(
                    base_url=owned.base_url, trust_env=False, timeout=120.0
                ) as poster:
                    turns[session_id] = send_user_message_to_session(
                        poster, session_id=session_id, content="Say something."
                    )

            posters = [threading.Thread(target=post, args=(sid,)) for sid in sessions]
            for poster in posters:
                poster.start()
            for poster in posters:
                poster.join()
            assert len(turns) == _SESSIONS, turns
            # Turns are already running matching statements, so swap the file in whole:
            # a reader must never see it empty.
            staged = delay_file.with_name(delay_file.name + ".tmp")
            staged.write_text(str(_STORE_DELAY_S))
            os.replace(staged, delay_file)
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            try:
                release_by = time.monotonic() + _TURN_TIMEOUT_S
                for index in range(_SESSIONS):
                    _release_reply(mock_url, f"usage-{index}", release_by)
                results = [
                    poll_session_until_terminal(
                        client, session_id=sid, response_id=turns[sid], timeout=_TURN_TIMEOUT_S
                    )
                    for sid in sessions
                ]
                ended, ended_wall = ResponsivenessProbe.mark(), time.time()
            finally:
                delay_file.unlink()
            window = health.window(started, ended, label="GET /health while turns end")

        # Positive evidence: every turn completed with its reply and had its usage recorded.
        for index, result in enumerate(results):
            assert result["status"] == "completed", (result.get("status"), result.get("error"))
            assert f"slow-db reply {index}" in json.dumps(result["output"]), result["output"]
        # The fault fired on the turn-end bookkeeping inside the measured window.
        hits = [float(line) for line in _hits_file(delay_file).read_text().split()]
        assert sum(started_wall <= hit <= ended_wall for hit in hits) >= _SESSIONS, hits
        tokens_after = {sid: _recorded_tokens(client, sid) for sid in sessions}
        assert all(tokens_after[sid] > tokens_before[sid] for sid in sessions), (
            tokens_before,
            tokens_after,
        )

    print(json.dumps({"turn_ends_s": round(ended - started, 3)}))
    print(json.dumps(window.as_dict()))
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
