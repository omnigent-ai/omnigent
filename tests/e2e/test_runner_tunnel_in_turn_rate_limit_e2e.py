"""E2E: a turn in flight survives a minute-long rate limit on its runner's tunnel.

A real host daemon and its runner reach the e2e ``live_server`` through
``RunnerTunnelLimiter``. The mock LLM holds the turn's one reply for 75 s, so the turn is
in flight when, 5 s in, the limiter drops the runner's tunnel and answers its upgrades with
HTTP 429 and a fixed ``Retry-After: 2`` for 60 s, as a platform limiter does.

The server keeps a lost runner's turn for a 90 s grace. While a turn is in flight the
runner keeps its redials near the server's hint instead of doubling toward a minute, so it
is back soon after the limit lifts, the turn finishes and its reply reaches the session.
Each redial still waits at least the hint.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_runner_tunnel_in_turn_rate_limit_e2e.py -v
"""

from __future__ import annotations

import itertools
import json
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from tests._helpers.host import isolated_host
from tests._helpers.runner_tunnel_limiter import RunnerTunnelLimiter
from tests.e2e.conftest import (
    configure_mock_llm,
    lookup_agent_id,
    poll_session_until_terminal,
    register_inline_agent,
    send_user_message_to_session,
)

_LIMIT_S = 60.0
_RETRY_AFTER_S = 2
# The mock holds the reply past the limit, so the turn is in flight throughout.
_REPLY_DELAY_S = 75.0
# The longest redial gap a runner mid-turn may leave, well inside the server's 90 s grace.
_MAX_IN_TURN_GAP_S = 15.0


def _runner_log_tail(host_home: Path) -> str:
    logs = sorted((host_home / ".omnigent" / "logs" / "runner").glob("runner-*.log"))
    return "\n".join(f"--- {log.name}\n{log.read_text(errors='replace')[-2500:]}" for log in logs)


@pytest.mark.timeout(480)
@pytest.mark.min_runner_version("0.26.0")
def test_turn_in_flight_survives_a_minute_long_runner_tunnel_limit(
    live_server: str, http_client: httpx.Client, tmp_path: Path, mock_llm_server_url: str
) -> None:
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    limiter = RunnerTunnelLimiter(parsed.hostname, parsed.port)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    trigger = f"HELD_{uuid.uuid4().hex}"
    try:
        with isolated_host(
            tmp_path / "host",
            limiter.url,
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_name = register_inline_agent(
                http_client,
                name=f"tunnel-limit-{uuid.uuid4().hex[:6]}",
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
                    "title": "tunnel-limit-in-turn",
                },
            )
            assert created.is_success, f"create failed: {created.status_code} {created.text}"
            session_id = created.json()["id"]
            configure_mock_llm(
                mock_llm_server_url,
                [{"text": f"DONE_{trigger}", "delay": _REPLY_DELAY_S}],
                match=trigger,
            )
            response_id = send_user_message_to_session(
                http_client, session_id=session_id, content=f"{trigger} take your time."
            )
            time.sleep(5)
            limited_at = time.monotonic()
            limiter.limit_runner_tunnels(_LIMIT_S, retry_after_s=_RETRY_AFTER_S)
            body = poll_session_until_terminal(
                http_client, session_id=session_id, response_id=response_id, timeout=240
            )
            items = http_client.get(
                f"/v1/sessions/{session_id}/items", params={"limit": 200}
            ).json()["data"]
            runner_log = _runner_log_tail(host.home)
    finally:
        limiter.close()

    lifted_at = limited_at + _LIMIT_S
    upgrades = [(at, throttled) for at, throttled in limiter.upgrades if at >= limited_at]
    timeline = "\n".join(
        f"  +{at - limited_at:6.2f}s {'429' if throttled else 'upgrade'}"
        for at, throttled in upgrades
    )
    diagnostics = (
        f"\nturn: {body.get('status')} {json.dumps(body.get('error'))[:300]}"
        f"\nrunner tunnel upgrades after the drop:\n{timeline or '  (none)'}\n{runner_log}"
    )
    # Positive evidence: the runner's redials hit the limit.
    assert limiter.throttled_upgrades > 0, "the runner never redialed into the limit" + diagnostics

    failures = []
    if body.get("status") != "completed" or f"DONE_{trigger}" not in json.dumps(items):
        failures.append(
            "the turn in flight did not complete after the limit lifted "
            f"(status {body.get('status')!r})"
        )
    first_open = next((at for at, throttled in upgrades if not throttled), None)
    if first_open is None:
        failures.append("the runner never reconnected after the limit lifted")
    elif first_open - lifted_at > _MAX_IN_TURN_GAP_S:
        failures.append(
            f"the runner reconnected {first_open - lifted_at:.1f}s after the limit lifted; "
            f"expected within {_MAX_IN_TURN_GAP_S:.0f}s"
        )
    in_limit = [at for at, _ in upgrades if first_open is None or at <= first_open]
    gaps = [later - earlier for earlier, later in itertools.pairwise(in_limit)]
    if gaps and max(gaps) > _MAX_IN_TURN_GAP_S:
        failures.append(
            f"a redial waited {max(gaps):.1f}s during the turn; expected at most "
            f"{_MAX_IN_TURN_GAP_S:.0f}s so the runner is back inside the server's grace"
        )
    if gaps and min(gaps) < 0.9 * _RETRY_AFTER_S:
        failures.append(
            f"a redial came {min(gaps):.2f}s after a 429; expected at least "
            f"{0.9 * _RETRY_AFTER_S:.2f}s (Retry-After: {_RETRY_AFTER_S})"
        )
    assert not failures, "\n".join(failures) + diagnostics
