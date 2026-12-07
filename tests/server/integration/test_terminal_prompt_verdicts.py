"""A prompt answered in the terminal ignores verdicts, and a sub-agent's reaches its parent."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.runtime import pending_elicitations
from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes._sessions import orchestration
from omnigent.server.terminal_prompts import terminal_prompts
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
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
async def test_a_verdict_for_a_terminal_prompt_is_ignored_and_leaves_it_pending(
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
        ignored = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
    else:
        ignored = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "approval",
                "data": {"elicitation_id": elicitation_id, "action": "decline"},
            },
        )
    # Acknowledged, so an older client that declines every prompt keeps its stream.
    assert ignored.status_code < 300, ignored.text
    assert [item["elicitation_id"] for item in await _pending(client, session_id)] == [
        elicitation_id
    ]
    forward.assert_not_called()


async def test_a_sub_agents_prompt_shows_and_clears_in_its_parent_without_hiding_the_parents(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    monkeypatch.setattr(terminal_prompts, "grace_s", 0.0)
    agent = await create_test_agent(client, "test-terminal-prompt-parent")
    parent_id = await _create_session(client, agent["id"])
    child = SqlAlchemyConversationStore(db_uri).create_conversation(
        kind="sub_agent", title="worker:terminal", parent_conversation_id=parent_id
    )
    try:
        sessions_module._publish_status(child.id, "running", blocked_on=_PROMPT)
        await poll_until_async(lambda: pending_elicitations.count_for(parent_id), timeout_s=5)
        [mirrored] = await _pending(client, parent_id)
        assert mirrored["params"]["terminal_prompt"] is True
        assert mirrored["params"]["target_session_id"] == child.id
        # The parent's own terminal prompt still shows beside its sub-agent's.
        sessions_module._publish_status(parent_id, "running", blocked_on="Allow this edit?")
        await poll_until_async(lambda: pending_elicitations.count_for(parent_id) == 2, timeout_s=5)
        # The sub-agent's terminal answered: its prompt clears from the parent too.
        sessions_module._publish_status(child.id, "running")
        await poll_until_async(lambda: pending_elicitations.count_for(parent_id) == 1, timeout_s=5)
        [own] = await _pending(client, parent_id)
        assert own["params"]["content_preview"] == "Allow this edit?"
        assert own["params"].get("target_session_id") is None
    finally:
        sessions_module._session_status_cache.pop(child.id, None)
        sessions_module._session_status_cache.pop(parent_id, None)
