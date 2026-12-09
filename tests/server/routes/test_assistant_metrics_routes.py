"""Otto's metrics routes and the person's messages they count.

The open beacon and person messages are recorded for the person Otto works for; agents are
refused the beacon and the report, and only an admin reads the report, which names no one.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent.db.utils import generate_task_id
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.server.assistant_mailbox import DOORBELL_TEXT
from omnigent.server.assistant_metrics import MESSAGE_SENT, OPENED, TOLD_UNASKED
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import echo_runner_client, forward_turns_to
from tests.server.routes.test_assistant_workspace_routes import (  # noqa: F401 - pytest fixture
    ALICE,
    BOB,
    Workspace,
    _as,
    workspace,
)

OPENED_PATH = "/v1/assistant/opened"
METRICS_PATH = "/v1/assistant/metrics"
MESSAGE = {
    "type": "message",
    "data": {"role": "user", "content": [{"type": "input_text", "text": "What needs me?"}]},
}


def _otto_events(ws: Workspace, *names: str) -> list[Any]:
    return ws.app.state.usage_events.projectless_events(since_epoch=None, names=names)


async def test_opening_otto_counts_once_a_day_and_agents_are_refused(
    workspace: Workspace,  # noqa: F811 - imported fixture
) -> None:
    client = workspace.client
    web = {**_as(ALICE), "X-Omnigent-Client": "web"}
    first = await client.post(OPENED_PATH, headers=web)
    again = await client.post(OPENED_PATH, headers=web)
    by_agent = await client.post(OPENED_PATH, headers=_as(ALICE, workspace.otto))

    assert (first.status_code, again.status_code) == (204, 204)
    assert by_agent.status_code == 403
    [opened] = _otto_events(workspace, OPENED)
    assert (opened.user_id, opened.surface, opened.project_id) == (ALICE, "web", None)


async def test_a_persons_message_to_otto_is_counted_and_nothing_else_is(
    runtime_init: None,
    workspace: Workspace,  # noqa: F811 - imported fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = workspace.client
    # Otto's runner takes the turn, so the message is queued rather than denied or refused.
    forward_turns_to(monkeypatch, echo_runner_client())
    sent = await client.post(
        f"/v1/sessions/{workspace.otto}/events",
        json=MESSAGE,
        headers={**_as(ALICE), "X-Omnigent-Client": "desktop"},
    )
    assert sent.status_code == 202 and sent.json()["queued"] is True, sent.text
    # Alice's ordinary chat and an agent writing into Otto's session aren't counted.
    await client.post(f"/v1/sessions/{workspace.other}/events", json=MESSAGE, headers=_as(ALICE))
    await client.post(
        f"/v1/sessions/{workspace.otto}/events", json=MESSAGE, headers=_as(ALICE, workspace.other)
    )

    [message] = _otto_events(workspace, MESSAGE_SENT)
    assert (message.user_id, message.session_id, message.surface) == (
        ALICE,
        workspace.otto.replace("-", ""),
        "desktop",
    )


async def test_otto_telling_the_person_counts_as_unasked_only_after_the_doorbell(
    workspace: Workspace,  # noqa: F811 - imported fixture
) -> None:
    client, conversations = workspace.client, workspace.app.state.test_conversations

    async def tell() -> None:
        told = await client.post(
            "/v1/assistant/agent/tell",
            json={"text": "The nightly sync is back."},
            headers=_as(ALICE, workspace.otto),
        )
        assert told.status_code == 200, told.text

    await client.post(f"/v1/sessions/{workspace.otto}/events", json=MESSAGE, headers=_as(ALICE))
    await tell()
    assert _otto_events(workspace, TOLD_UNASKED) == []

    conversations.append(
        workspace.otto,
        [
            NewConversationItem(
                type="message",
                response_id=generate_task_id(),
                data=MessageData(
                    role="user",
                    is_meta=True,
                    content=[{"type": "input_text", "text": DOORBELL_TEXT}],
                ),
            )
        ],
    )
    await tell()
    [unasked] = _otto_events(workspace, TOLD_UNASKED)
    assert (unasked.user_id, unasked.session_id, unasked.surface) == (
        ALICE,
        workspace.otto.replace("-", ""),
        "agent",
    )


async def test_only_an_admin_reads_the_report_and_it_names_no_one(
    workspace: Workspace,  # noqa: F811 - imported fixture
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = workspace.client
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    await client.post(OPENED_PATH, headers=_as(ALICE))
    SqlAlchemyPermissionStore(workspace.db_uri).set_admin(BOB, True)

    by_person = await client.get(METRICS_PATH, headers=_as(ALICE))
    by_agent = await client.get(METRICS_PATH, headers=_as(ALICE, workspace.otto))
    by_admin = await client.get(METRICS_PATH, params={"window": "30d"}, headers=_as(BOB))
    asked = await client.get(METRICS_PATH, params={"show_small_cohort": "true"}, headers=_as(BOB))
    bad_window = await client.get(METRICS_PATH, params={"window": "all"}, headers=_as(BOB))

    assert (by_person.status_code, by_agent.status_code) == (403, 403)
    assert bad_window.status_code == 422
    assert by_admin.status_code == 200, by_admin.text
    report = by_admin.json()
    assert (report["window"], report["measured"], report["people_with_otto"]) == ("30d", True, 1)
    # One person with Otto: the figures would describe them, so they're withheld by default.
    assert report["weekly_active"] == {"people_described": 1, "withheld": True}
    assert asked.json()["weekly_active"]["people"] == 1
    assert ALICE not in json.dumps(report) and ALICE not in asked.text
