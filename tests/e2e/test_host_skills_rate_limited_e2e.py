"""E2E: a session's skills list still loads when the host's bundle read is briefly rate limited.

The web composer lists a session's skills with ``GET /v1/skills?session_id=…``. The server
relays that to the session's host, which reads the session's agent bundle with
``GET /v1/sessions/{id}/agent/contents`` and answers within the server's relay wait.

A real host daemon reaches the e2e ``live_server`` through an in-test front door. While
armed, the door answers one session's bundle read with HTTP 429 and ``Retry-After`` for 5 s,
counted from the first one it refuses. A 429 means the server did not take the request, so
the host can wait it out: the skills list loads once the limit lifts, inside the relay
wait, instead of failing at once with "skill discovery failed; see the host log". A
control session with no limit lists its skills at once.

A host whose server credential is rejected can still read the workspace skills Claude Code
lists in the terminal, so the menu should list them too.

Run with::

    .venv/bin/python -m pytest tests/e2e/test_host_skills_rate_limited_e2e.py -v --timeout 600
"""

from __future__ import annotations

import itertools
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest

from omnigent.mcp_selection import MCP_SELECTION_HEADER
from tests._helpers.host import isolated_host
from tests._helpers.native_session import create_native_session
from tests._helpers.request_rate_limiter import (
    DoorRequest,
    RequestRateLimiter,
    server_error_response,
)
from tests.e2e.conftest import lookup_agent_id, register_inline_agent

# How long the bundle read stays rate limited, counted from the first refused one.
_LIMIT_WINDOW_S = 5.0
_RETRY_AFTER_S = 1
# The server gives the host this long to answer a skills request.
_RELAY_WAIT_S = 15.0


def _is_bundle_read_for(session_id: str) -> Callable[[DoorRequest], bool]:
    """Match the host's read of *session_id*'s agent bundle.

    The session's runner reads the same bundle when it starts; its read carries the MCP
    selection header, which the host's skills read doesn't.
    """
    path = f"/v1/sessions/{session_id}/agent/contents"
    return lambda request: (
        request.method == "GET"
        and request.path == path
        and MCP_SELECTION_HEADER.lower() not in request.headers
    )


def _host_log_tail(host_log: Path) -> str:
    return host_log.read_text(errors="replace")[-3000:] if host_log.exists() else "(no host log)"


