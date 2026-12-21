"""E2E: with host-session recovery off, relayed turns make no recovery worker hop.

While the server relays a runner's stream, it hands each turn's start and end to
host-session recovery in a worker thread: on every ``response.in_progress``, every
terminal response event and every blocked or idle status. A deployment can leave
recovery off (the ``create_app`` default). Then that bookkeeping can never record
anything, yet each such event still waited for a free worker thread, which on a
busy server delays the relay's next events behind unrelated work.

The server, host, runner and model client are real; the model endpoint is the
e2e mock. A server bootstrap builds the app with recovery off and wraps
``asyncio.to_thread`` to record every worker-thread hop by target. After a
warm-up turn, the test runs 5 turns on a host-launched session: the server must
make no hop into recovery bookkeeping, while its other worker hops still run.

Run:
    uv run --no-sync pytest tests/e2e/test_relayed_turns_skip_recovery_when_off_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.e2e.conftest import (
    poll_session_until_terminal,
    send_user_message_to_session,
    set_fallback_mock_llm,
)

pytestmark = [pytest.mark.posix_only, pytest.mark.min_server_version("0.26.0")]

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts: builds the app without host-session recovery
# and appends one JSON row per worker-thread hop, naming the hop's target.
_RECOVERY_OFF_HOPS_BOOTSTRAP = """
import asyncio
import json
import os
import time

import omnigent.server.app as server_app

_HOPS_FILE = os.environ["E2E_WORKER_HOPS_FILE"]
_to_thread = asyncio.to_thread


async def _recorded_to_thread(func, /, *args, **kwargs):
    with open(_HOPS_FILE, "a") as hops:
        hops.write(json.dumps({"at": time.time(), "target": getattr(func, "__qualname__", "")}))
        hops.write("\\n")
    return await _to_thread(func, *args, **kwargs)


asyncio.to_thread = _recorded_to_thread
_create_app = server_app.create_app


def _create_app_without_recovery(*args, **kwargs):
    kwargs["host_session_recovery"] = False
    return _create_app(*args, **kwargs)


server_app.create_app = _create_app_without_recovery

import omnigent

print(f"omnigent imports from: {omnigent.__file__}", flush=True)

from omnigent.cli import main

main()
"""
_RECOVERY_TARGETS = {"record_recovery_turn", "record_turn", "HostSessionRecoverer.record_turn"}
_TURNS = 5
_TURN_TIMEOUT_S = 120.0


def _hops(path: Path, since: float) -> list[dict[str, Any]]:
    """Worker-thread hops the server recorded at or after *since*."""
    if not path.exists():
        return []
    rows = (json.loads(line) for line in path.read_text().splitlines() if line.strip())
    return [row for row in rows if row["at"] >= since]


def test_relayed_turns_make_no_recovery_hop_when_recovery_is_off(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    set_fallback_mock_llm(mock_url, key="default", text="Done.")
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    hops_file = tmp_path / "worker-hops.jsonl"
    with server_runner(
        tmp_path / "stack",
        server_bootstrap=_RECOVERY_OFF_HOPS_BOOTSTRAP,
        server_env={"E2E_WORKER_HOPS_FILE": str(hops_file)},
        server_cwd=_REPO,
    ) as stack:
        stack.start_host(cwd=_REPO)
        spec = {
            "name": f"recovery-off-{uuid.uuid4().hex[:8]}",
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
            server_log = stack.log_path("server").read_text(errors="replace")

    targets = Counter(hop["target"] for hop in hops)
    recovery_hops = sum(targets[name] for name in _RECOVERY_TARGETS)
    print(
        json.dumps(
            {
                "scenario": "worker hops during 5 relayed turns, recovery off",
                "server": next(
                    (ln for ln in server_log.splitlines() if "imports from:" in ln), None
                ),
                "recovery_hops": recovery_hops,
                "worker_hops": len(hops),
                "top_targets": targets.most_common(8),
            }
        )
    )
    # Positive evidence: every turn ran on the host's runner and was relayed back,
    # and the recorder saw the server's other worker hops in the same window.
    assert [t.get("status") for t in turns] == ["completed"] * _TURNS, turns
    assert len(hops) > recovery_hops, targets
    assert recovery_hops == 0, (
        f"{recovery_hops} worker-thread hops into recovery bookkeeping across {_TURNS} relayed "
        f"turns with host-session recovery off (expected 0: nothing can be recorded): {targets}"
    )
