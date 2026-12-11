"""E2E: an MCP tool's question reaches the user after a short rate limit, not a silent decline.

A real host daemon and the runners it launches reach the e2e ``live_server`` through an
in-test front door. The agent's MCP server (``elicitation_enum_mcp_server``) asks which
environment to deploy to; the runner surfaces that question as an approval card with
``POST /v1/sessions/{id}/events`` (``type: mcp_elicitation``), and a test-side resolver
answers the card with ``prod`` once it appears.

While armed, the door answers one session's ``mcp_elicitation`` POST with HTTP 429 and
``Retry-After`` for 10 s, counted from the first one it refuses. A 429 means the server
did not take the request, so the runner can wait it out: the card appears once the limit
lifts and the tool gets the user's answer, not an automatic decline. A control session
with no limit gets its card at once.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_mcp_elicitation_rate_limited_e2e.py -v --timeout 600
"""

from __future__ import annotations

import io
import itertools
import sys
import tarfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.host import isolated_host
from tests._helpers.request_rate_limiter import DoorRequest, RequestRateLimiter
from tests._helpers.session import post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    lookup_agent_id,
    poll_session_until_terminal,
    send_user_message_to_session,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ELICITATION_MCP_SERVER = (
    _REPO_ROOT / "tests" / "tools" / "fixtures" / "elicitation_enum_mcp_server.py"
)
_TOOL_NAME = "elicitation_mcp__deploy"
_ANSWER = "prod"
# How long the question's POST stays rate limited, counted from the first refused one.
_LIMIT_WINDOW_S = 10.0
_RETRY_AFTER_S = 2
# How long the resolver waits for a card before giving up on the session.
_CARD_TIMEOUT_S = 60.0


def _agent_bundle(name: str, model: str, mock_llm_base_url: str) -> bytes:
    """Build an agent bundle with the elicitation MCP fixture server."""
    config: dict[str, object] = {
        "name": name,
        "prompt": "When the user asks you to deploy, call the deploy tool with no arguments.",
        "executor": {
            "harness": "openai-agents",
            "model": model,
            "profile": "",
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": mock_llm_base_url},
        },
        "tools": {
            "elicitation_mcp": {
                "type": "mcp",
                "command": sys.executable,
                "args": [str(_ELICITATION_MCP_SERVER)],
            },
        },
    }
    with io.BytesIO() as buf:
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            data = yaml.dump(config).encode()
            info = tarfile.TarInfo(f"{name}.yaml")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()


def _is_question_for(session_id: str) -> Callable[[DoorRequest], bool]:
    """Match the runner's POST that surfaces an MCP question for *session_id*."""
    path = f"/v1/sessions/{session_id}/events"
    return lambda request: (
        request.method == "POST"
        and request.path == path
        and request.json_type() == "mcp_elicitation"
    )


@dataclass
class _Outcome:
    """What happened to one session's deploy call."""

    card_after_s: float | None
    tool_outputs: list[str]
    status: str
    error: object


def _deploy_and_answer(http: httpx.Client, mock: str, model: str, session_id: str) -> _Outcome:
    """Run one deploy turn, answering its card with ``prod`` as soon as it appears."""
    marker = f"DEPLOY_{uuid.uuid4().hex}"
    configure_mock_llm(
        mock,
        [
            {"tool_calls": [{"type": "function_call", "name": _TOOL_NAME, "arguments": "{}"}]},
            {"text": f"DEPLOY_DONE_{marker}"},
        ],
        match=marker,
    )
    card: dict[str, float] = {}

    def resolve() -> None:
        deadline = time.monotonic() + _CARD_TIMEOUT_S
        while time.monotonic() < deadline:
            pending = http.get(f"/v1/sessions/{session_id}").json().get("pending_elicitations")
            if pending:
                card["at"] = time.monotonic()
                http.post(
                    f"/v1/sessions/{session_id}/events",
                    json={
                        "type": "approval",
                        "data": {
                            "elicitation_id": pending[0]["elicitation_id"],
                            "action": "accept",
                            "content": {"answer": _ANSWER},
                        },
                    },
                    timeout=10.0,
                ).raise_for_status()
                return
            time.sleep(0.25)

    resolver = threading.Thread(target=resolve, daemon=True)
    resolver.start()
    sent_at = time.monotonic()
    response_id = send_user_message_to_session(
        http, session_id=session_id, content=f"{marker} please deploy."
    )
    body = poll_session_until_terminal(
        http, session_id=session_id, response_id=response_id, timeout=180
    )
    resolver.join(timeout=_CARD_TIMEOUT_S)
    items = http.get(f"/v1/sessions/{session_id}/items", params={"limit": 200}).json()
    outputs = [
        str(item.get("output"))
        for item in items.get("data", [])
        if item.get("type") == "function_call_output" and item.get("output") is not None
    ]
    return _Outcome(
        card_after_s=card["at"] - sent_at if "at" in card else None,
        tool_outputs=outputs,
        status=body.get("status"),
        error=body.get("error"),
    )