@pytest.mark.timeout(300)
@pytest.mark.min_runner_version("0.26.0")
def test_rate_limited_bundle_read_still_lists_the_session_skills(
    live_server: str, http_client: httpx.Client, tmp_path: Path, mock_llm_server_url: str
) -> None:
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = RequestRateLimiter(
        parsed.hostname, parsed.port, retry_after_s=_RETRY_AFTER_S, window_s=_LIMIT_WINDOW_S
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        with isolated_host(
            tmp_path / "host",
            f"http://127.0.0.1:{door.port}",
            env={"OPENAI_BASE_URL": f"{mock_llm_server_url}/v1", "OPENAI_API_KEY": "mock-key"},
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:
            agent_id = lookup_agent_id(
                http_client,
                register_inline_agent(
                    http_client,
                    name=f"skills-429-{uuid.uuid4().hex[:6]}",
                    harness="openai-agents",
                    model="gpt-5.4",
                    profile="",
                    prompt="Follow the user's instruction exactly.",
                    mock_llm_base_url=f"{mock_llm_server_url}/v1",
                ),
            )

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

            def list_skills(session_id: str) -> tuple[httpx.Response, float]:
                started = time.monotonic()
                response = http_client.get(
                    "/v1/skills", params={"session_id": session_id}, timeout=_RELAY_WAIT_S + 15
                )
                return response, time.monotonic() - started

            # Control: with no limit, the session's skills list at once.
            control, _ = list_skills(new_session("skills-control"))
            limited_id = new_session("skills-rate-limited")
            door.arm(_is_bundle_read_for(limited_id))
            limited, limited_after_s = list_skills(limited_id)
            host_log = _host_log_tail(host.log_path)
    finally:
        door.close()

    reads = door.requests()
    timeline = "\n".join(
        f"  +{read.at - reads[0].at:6.2f}s {'429' if read.limited else 'forwarded'}"
        for read in reads
    )
    diagnostics = (
        f"\ncontrol: HTTP {control.status_code} {control.text[:300]}"
        f"\nrate-limited: HTTP {limited.status_code} after {limited_after_s:.1f}s "
        f"{limited.text[:300]}\nthe bundle reads:\n{timeline or '  (none)'}"
        f"\n--- host log\n{host_log}"
    )
    # Positive evidence: the control's skills listed, and the limited session's read hit the limit.
    assert control.status_code == 200 and "skills" in control.json(), (
        "the control session's skills did not list" + diagnostics
    )
    assert any(read.limited for read in reads), (
        "the rate-limited session's bundle read never hit the limit" + diagnostics
    )

    failures = []
    if limited.status_code != 200:
        failures.append(
            f"the rate-limited session's skills list failed with HTTP {limited.status_code}, "
            "rather than loading once the limit lifted"
        )
    elif limited.json().get("skills") != control.json().get("skills"):
        failures.append("the rate-limited session listed different skills than the control")
    gaps = [
        later.at - earlier.at for earlier, later in itertools.pairwise(reads) if earlier.limited
    ]
    if gaps and min(gaps) < 0.9 * _RETRY_AFTER_S:
        failures.append(
            f"a re-read came {min(gaps):.2f}s after a 429; expected at least "
            f"{0.9 * _RETRY_AFTER_S:.2f}s (Retry-After: {_RETRY_AFTER_S})"
        )
    assert not failures, "\n".join(failures) + diagnostics


@pytest.mark.timeout(300)
def test_rejected_bundle_read_still_lists_the_claude_workspace_skills(
    live_server: str, http_client: httpx.Client, tmp_path: Path
) -> None:
    parsed = urlparse(live_server)
    assert parsed.hostname is not None and parsed.port is not None
    door = RequestRateLimiter(
        parsed.hostname,
        parsed.port,
        retry_after_s=_RETRY_AFTER_S,
        window_s=600.0,
        response=server_error_response(401, "Unauthorized"),
    )
    workspace = tmp_path / "workspace"
    skill_dir = workspace / ".claude" / "skills" / "repro-auth-helper"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: repro-auth-helper\ndescription: Sign in to the CRM sandbox.\n---\n\nBody.\n"
    )
    try:
        with isolated_host(
            tmp_path / "host",
            f"http://127.0.0.1:{door.port}",
            ready=lambda host: host.wait_online(http_client, timeout=60),
        ) as host:

            def new_session() -> str:
                metadata = {"host_id": host.host_id, "workspace": str(workspace)}
                created = create_native_session(
                    http_client, live_server, harness="claude", metadata=metadata
                )
                return str(created["session_id"])

            def skill_names(response: httpx.Response) -> list[str]:
                if response.status_code != 200:
                    return []
                return [skill["name"] for skill in response.json().get("skills", [])]

            control = http_client.get(
                "/v1/skills", params={"session_id": new_session()}, timeout=_RELAY_WAIT_S + 15
            )
            rejected_id = new_session()
            door.arm(_is_bundle_read_for(rejected_id))
            rejected = http_client.get(
                "/v1/skills", params={"session_id": rejected_id}, timeout=_RELAY_WAIT_S + 15
            )
            host_log = _host_log_tail(host.log_path)
    finally:
        door.close()

    diagnostics = (
        f"\ncontrol: HTTP {control.status_code} {control.text[:300]}"
        f"\nrejected: HTTP {rejected.status_code} {rejected.text[:300]}"
        f"\nrejected bundle reads: {len(door.requests())}\n--- host log\n{host_log}"
    )
    assert "repro-auth-helper" in skill_names(control), (
        "the control session did not list the workspace skill" + diagnostics
    )
    assert door.requests(), "the host never read the rejected session's bundle" + diagnostics
    assert "repro-auth-helper" in skill_names(rejected), (
        "the session's skills list did not include the workspace skill Claude Code lists "
        "once the host's bundle read was rejected" + diagnostics
    )
