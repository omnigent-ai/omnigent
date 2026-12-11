"""E2E: a sub-agent create waits at most its 10 s runner-notify deadline.

When an agent creates a sub-agent session (``sys_session_create`` with the default
placement), the server stores it and then notifies the parent's runner, which sets the
child up: it resolves the spec and starts the harness. The server gives that notify 10
seconds. When the runner takes longer, the server logs "Failed to notify runner" and
returns the created session, and the runner finishes the setup on its own.

A runner connected through the server's tunnel ignored that deadline: its transport never
applied the httpx timeout, so the create waited for the runner's whole setup. In
production, sub-agent setup takes p50/p90/p99 2.3/7.8/21.1 s, with Codex-native children
the slowest.

The server, host, runner and ``openai-agents`` harness are real processes; only the model is
scripted. Environment precondition: the test gives the host (and so its runners, which
inherit ``PYTHONPATH``) a ``sitecustomize`` that makes the runner's own session-setup
route (``POST /v1/sessions`` on the runner) wait ``_SLOW_SETUP_S`` before it runs. That
recreates a production-slow sub-agent setup on the runner side. It is identical on every
branch, and it changes nothing in the server, whose deadline is what this test checks.

The lead agent then creates a sub-agent with a first task:

- the server's own time for that create (its access log's duration) stays within the deadline
  plus a margin;
- the create still waited for the runner up to the deadline (so the slow setup did run);
- the sub-agent answers its first task exactly once.
"""

from __future__ import annotations

import json
import os
import re
import textwrap
import uuid
from pathlib import Path

import httpx
import pytest
import yaml

from dev.repro_env.runtime import write_model_config
from tests._helpers.mock_llm import captured_tool_result
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle, send_user_text
from tests.e2e.conftest import configure_mock_llm, get_mock_requests, set_fallback_mock_llm

_REPO = Path(__file__).resolve().parents[2]
# Above the server's 10 s notify deadline, inside production's sub-agent setup tail.
_SLOW_SETUP_S = 15.0
_NOTIFY_DEADLINE_S = 10.0
_MAX_CREATE_S = 12.0
_ACCESS_LINE = re.compile(
    r'"POST /v1/sessions HTTP/1\.1" (\d{3}) [^"]*?([0-9.]+)ms rid=\S+ ua="omnigent-runner/'
)
_SLOW_SETUP_SITECUSTOMIZE = textwrap.dedent(
    """
    import os
    import sys

    _DELAY_S = float(os.environ["E2E_RUNNER_SETUP_DELAY_S"])
    _LOG = os.environ["E2E_RUNNER_SETUP_LOG"]


    def _note(event):
        with open(_LOG, "a") as log:
            log.write(event + "\\n")


    def _patch(routing):
        handle = routing.Route.handle

        async def slow_setup(self, scope, receive, send):
            if (
                scope.get("type") == "http"
                and scope.get("method") == "POST"
                and getattr(self, "path", "") == "/v1/sessions"
                and "omnigent.runner.app" in sys.modules
            ):
                import asyncio

                _note("start")
                try:
                    await asyncio.sleep(_DELAY_S)
                    return await handle(self, scope, receive, send)
                finally:
                    _note("done")
            return await handle(self, scope, receive, send)

        routing.Route.handle = slow_setup


    import starlette.routing

    _patch(starlette.routing)
    """
)


def _transcript(client: httpx.Client, session_id: str) -> str:
    response = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 200})
    response.raise_for_status()
    return json.dumps(response.json()["data"])