def _runner_log_tail(host_home: Path) -> str:
    logs = sorted((host_home / ".omnigent" / "logs" / "runner").glob("runner-*.log"))
    return "\n".join(f"--- {log.name}\n{log.read_text(errors='replace')[-2000:]}" for log in logs)


@pytest.mark.timeout(480)
def test_rate_limited_mcp_question_reaches_the_user_after_the_limit(
    live_server: str, http_client: httpx.Client, tmp_path: Path, mock_llm_server_url: str
) -> None:
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = RequestRateLimiter(
        parsed.hostname, parsed.port, retry_after_s=_RETRY_AFTER_S, window_s=_LIMIT_WINDOW_S
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    model = f"mock-elicit-429-{uuid.uuid4().hex[:6]}"
    agent_name = f"elicit-429-{uuid.uuid4().hex[:6]}"
    try:
        with isolated_host(
            tmp_path / "host",
            f"http://127.0.0.1:{door.port}",
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            registered = post_session_bundle(
                http_client.post,
                "/v1/sessions",
                _agent_bundle(agent_name, model, f"{mock_llm_server_url}/v1"),
                headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
            )
            assert registered.status_code in (200, 201, 409), registered.text[:500]
            agent_id = lookup_agent_id(http_client, agent_name)

            def new_session(title: str) -> str:
                created = http_client.post(
                    "/v1/sessions",
                    json={
                        "agent_id": agent_id,
                        "host_id": host.host_id,
                        "workspace": str(workspace),
                        "title": title,
                    },
                )
                assert created.is_success, f"create failed: {created.status_code} {created.text}"
                return created.json()["id"]

            # Control: with no limit, the question reaches the user at once.
            control = _deploy_and_answer(
                http_client, mock_llm_server_url, model, new_session("elicit-control")
            )
            limited_id = new_session("elicit-rate-limited")
            door.arm(_is_question_for(limited_id))
            limited = _deploy_and_answer(http_client, mock_llm_server_url, model, limited_id)
            runner_log = _runner_log_tail(host.home)
    finally:
        door.close()

    attempts = door.requests()
    timeline = "\n".join(
        f"  +{a.at - attempts[0].at:6.2f}s {'429' if a.limited else 'forwarded'}" for a in attempts
    )
    diagnostics = (
        f"\ncontrol: {control}\nrate-limited: {limited}"
        f"\nthe question's POSTs:\n{timeline or '  (none)'}\n{runner_log}"
    )
    # Positive evidence: the control's question reached the user, and the limited
    # session's question hit the rate limit.
    assert control.card_after_s is not None and any(
        f"elicit_answer:{_ANSWER}" in output for output in control.tool_outputs
    ), "the control session's question never reached the user" + diagnostics
    assert any(attempt.limited for attempt in attempts), (
        "the rate-limited session's question never hit the limit" + diagnostics
    )

    failures = []
    if limited.card_after_s is None:
        failures.append(
            f"the rate-limited session's question never reached the user within "
            f"{_CARD_TIMEOUT_S:.0f}s"
        )
    if not any(f"elicit_answer:{_ANSWER}" in output for output in limited.tool_outputs):
        failures.append(
            f"the tool didn't get the user's answer {_ANSWER!r}: {limited.tool_outputs}"
        )
    if any("elicit_answer:declined" in output for output in limited.tool_outputs):
        failures.append("the tool was told the user declined, though nobody was asked")
    forwarded = [attempt for attempt in attempts if not attempt.limited]
    if forwarded and forwarded[0].at - attempts[0].at < _LIMIT_WINDOW_S:
        failures.append("the question was forwarded before the limit lifted")
    gaps = [
        later.at - earlier.at for earlier, later in itertools.pairwise(attempts) if earlier.limited
    ]
    if gaps and min(gaps) < 0.9 * _RETRY_AFTER_S:
        failures.append(
            f"a re-send came {min(gaps):.2f}s after a 429; expected at least "
            f"{0.9 * _RETRY_AFTER_S:.2f}s (Retry-After: {_RETRY_AFTER_S})"
        )
    assert not failures, "\n".join(failures) + diagnostics
