"""
Integration tests for the per-session pending revision and stale verdicts.

A session that asks again soon after an answer keeps its pending count at 1,
so a count-only key cannot tell the re-asked prompt from the answered one. The
revision on each list row changes on every park and resolve, and a verdict for
a prompt already settled is answered with 202 and reports that settlement, so a
stale card can tell that the prompt was answered before its verdict.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from omnigent.runtime import pending_elicitations
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_elicitation_resolve_url import (
    _create_session,
    _park_permission_hook,
)

pytestmark = pytest.mark.asyncio


async def _list_row(client: httpx.AsyncClient, session_id: str) -> dict:
    resp = await client.get("/v1/sessions")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    rows = body if isinstance(body, list) else body["data"]
    return next(row for row in rows if row["id"] == session_id)


async def _release(tasks: list[asyncio.Task]) -> None:
    """Cancel and await hook tasks a failed assertion left parked, then clear the index."""
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    pending_elicitations.reset_for_tests()


async def _snapshot_prompt_ids(client: httpx.AsyncClient, session_id: str) -> list[str]:
    resp = await client.get(f"/v1/sessions/{session_id}")
    assert resp.status_code == 200, resp.text
    return [event["elicitation_id"] for event in resp.json().get("pending_elicitations") or []]


async def test_re_ask_after_answer_changes_the_row_revision_with_the_count_unchanged(
    client: httpx.AsyncClient,
) -> None:
    """
    Answer a prompt and ask again with no read in between: the count reads 1 both
    times, but the revision moves, so a client keyed on it refetches the snapshot.
    """
    agent = await create_test_agent(client, "test-revision-reask")
    session_id = await _create_session(client, agent["id"])
    tasks: list[asyncio.Task] = []
    try:
        first_task, first_id = await _park_permission_hook(client, session_id)
        tasks.append(first_task)
        before = await _list_row(client, session_id)
        assert before["pending_elicitations_count"] == 1

        verdict = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{first_id}/resolve",
            json={"action": "accept"},
        )
        assert verdict.status_code == 202, verdict.text
        async with asyncio.timeout(5):
            await first_task

        second_task, second_id = await _park_permission_hook(client, session_id)
        tasks.append(second_task)
        after = await _list_row(client, session_id)

        assert after["pending_elicitations_count"] == 1
        assert after["pending_elicitations_revision"] != before["pending_elicitations_revision"]
        assert await _snapshot_prompt_ids(client, session_id) == [second_id]

        second_verdict = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{second_id}/resolve",
            json={"action": "decline"},
        )
        assert second_verdict.status_code == 202, second_verdict.text
        async with asyncio.timeout(5):
            await second_task
    finally:
        await _release(tasks)


async def test_stale_verdict_reports_the_settlement_after_a_re_ask(
    client: httpx.AsyncClient,
) -> None:
    """
    A card still showing the answered question is told it was already answered once the
    session asks again, and the question the session is waiting on stays pending.
    """
    agent = await create_test_agent(client, "test-revision-stale-card")
    session_id = await _create_session(client, agent["id"])
    tasks: list[asyncio.Task] = []
    try:
        first_task, first_id = await _park_permission_hook(client, session_id)
        tasks.append(first_task)
        answered = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{first_id}/resolve",
            json={"action": "accept"},
        )
        assert answered.status_code == 202, answered.text
        async with asyncio.timeout(5):
            await first_task

        second_task, second_id = await _park_permission_hook(client, session_id)
        tasks.append(second_task)

        stale = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{first_id}/resolve",
            json={"action": "accept", "content": {"format": "Parquet"}},
        )
        assert stale.status_code == 202, stale.text
        assert stale.json()["pending"] is False
        # The settling answer had no content, so this stale card's answer does not match it.
        assert stale.json()["resolution"]["matches"] is False
        assert await _snapshot_prompt_ids(client, session_id) == [second_id]

        current = await client.post(
            f"/v1/sessions/{session_id}/elicitations/{second_id}/resolve",
            json={"action": "decline"},
        )
        assert current.status_code == 202, current.text
        async with asyncio.timeout(5):
            await second_task
    finally:
        await _release(tasks)
