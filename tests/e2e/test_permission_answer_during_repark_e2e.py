"""A permission verdict posted while the Claude hook is re-parking reaches that hook.

Three server replicas share one database behind a slice-keyed ingress, as a
host-sharded deployment does. A claude-native session's host key H starts on
replica A. The real ``claude_native`` permission hook runs as a subprocess and
POSTs its ``PermissionRequest`` with H, so A parks it. A is then SIGTERMed, as
a rollout does: the ingress moves H to B, the hook's held poll is cut, and it
re-POSTs with the same elicitation id. The ingress holds that re-POST. While
it is held, the user's allow verdict goes to the resolve URL keyed with H, so
it reaches B, which never saw the prompt. Then the held re-POST is released to
B as well.

Expected: the hook exits once with the allow decision and the prompt is no
longer pending. The test prints a JSON summary of what happened.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import signal
import subprocess
import sys
import threading
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from tests._helpers.native_session import create_native_session
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests.e2e.test_session_message_cross_replica_e2e import _SHARDED_SERVER, SliceKeyIngress

pytestmark = [pytest.mark.timeout(300), pytest.mark.min_server_version("0.26.0")]

_REPO = Path(__file__).resolve().parents[2]
_PERMISSION_PATH_SUFFIX = "/hooks/permission-request"
_REPLICA_EXIT_WAIT_S = 60.0
_HELD_ARRIVAL_WAIT_S = 60.0
_HOOK_EXIT_WAIT_S = 30.0
_DECISION = "allow"


class _HoldingIngress(SliceKeyIngress):
    """A slice-keyed ingress that holds the first permission-request POST after arming."""

    def __init__(
        self, replicas: dict[str, str], *, default: str, owners: dict[str, str], log: Path
    ) -> None:
        self.hold_armed = threading.Event()
        self.held_arrived = threading.Event()
        self.release_held = threading.Event()
        super().__init__(replicas, default=default, owners=owners, log=log)

    async def _forward(self, request: Request) -> Any:
        is_permission = request.method == "POST" and request.url.path.endswith(
            _PERMISSION_PATH_SUFFIX
        )
        if is_permission and self.hold_armed.is_set() and not self.held_arrived.is_set():
            self.held_arrived.set()
            await asyncio.to_thread(self.release_held.wait)
        return await super()._forward(request)


def _pending(client: httpx.Client, session_id: str, headers: dict[str, str]) -> list[dict]:
    """The session's outstanding approval prompts as the web UI sees them."""
    response = client.get(f"/v1/sessions/{session_id}", headers=headers)
    response.raise_for_status()
    return list(response.json().get("pending_elicitations") or [])


def _stop_hook(hook: subprocess.Popen[bytes]) -> None:
    if hook.poll() is None:
        hook.kill()
        hook.communicate(timeout=10)


