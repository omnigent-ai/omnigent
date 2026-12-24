"""E2E: a sub-agent create returns by its runner-notify deadline when runner setup is slow."""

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
from tests._helpers.compat import compat_runner_python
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
# Test environment only: the host's runners load this, so their session-setup route waits
# _SLOW_SETUP_S before it runs and then logs whether it succeeded.
_SLOW_SETUP_SITECUSTOMIZE = textwrap.dedent(
    """
    import os
    import sys

    _DELAY_S = float(os.environ["E2E_RUNNER_SETUP_DELAY_S"])
    _LOG = os.environ["E2E_RUNNER_SETUP_LOG"]


    def _note(event, session_id):
        with open(_LOG, "a") as log:
            log.write(f"{event} {session_id}\\n")


    def _patch(routing):
        # Wrap APIRoute.handle, not starlette's Route.handle: on fastapi 0.162
        # APIRoute dispatches included routes through its own handle (calling
        # the effective route context's ASGI app directly), so the starlette
        # method never runs for them.
        handle = routing.APIRoute.handle

        async def slow_setup(self, scope, receive, send):
            fastapi_scope = scope.get("fastapi")
            effective = (
                fastapi_scope.get("effective_route_context")
                if isinstance(fastapi_scope, dict)
                else None
            )
            # The prefix-applied template on fastapi 0.162 (the original
            # route object's path lacks the include prefix); the route's own
            # path otherwise.
            path = getattr(effective, "path", None) or getattr(self, "path", "")
            if (
                scope.get("type") == "http"
                and scope.get("method") == "POST"
                and path == "/v1/sessions"
                and "omnigent.runner.app" in sys.modules
            ):
                import asyncio
                import json

                body = b""
                while True:
                    message = await receive()
                    body += message.get("body", b"")
                    if not message.get("more_body"):
                        break
                session_id = json.loads(body or b"{}").get("session_id")
                statuses = []
                replayed = []

                async def replay():
                    if replayed:
                        return await receive()
                    replayed.append(True)
                    return {"type": "http.request", "body": body, "more_body": False}

                async def record(message):
                    if message["type"] == "http.response.start":
                        statuses.append(message["status"])
                    await send(message)

                _note("start", session_id)
                await asyncio.sleep(_DELAY_S)
                try:
                    result = await handle(self, scope, replay, record)
                except BaseException:
                    _note("err", session_id)
                    raise
                ok = len(statuses) == 1 and 200 <= statuses[0] < 300
                _note("ok" if ok else "err", session_id)
                return result
            return await handle(self, scope, receive, send)

        routing.APIRoute.handle = slow_setup


    import fastapi.routing

    _patch(fastapi.routing)
    """
)


def _transcript(client: httpx.Client, session_id: str) -> str:
    response = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 200})
    response.raise_for_status()
    return json.dumps(response.json()["data"])


@pytest.mark.min_server_version("0.26.0")
@pytest.mark.skipif(
    compat_runner_python() is not None,
    reason="the slow-setup shim reaches runners through PYTHONPATH, which a pinned runner ignores",
)
@pytest.mark.timeout(600)
@pytest.mark.parametrize("create", ["agent_id", "config_path"])
def test_sub_agent_create_returns_by_its_runner_notify_deadline(
    tmp_path: Path, isolated_mock_llm_server_url: str, create: str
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

    def setups() -> list[tuple[str, str]]:
        """Each runner setup event: ("start" | "ok" | "err", session id)."""
        return [tuple(line.split()) for line in setup_log.read_text().splitlines()]

    def setups_finished() -> bool:
        events = setups()
        starts = [sid for event, sid in events if event == "start"]
        return len(starts) >= 2 and len(events) == 2 * len(starts)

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
            # config_path: the child is a new agent the lead uploads from its workspace, so
            # the server creates it through the bundled (multipart) create.
            (workspace / "child.yaml").write_text(
                yaml.safe_dump({**spec, "name": "child", "spawn": False})
            )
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
                "arguments": json.dumps(
                    {
                        **(
                            {"agent_id": agent_id}
                            if create == "agent_id"
                            else {"config_path": "child.yaml"}
                        ),
                        "title": "Child",
                        "message": task,
                    }
                ),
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
            assert child, result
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
            poll_until(setups_finished, timeout_s=120)
            assert ("ok", child) in setups(), setups()
            assert not [event for event in setups() if event[0] == "err"], setups()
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
