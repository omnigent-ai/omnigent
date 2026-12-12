"""E2E: a runner-held timer still wakes its session when its fire POST is rate limited.

A real host daemon and the runners it launches reach the e2e ``live_server`` through an
in-test front door. The agent sets a 15 s timer with ``sys_timer_set``; timers that short
stay in the runner, which posts ``[System: timer … fired]`` to the session's events when
it fires, starting a new turn.

While armed, the door answers that fire POST with HTTP 429 and ``Retry-After`` for 10 s,
counted from the first one it refuses. A 429 means the server did not take the message, so
the runner can wait it out: the session wakes once the limit lifts, and the fire message
reaches the server once. Each re-send waits at least the server's ``Retry-After``.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_timer_fire_rate_limited_e2e.py -v --timeout 600
"""

from __future__ import annotations

import itertools
import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.request_rate_limiter import DoorRequest, RequestRateLimiter
from tests.e2e.conftest import (
    configure_mock_llm,
    lookup_agent_id,
    poll_session_until_terminal,
    register_inline_agent,
    send_user_message_to_session,
)

_TIMER_S = 15
# How long the fire POST stays rate limited, counted from the first refused one.
_LIMIT_WINDOW_S = 10.0
_RETRY_AFTER_S = 2
# The timer fires at +15 s; the limit lasts 10 s past that; leave room for the wake turn.
_WAKE_TIMEOUT_S = 90.0


def _is_timer_fire_for(session_id: str) -> Callable[[DoorRequest], bool]:
    """Match the runner's POST that delivers a fired timer to *session_id*."""
    path = f"/v1/sessions/{session_id}/events"
    return lambda request: (
        request.method == "POST"
        and request.path == path
        and request.json_type() == "message"
        and b"[System: timer " in request.body
    )


def _items(http: httpx.Client, session_id: str) -> list[dict]:
    response = http.get(f"/v1/sessions/{session_id}/items", params={"limit": 200})
    response.raise_for_status()
    return response.json().get("data", [])


def _runner_log_tail(host_home: Path) -> str:
    logs = sorted((host_home / ".omnigent" / "logs" / "runner").glob("runner-*.log"))
    return "\n".join(f"--- {log.name}\n{log.read_text(errors='replace')[-2000:]}" for log in logs)


@pytest.mark.timeout(420)
@pytest.mark.min_runner_version("0.26.0")
def test_rate_limited_timer_fire_still_wakes_the_session(
    live_server: str, http_client: httpx.Client, tmp_path: Path, mock_llm_server_url: str
) -> None:
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = RequestRateLimiter(
        parsed.hostname, parsed.port, retry_after_s=_RETRY_AFTER_S, window_s=_LIMIT_WINDOW_S
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    note = f"TIMER_NOTE_{uuid.uuid4().hex}"
    woke = f"WOKE_{uuid.uuid4().hex}"
    try:
        with isolated_host(
            tmp_path / "host",
            f"http://127.0.0.1:{door.port}",
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_name = register_inline_agent(
                http_client,
                name=f"timer-429-{uuid.uuid4().hex[:6]}",
                harness="openai-agents",
                model="gpt-5.4",
                profile="",
                prompt="Follow the user's instruction exactly.",
                mock_llm_base_url=f"{mock_llm_server_url}/v1",
            )
            created = http_client.post(
                "/v1/sessions",
                json={
                    "agent_id": lookup_agent_id(http_client, agent_name),
                    "host_id": host.host_id,
                    "workspace": str(workspace),
                    "title": "timer-429",
                },
            )
            assert created.is_success, f"create failed: {created.status_code} {created.text}"
            session_id = created.json()["id"]
            trigger = f"SET_TIMER_{uuid.uuid4().hex}"
            arguments = {"seconds": _TIMER_S, "note": note}
            configure_mock_llm(
                mock_llm_server_url,
                [
                    {
                        "tool_calls": [
                            {
                                "call_id": f"call_{uuid.uuid4().hex[:12]}",
                                "name": "sys_timer_set",
                                "arguments": json.dumps(arguments),
                            }
                        ]
                    },
                    {"text": f"TIMER_SET_{trigger}"},
                ],
                match=trigger,
                required_tools=["sys_timer_set"],
            )
            # The fired timer carries the note, which routes the wake turn's reply.
            configure_mock_llm(mock_llm_server_url, [{"text": woke}], match=note)
            door.arm(_is_timer_fire_for(session_id))
            response_id = send_user_message_to_session(
                http_client, session_id=session_id, content=f"{trigger} set the timer."
            )
            poll_session_until_terminal(
                http_client, session_id=session_id, response_id=response_id, timeout=120
            )
            set_at = time.monotonic()
            deadline = set_at + _TIMER_S + _WAKE_TIMEOUT_S
            items: list[dict] = []
            while time.monotonic() < deadline:
                items = _items(http_client, session_id)
                if woke in json.dumps(items):
                    break
                time.sleep(1)
            runner_log = _runner_log_tail(host.home)
    finally:
        door.close()

    fires = door.requests()
    timeline = "\n".join(
        f"  +{fire.at - fires[0].at:6.2f}s {'429' if fire.limited else 'forwarded'}"
        for fire in fires
    )
    diagnostics = f"\nthe timer's fire POSTs:\n{timeline or '  (none)'}\n{runner_log}"
    # Positive evidence: the timer fired and its POST hit the rate limit.
    assert any(fire.limited for fire in fires), (
        "the timer's fire POST never hit the rate limit, so the test did not exercise it"
        + diagnostics
    )

    failures = []
    if woke not in json.dumps(items):
        failures.append(
            f"the session never woke within {_WAKE_TIMEOUT_S:.0f}s of the timer firing"
        )
    delivered = [
        item
        for item in items
        if item.get("type") == "message" and "[System: timer " in json.dumps(item)
    ]
    if len(delivered) > 1:
        failures.append(f"the fired timer reached the session {len(delivered)} times")
    gaps = [
        later.at - earlier.at for earlier, later in itertools.pairwise(fires) if earlier.limited
    ]
    if gaps and min(gaps) < 0.9 * _RETRY_AFTER_S:
        failures.append(
            f"a re-send came {min(gaps):.2f}s after a 429; expected at least "
            f"{0.9 * _RETRY_AFTER_S:.2f}s (Retry-After: {_RETRY_AFTER_S})"
        )
    assert not failures, "\n".join(failures) + diagnostics
