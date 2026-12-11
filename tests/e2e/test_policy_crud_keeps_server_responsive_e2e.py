"""E2E: creating, editing and deleting policies on a slow database doesn't freeze the server.

Agents add and edit session policies through ``/v1/sessions/{id}/policies``, and
admins manage default policies through ``/v1/policies``. Each change is a write
transaction on the policy store. If those writes run on the server's event loop,
a slow database turns every policy change into a stall of every request and
socket message the server handles.

The server is real; the database is SQLite. A bootstrap fault slows the policy
store's writes: while the test's delay file exists, every ``INSERT``, ``UPDATE``
or ``DELETE`` on the ``policies`` table waits that long, in whichever thread runs
it, and records whether that thread was the server's event loop. Nothing else is
slowed. The test creates, renames and deletes a session policy and a default
policy while a probe GETs ``/health`` back to back. Each change must succeed,
must have gone through the slowed write, none of those writes may run on the
loop, and every probe call overlapping the changes must answer within the limit.

Run:
    uv run --no-sync pytest tests/e2e/test_policy_crud_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import ResponsivenessProbe, assert_responsive, rest_probe
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per statement keeps
# setup fast: the delay applies only while the test's file exists.
_SLOW_POLICY_WRITES_BOOTSTRAP = """
import os
import re
import threading
import time

import uvicorn.server
from sqlalchemy import event
from sqlalchemy.engine import Engine

_DELAY_FILE = os.environ["E2E_POLICY_WRITE_DELAY_FILE"]
_HITS_FILE = os.environ["E2E_POLICY_WRITE_HITS_FILE"]
_POLICY_WRITE = re.compile(
    r"^\\s*(INSERT\\s+INTO|UPDATE|DELETE\\s+FROM)\\s+\\"?policies\\"?\\s",
    re.IGNORECASE,
)
_loop_threads = set()


@event.listens_for(Engine, "before_cursor_execute")
def _slow_policy_writes(conn, cursor, statement, parameters, context, executemany):
    if not _POLICY_WRITE.search(statement):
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


_serve = uvicorn.server.Server.serve


async def _serve_noting_loop_thread(self, *args, **kwargs):
    _loop_threads.add(threading.get_ident())
    return await _serve(self, *args, **kwargs)


uvicorn.server.Server.serve = _serve_noting_loop_thread

from omnigent.cli import main

main()
"""
_POLICY_WRITE_DELAY_S = 1.0
# A healthy call answers in milliseconds meanwhile; a write on the loop holds
# every call for the whole delay.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
_URL_POLICY = {"type": "url", "handler": "https://example.com/policies/eval"}
# Default policies take registered python handlers only.
_DEFAULT_POLICY = {
    "type": "python",
    "handler": "omnigent.policies.builtins.safety.max_tool_calls_per_session",
}


def _hits(path: Path) -> list[tuple[float, str]]:
    """The fault's record of each slowed policy write: ``(wall time, loop|worker)``."""
    if not path.exists():
        return []
    rows = (line.split() for line in path.read_text().splitlines() if line.strip())
    return [(float(at), where) for at, where in rows]


def _session(client: httpx.Client) -> str:
    """Create a session to attach policies to; nothing needs to run in it."""
    name = f"policy-crud-{uuid.uuid4().hex[:6]}"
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
        headers=_INTERNAL,
    )
    created.raise_for_status()
    return str(created.json()["session_id"])


def test_policy_changes_on_a_slow_database_keep_other_requests_fast(tmp_path: Path) -> None:
    delay_file = tmp_path / "policy-write-delay-seconds"
    hits_file = tmp_path / "policy-write-hits"
    with (
        server_runner(
            tmp_path / "stack",
            server_bootstrap=_SLOW_POLICY_WRITES_BOOTSTRAP,
            server_env={
                "E2E_POLICY_WRITE_DELAY_FILE": str(delay_file),
                "E2E_POLICY_WRITE_HITS_FILE": str(hits_file),
            },
            server_cwd=_REPO,
            health_timeout=300,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        session_id = _session(client)
        session_policies = f"/v1/sessions/{session_id}/policies"
        with (
            rest_probe(stack.base_url, "/health") as health_call,
            ResponsivenessProbe(health_call, name="health") as health,
        ):
            health.wait_for_samples(5)
            delay_file.write_text(str(_POLICY_WRITE_DELAY_S))
            started, started_wall = ResponsivenessProbe.mark(), time.time()
            try:
                made = client.post(
                    session_policies, json={"name": "guard", **_URL_POLICY}, headers=_INTERNAL
                )
                made.raise_for_status()
                session_policy = made.json()["id"]
                renamed = client.patch(
                    f"{session_policies}/{session_policy}",
                    json={"name": "guard-renamed"},
                    headers=_INTERNAL,
                )
                deleted = client.delete(f"{session_policies}/{session_policy}", headers=_INTERNAL)
                made_default = client.post(
                    "/v1/policies",
                    json={"name": "org-guard", **_DEFAULT_POLICY},
                    headers=_INTERNAL,
                )
                made_default.raise_for_status()
                default_policy = made_default.json()["id"]
                renamed_default = client.patch(
                    f"/v1/policies/{default_policy}",
                    json={"name": "org-guard-renamed"},
                    headers=_INTERNAL,
                )
                deleted_default = client.delete(
                    f"/v1/policies/{default_policy}", headers=_INTERNAL
                )
                ended, ended_wall = ResponsivenessProbe.mark(), time.time()
            finally:
                delay_file.unlink(missing_ok=True)
            window = health.window(started, ended, label="GET /health while changing policies")
        listed = client.get(session_policies, headers=_INTERNAL)
        listed_defaults = client.get("/v1/policies", headers=_INTERNAL)

    # Positive evidence: every change took effect, through the slowed writes.
    assert renamed.status_code == 200 and renamed.json()["name"] == "guard-renamed", renamed.text
    assert deleted.status_code in (200, 204), deleted.text
    assert renamed_default.status_code == 200, renamed_default.text
    assert renamed_default.json()["name"] == "org-guard-renamed", renamed_default.text
    assert deleted_default.status_code in (200, 204), deleted_default.text
    assert all(p["id"] != session_policy for p in listed.json()["data"]), listed.text
    assert all(p["id"] != default_policy for p in listed_defaults.json()["data"]), (
        listed_defaults.text
    )
    during = [where for at, where in _hits(hits_file) if started_wall <= at <= ended_wall]
    # Two creates, two renames and two deletes, one slowed write each at least.
    assert len(during) >= 6, f"expected >= 6 slowed policy writes: {during}"
    print(json.dumps(window.as_dict()))
    print(json.dumps({"policy_writes": during}))
    on_loop = during.count("loop")
    assert on_loop == 0, (
        f"policy store writes on the event loop: {on_loop} of {len(during)} (expected 0)\n"
        f"{window.describe()}"
    )
    assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