def _run_repark(tmp_path: Path) -> dict[str, Any]:
    """Drive the scenario and return what happened."""
    host_key = uuid.uuid4().hex
    to_host = {OMNIGENT_SLICE_KEY_HEADER: host_key}
    config = tmp_path / "config"
    allowed = {"PATH", "LANG", "TMPDIR", "OMNIGENT_HARNESS_TMP_PARENT"}
    base_env = {k: v for k, v in os.environ.items() if k in allowed}
    server_env = {
        "OMNIGENT_DISABLE_CATALOG_LOOKUP": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_AUTH_PROVIDER": "header",
        "OMNIGENT_LOCAL_SINGLE_USER": "1",
        "OMNIGENT_CONFIG_HOME": str(config),
    }
    token = secrets.token_urlsafe(32)
    summary: dict[str, Any] = {
        "verdict_route": "host key",
        "host_key_owner_before": "a",
        "host_key_owner_after": "b",
        "default_replica": "c",
    }
    with ExitStack() as resources:
        # Replicas of one deployment share their database, artifacts and runner token.
        replica_a = resources.enter_context(
            server_runner(
                tmp_path / "a",
                server_cwd=_REPO,
                server_bootstrap=_SHARDED_SERVER,
                server_env=server_env,
                base_env=base_env,
                binding_token=token,
            )
        )
        shared = {
            "database_uri": replica_a.database_uri,
            "artifact_location": replica_a.artifact_location,
        }
        replica_b = resources.enter_context(
            server_runner(
                tmp_path / "b",
                server_cwd=_REPO,
                server_bootstrap=_SHARDED_SERVER,
                server_env=server_env,
                base_env=base_env,
                binding_token=token,
                **shared,
            )
        )
        replica_c = resources.enter_context(
            server_runner(
                tmp_path / "c",
                server_cwd=_REPO,
                server_bootstrap=_SHARDED_SERVER,
                server_env=server_env,
                base_env=base_env,
                binding_token=token,
                **shared,
            )
        )
        ingress = resources.enter_context(
            _HoldingIngress(
                {"a": replica_a.base_url, "b": replica_b.base_url, "c": replica_c.base_url},
                default="c",
                owners={host_key: "a"},
                log=tmp_path / "ingress.jsonl",
            )
        )
        # A failure before the release must not leave the held re-POST blocking shutdown.
        resources.callback(ingress.release_held.set)
        client = resources.enter_context(
            httpx.Client(
                base_url=ingress.url,
                headers={"x-omnigent-background-session-titles": "off"},
                timeout=60,
                trust_env=False,
            )
        )

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        session = create_native_session(
            client,
            ingress.url,
            harness="claude",
            metadata={"title": "Repark", "workspace": str(workspace)},
            headers=to_host,
        )
        session_id = session["session_id"]
        # The bridge dir the hook reads for the active Omnigent session.
        bridge = tmp_path / "bridge"
        bridge.mkdir()
        (bridge / "bridge.json").write_text(
            json.dumps({"active_session_id": session_id, "conversation_id": session_id})
        )
        hook_home = tmp_path / "hook-home"
        hook_home.mkdir()
        hook_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(hook_home),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            "PYTHONPATH": str(_REPO),
            # What a runner's hook process inherits in managed mode: the host key.
            "OMNIGENT_RUNNER_SLICE_KEY": host_key,
            "OMNIGENT_HOST_SLICE_KEY_ENABLED": "1",
            "OMNIGENT_NO_UPDATE_CHECK": "1",
        }
        payload = {
            "session_id": str(uuid.uuid4()),
            "transcript_path": str(workspace / "transcript.jsonl"),
            "cwd": str(workspace),
            "permission_mode": "default",
            "hook_event_name": "PermissionRequest",
            "tool_name": "Bash",
            "tool_input": {"command": "echo marker-repark"},
        }
        hook = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "omnigent.harnesses.claude_native.hook",
                "permission-request",
                "--bridge-dir",
                str(bridge),
                "--omnigent-server-url",
                ingress.url,
                "--omnigent-auth-headers-json",
                "{}",
            ],
            cwd=_REPO,
            env=hook_env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        resources.callback(_stop_hook, hook)
        assert hook.stdin is not None
        hook.stdin.write(json.dumps(payload).encode())
        hook.stdin.close()
        # Claude Code closes the hook's stdin after the payload; communicate() must not touch it.
        hook.stdin = None

        poll_until(lambda: bool(_pending(client, session_id, to_host)), timeout_s=60)
        eid = _pending(client, session_id, to_host)[0]["elicitation_id"]
        summary["elicitation_id"] = eid
        summary["hook_parked_on_a"] = hook.poll() is None

        # Hold the re-POST the hook sends after its held poll is cut.
        ingress.hold_armed.set()
        replica_a.server.send_signal(signal.SIGTERM)
        try:
            replica_a.server.wait(timeout=_REPLICA_EXIT_WAIT_S)
            summary["replica_a_exit"] = "after SIGTERM"
        except subprocess.TimeoutExpired:
            replica_a.server.kill()
            replica_a.server.wait(timeout=10)
            summary["replica_a_exit"] = "SIGKILL after grace"
        ingress.owners[host_key] = "b"
        summary["hook_reposted_and_held"] = ingress.held_arrived.wait(_HELD_ARRIVAL_WAIT_S)

        # The user's allow verdict while the hook is parked on no replica.
        resolved = client.post(
            f"/v1/sessions/{session_id}/elicitations/{eid}/resolve",
            json={"action": "accept"},
            headers=to_host,
        )
        summary["resolve_status"] = resolved.status_code

        ingress.release_held.set()
        try:
            stdout, stderr = hook.communicate(timeout=_HOOK_EXIT_WAIT_S)
            summary["hook_exited"] = True
        except subprocess.TimeoutExpired:
            _stop_hook(hook)
            stdout, stderr = hook.communicate(timeout=10)
            summary["hook_exited"] = False
        summary["hook_exit_code"] = hook.returncode
        lines = [line for line in stdout.decode(errors="replace").splitlines() if line.strip()]
        summary["hook_stdout_lines"] = len(lines)
        summary["hook_stdout"] = lines[0][:400] if lines else ""
        summary["decision_behavior"] = None
        if lines:
            try:
                decision = json.loads(lines[0])
                summary["decision_behavior"] = (
                    decision.get("hookSpecificOutput", {}).get("decision", {}).get("behavior")
                )
            except ValueError:
                summary["decision_behavior"] = "unparseable"
        summary["hook_stderr_tail"] = stderr.decode(errors="replace")[-600:]
        summary["pending_after"] = [
            item["elicitation_id"] for item in _pending(client, session_id, to_host)
        ]
        summary["hops"] = [
            {key: hop.get(key) for key in ("method", "path", "key", "replica", "status")}
            for hop in ingress.hops
            if hop["path"].endswith(_PERMISSION_PATH_SUFFIX) or "/elicitations/" in hop["path"]
        ]
    return summary


def _assert_verdict_delivered_once(summary: dict[str, Any]) -> None:
    """Print the summary, then assert the allow decision reached the hook exactly once."""
    print(json.dumps(summary, sort_keys=True))
    delivered = (
        summary["hook_exited"]
        and summary["hook_exit_code"] == 0
        and summary["hook_stdout_lines"] == 1
        and summary["decision_behavior"] == _DECISION
    )
    assert summary["resolve_status"] == 202, summary
    assert delivered and summary["pending_after"] == [], (
        "The allow verdict did not reach the re-parking permission hook once, "
        f"or the prompt stayed pending. Evidence: {json.dumps(summary, sort_keys=True)}"
    )


def test_host_keyed_verdict_during_repark_is_delivered_once(tmp_path: Path) -> None:
    """A verdict keyed with the host's key reaches the replica that owns the re-POST."""
    _assert_verdict_delivered_once(_run_repark(tmp_path))