@pytest.mark.timeout(600)
def test_sub_agent_create_returns_by_its_runner_notify_deadline(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock = isolated_mock_llm_server_url
    config = tmp_path / "config"
    write_model_config(config, mock, "claude-sonnet-4-20250514", "gpt-4o")
    allowed = {"PATH", "LANG", "TMPDIR", "OMNIGENT_HARNESS_TMP_PARENT"}
    base_env = {k: v for k, v in os.environ.items() if k in allowed}
    env = {
        "OMNIGENT_DISABLE_CATALOG_LOOKUP": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
        "OMNIGENT_AUTH_PROVIDER": "header",
        "OMNIGENT_LOCAL_SINGLE_USER": "1",
    }
    stub = tmp_path / "slow-runner-setup"
    stub.mkdir()
    (stub / "sitecustomize.py").write_text(_SLOW_SETUP_SITECUSTOMIZE)
    setup_log = tmp_path / "runner-setups.log"
    setup_log.touch()

    def setups() -> tuple[int, int]:
        events = setup_log.read_text().split()
        return events.count("start"), events.count("done")

    run = uuid.uuid4().hex[:8]
    with server_runner(
        tmp_path / "stack",
        server_cwd=_REPO,
        server_env={**env, "OMNIGENT_CONFIG_HOME": str(config)},
        base_env=base_env,
    ) as stack:
        stack.start_host(
            env={
                **env,
                "PYTHONPATH": str(stub),
                "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "E2E_RUNNER_SETUP_DELAY_S,E2E_RUNNER_SETUP_LOG",
                "E2E_RUNNER_SETUP_DELAY_S": str(_SLOW_SETUP_S),
                "E2E_RUNNER_SETUP_LOG": str(setup_log),
            },
            cwd=_REPO,
        )
        with httpx.Client(base_url=stack.base_url, timeout=120, trust_env=False) as client:
            poll_until(
                lambda: [
                    host
                    for host in client.get("/v1/hosts").json().get("hosts", [])
                    if host.get("status") == "online"
                ],
                timeout_s=90,
            )
            host_id = client.get("/v1/hosts").json()["hosts"][0]["host_id"]
            set_fallback_mock_llm(mock, key="_policy_llm_", text='{"action":"allow","reason":""}')
            spec = {
                "name": "lead",
                "prompt": "Coordinate session work.",
                "spawn": True,
                "executor": {
                    "harness": "openai-agents",
                    "model": "gpt-4o",
                    "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock}/v1"},
                },
                "skills_filter": "none",
            }
            workspace = tmp_path / "lead-ws"
            workspace.mkdir()
            created = post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"agent.yaml": yaml.safe_dump(spec).encode()}),
                metadata={"title": "Lead", "host_id": host_id, "workspace": str(workspace)},
            )
            created.raise_for_status()
            lead = created.json()["session_id"]
            agent_id = client.get(f"/v1/sessions/{lead}").json()["agent_id"]

            def lead_runner_online() -> bool:
                runner_id = client.get(f"/v1/sessions/{lead}").json().get("runner_id")
                if not runner_id:
                    return False
                status = client.get(f"/v1/runners/{runner_id}/status")
                return status.status_code == 200 and status.json().get("online") is True

            poll_until(lead_runner_online, timeout_s=180)

            # Equal-length markers, so the scripted model routes each request to its own queue.
            ask, done = f"ASK_{run}", f"END_{run}"
            task, reply = f"TSK_{run}", f"RPL_{run}"
            call_id = f"child-{run}"
            call = {
                "name": "sys_session_create",
                "arguments": json.dumps({"agent_id": agent_id, "title": "Child", "message": task}),
                "call_id": call_id,
            }
            configure_mock_llm(mock, [{"text": reply}], match=task)
            configure_mock_llm(
                mock,
                [{"tool_calls": [call]}, {"text": done}],
                match=ask,
                required_tools=["sys_session_create"],
            )
            send_user_text(client, session_id=lead, text=ask)
            poll_until(lambda: done in _transcript(client, lead), timeout_s=180)
            result = json.loads(captured_tool_result(get_mock_requests(mock), call_id))
            child = result.get("conversation_id")
            assert child and result.get("kind") == "sub_agent", result
            poll_until(lambda: reply in _transcript(client, child), timeout_s=120)

            def turn_requests() -> list[str]:
                """The sub-agent's own model requests: its task, its prompt, not the lead's."""
                bodies = [json.dumps(request) for request in get_mock_requests(mock)]
                return [
                    body
                    for body in bodies
                    if task in body and spec["prompt"] in body and ask not in body
                ]

            answered_with = len(turn_requests())
            # Every runner setup that started has finished, the sub-agent's late one included,
            # and the sub-agent is idle: a first turn the late setup re-ran would show now.
            poll_until(lambda: setups()[0] >= 2 and setups()[0] == setups()[1], timeout_s=120)
            poll_until(
                lambda: client.get(f"/v1/sessions/{child}").json().get("status") == "idle",
                timeout_s=60,
            )
            child_transcript = _transcript(client, child)
            assert len(turn_requests()) == answered_with, turn_requests()
            child_items = json.loads(child_transcript)

        logs = sorted((stack.server_home / ".omnigent" / "logs" / "server").glob("server-*.log"))
        creates = [
            (int(match.group(1)), float(match.group(2)) / 1000)
            for log in logs
            for match in _ACCESS_LINE.finditer(log.read_text(errors="replace"))
        ]

    # One first turn: its task once, one assistant answer, after the late setup finished.
    messages = [item for item in child_items if item.get("type") == "message"]
    roles = [message.get("role") or message.get("data", {}).get("role") for message in messages]
    assert roles.count("assistant") == 1, roles
    assert child_transcript.count(task) == 1, child_transcript
    assert child_transcript.count(reply) == 1, child_transcript
    # The runner's one create of the sub-agent, timed by the server itself.
    assert len(creates) == 1, creates
    status, create_s = creates[0]
    assert status == 201, creates
    print(json.dumps({"child_create_s": create_s, "budget_s": _MAX_CREATE_S}))
    # Positive evidence: the create waited on the slow runner setup up to the deadline.
    assert create_s >= _NOTIFY_DEADLINE_S - 0.5, creates
    assert create_s <= _MAX_CREATE_S, (
        f"The sub-agent create held for {create_s:.1f}s, past its {_NOTIFY_DEADLINE_S:g}s "
        f"runner-notify deadline (budget {_MAX_CREATE_S:g}s)"
    )
