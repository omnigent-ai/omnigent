"""E2E: a relayed turn's host-session recovery bookkeeping reads the session once.

While the server relays a runner's stream, it records each turn's start and end
for host-session recovery, in a worker thread, on every ``response.in_progress``,
every terminal response event and every blocked or idle status. Each of those hops
read the session twice: once to check for a native terminal session, and again in
the recovery bookkeeping itself.

The server, host, runner and model client are real; the model endpoint is the
e2e mock. A server bootstrap wraps ``asyncio.to_thread`` and records the SQL each
worker-thread hop into recovery bookkeeping runs. After a warm-up turn, the test
runs 5 turns on a host-launched session with recovery on (the CLI server's
default). A session read (``get_conversation``) loads the session's metadata row,
and nothing else in recovery bookkeeping reads that table, so the test counts
those reads per hop. The session's recovery record must still end stopped on
the session's host.

Run:
    uv run --no-sync pytest tests/e2e/test_relayed_turn_recovery_reads_session_once_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.e2e.conftest import (
    poll_session_until_terminal,
    send_user_message_to_session,
    set_fallback_mock_llm,
)

pytestmark = [pytest.mark.posix_only, pytest.mark.min_server_version("0.26.0")]

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Each worker-thread hop into recovery bookkeeping
# appends one JSON row: when it ran, its worker CPU and the SQL it executed.
_RECORD_RECOVERY_SQL_BOOTSTRAP = """
import asyncio
import json
import os
import threading
import time

from sqlalchemy import event
from sqlalchemy.engine import Engine

_HOPS_FILE = os.environ["E2E_RECOVERY_HOPS_FILE"]
_RECOVERY_HOPS = {"record_recovery_turn", "record_turn", "HostSessionRecoverer.record_turn"}
_hop = threading.local()


@event.listens_for(Engine, "before_cursor_execute")
def _record_statement(conn, cursor, statement, parameters, context, executemany):
    statements = getattr(_hop, "statements", None)
    if statements is not None:
        statements.append(" ".join(statement.split()))


_to_thread = asyncio.to_thread


async def _recorded_to_thread(func, /, *args, **kwargs):
    if getattr(func, "__qualname__", "") not in _RECOVERY_HOPS:
        return await _to_thread(func, *args, **kwargs)

    def run():
        _hop.statements = []
        started = time.thread_time()
        try:
            return func(*args, **kwargs)
        finally:
            row = {
                "at": time.time(),
                "cpu_ms": round((time.thread_time() - started) * 1000, 3),
                "statements": _hop.statements,
            }
            _hop.statements = None
            with open(_HOPS_FILE, "a") as hops:
                hops.write(json.dumps(row) + "\\n")

    return await _to_thread(run)


asyncio.to_thread = _recorded_to_thread

import omnigent

print(f"omnigent imports from: {omnigent.__file__}", flush=True)

from omnigent.cli import main

main()
"""
_TURNS = 5
# Session reads per recovery hop. Two reads per hop exceed it by 43%; one read
# stays 40% under it.
_MAX_SESSION_READS_PER_HOP = 1.4
_TURN_TIMEOUT_S = 120.0


def _hops(path: Path, since: float) -> list[dict[str, Any]]:
    """Recovery hops the server recorded at or after *since*."""
    if not path.exists():
        return []
    rows = (json.loads(line) for line in path.read_text().splitlines() if line.strip())
    return [row for row in rows if row["at"] >= since]


def _session_reads(hop: dict[str, Any]) -> int:
    return sum(
        "FROM omnigent_conversation_metadata" in sql
        or "JOIN omnigent_conversation_metadata" in sql
        for sql in hop["statements"]
    )


def test_relayed_turn_recovery_bookkeeping_reads_the_session_once_per_hop(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    hops_file = tmp_path / "recovery-hops.jsonl"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_RECORD_RECOVERY_SQL_BOOTSTRAP,
        server_env={"E2E_RECOVERY_HOPS_FILE": str(hops_file)},
        server_cwd=_REPO,
    ) as stack:
        stack.start_host(cwd=_REPO)
        spec = {
            "name": f"recovery-reads-{uuid.uuid4().hex[:8]}",
            "prompt": "Answer the user.",
            "executor": {
                "harness": "openai-agents",
                "model": "gpt-4o",
                "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock_url}/v1"},
            },
            "skills_filter": "none",
        }
        with httpx.Client(
            base_url=stack.base_url, timeout=_TURN_TIMEOUT_S, trust_env=False
        ) as client:
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                metadata={"host_id": stack.host_id, "workspace": str(stack.workspace)},
            )
            created.raise_for_status()
            session_id = created.json()["session_id"]

            def turn(text: str) -> dict[str, Any]:
                response_id = send_user_message_to_session(
                    client, session_id=session_id, content=text
                )
                return poll_session_until_terminal(
                    client, session_id=session_id, response_id=response_id, timeout=_TURN_TIMEOUT_S
                )

            turn("warm up")
            # Let the warm-up's trailing events land before the window opens.
            time.sleep(1.0)
            started = time.time()
            turns = [turn(f"turn {index}") for index in range(_TURNS)]
            time.sleep(1.0)
            hops = _hops(hops_file, started)
            recovery = SqlAlchemyConversationStore(stack.database_uri).get_session_recovery(
                session_id
            )
            server_log = stack.log_path("server").read_text(errors="replace")

    reads = [_session_reads(hop) for hop in hops]
    summary = {
        "label": "recovery bookkeeping per relayed-turn hop",
        "server": next((ln for ln in server_log.splitlines() if "imports from:" in ln), None),
        "turns": len(turns),
        "recovery_hops": len(hops),
        "session_reads_per_hop": round(sum(reads) / len(hops), 2) if hops else None,
        "statements_per_hop": [len(hop["statements"]) for hop in hops],
        "worker_cpu_ms_per_hop": [hop["cpu_ms"] for hop in hops],
    }
    print(json.dumps(summary))
    # Positive evidence: the turns completed, every turn reached recovery bookkeeping,
    # and recovery still fenced the last turn on this session's host.
    assert [t.get("status") for t in turns] == ["completed"] * _TURNS, turns
    assert len(hops) >= _TURNS, summary
    assert recovery is not None and recovery.phase == "stopped", recovery
    assert recovery.host_id == stack.host_id, recovery
    assert any(reads), summary
    assert sum(reads) / len(hops) <= _MAX_SESSION_READS_PER_HOP, (
        f"recovery bookkeeping read the session {reads} times per hop across {len(hops)} hops "
        f"(budget {_MAX_SESSION_READS_PER_HOP} per hop: one read is enough): {summary}"
    )
