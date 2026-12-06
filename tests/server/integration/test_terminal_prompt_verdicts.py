"""A prompt answered in the agent's terminal refuses verdicts sent through either approval API."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.runtime import pending_elicitations
from omnigent.server.routes._sessions import orchestration
from omnigent.server.terminal_prompts import terminal_prompts
from tests._helpers.polling import poll_until_async
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_elicitation_resolve_url import _create_session

pytestmark = pytest.mark.asyncio

_PROMPT = "Hook PreToolUse:Bash requires confirmation"


async def _pending(client: httpx.AsyncClient, session_id: str) -> list[dict]:
    resp = await client.get(f"/v1/sessions/{session_id}")
    assert resp.status_code == 200, resp.text
    return resp.json().get("pending_elicitations") or []


@pytest.mark.parametrize("endpoint", ["resolve", "approval_event"])
async def test_a_verdict_for_a_terminal_prompt_is_refused_and_leaves_it_pending(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    monkeypatch.setattr(terminal_prompts, "grace_s", 0.0)
    forward = AsyncMock()
    monkeypatch.setattr(orchestration, "_forward_approval_to_runner", forward)
    agent = await create_test_agent(client, "test-terminal-prompt-verdict")
    session_id = await _create_session(client, agent["id"])
    resp = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_session_status",
            "data": {"status": "running", "blocked_on": _PROMPT},
        },
    )
    assert resp.status_code < 300, resp.text
    await poll_until_async(lambda: pending_elicitations.count_for(session_id), timeout_s=5)
    [prompt] = await _pending(client, session_id)
    assert prompt["params"]["terminal_prompt"] is True
    elicitation_id = prompt["elicitation_id"]

    if endpoint == "resolve":
        refused = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
    else:
        refused = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "approval",
                "data": {"elicitation_id": elicitation_id, "action": "decline"},
            },
        )
    assert refused.status_code == 409, refused.text
    assert "terminal" in refused.text
    assert [item["elicitation_id"] for item in await _pending(client, session_id)] == [
        elicitation_id
    ]
    forward.assert_not_called()
