"""Message delivery of A2UI surface actions and the recovery sweep."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import pytest

from omnigent.entities import FunctionCallOutputData, NewConversationItem
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent_a2ui import service as service_module
from omnigent_a2ui.actions import Submission
from omnigent_a2ui.delivery import (
    A2uiDeliverySweeper,
    DeliveryDeps,
    MessageRefused,
    action_stable_id,
    deliver_action_as_message,
)
from omnigent_a2ui.protocol import CATALOG_ID
from omnigent_a2ui.service import A2uiService, Producer
from omnigent_a2ui.stores.action_store import (
    ACCEPT_CLAIM_TTL_S,
    DELIVERY_RETRY_S,
    MAX_DELIVERY_AGE_S,
    MESSAGE_LEASE_S,
    A2uiActionStore,
)
from omnigent_a2ui.stores.surface_store import A2uiSurfaceStore

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
ACTION_ID = "a" * 32
FORM = [
    {"id": "root", "component": "Column", "children": ["date", "go"]},
    {"id": "date", "component": "DateTimeInput", "label": "Date", "value": {"@path": "/d"}},
    {
        "id": "go",
        "component": "Button",
        "child": "go_label",
        "action": {"event": {"name": "go", "context": {"date": {"@path": "/d"}}}},
    },
    {"id": "go_label", "component": "Text", "text": "Go"},
]


@dataclass
class _Posted:
    session_id: str
    text: str
    created_by: str | None
    stable_id: str


class _Messages:
    """Records synthetic messages; answers each with the next scripted outcome."""

    def __init__(self, outcomes: list[bool] | None = None) -> None:
        self.posted: list[_Posted] = []
        self._outcomes = list(outcomes or [])

    async def __call__(
        self, session_id: str, text: str, *, created_by: str | None, stable_id: str
    ) -> bool:
        self.posted.append(_Posted(session_id, text, created_by, stable_id))
        return self._outcomes.pop(0) if self._outcomes else True


@pytest.fixture()
def clock(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    now = [1_000]
    monkeypatch.setattr("omnigent_a2ui.stores.surface_store.now_epoch", lambda: now[0])
    monkeypatch.setattr("omnigent_a2ui.stores.action_store.now_epoch", lambda: now[0])
    return now


@pytest.fixture()
def conversations(db_uri: str) -> SqlAlchemyConversationStore:
    store = SqlAlchemyConversationStore(db_uri)
    store.create_conversation(conversation_id=SESSION)
    return store


@pytest.fixture()
def surfaces(db_uri: str, clock: list[int]) -> A2uiSurfaceStore:
    del clock
    return A2uiSurfaceStore(db_uri)


@pytest.fixture()
def service(
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> A2uiService:
    monkeypatch.setattr(service_module.session_stream, "publish", lambda *_: None)
    return A2uiService(surface_store=surfaces, conversation_store=conversations)


@pytest.fixture()
def actions(db_uri: str, clock: list[int]) -> A2uiActionStore:
    del clock
    return A2uiActionStore(db_uri)


def _deps(
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
    messages: _Messages,
) -> DeliveryDeps:
    return DeliveryDeps(
        actions=actions,
        surfaces=surfaces,
        conversation_store=conversations,
        deliver_message=messages,
    )


def _render(service: A2uiService, actions: A2uiActionStore, *, wait: bool) -> str:
    hook = actions.waiter_hook(session_id=SESSION, expires_in_s=300) if wait else None
    accepted, _ = asyncio.run(
        service.accept_render(
            session_id=SESSION,
            messages=[
                {
                    "version": "1.0",
                    "createSurface": {
                        "surfaceId": "booking",
                        "catalogId": CATALOG_ID,
                        "metadata": {"extensions": {"omnigent_title": "Booking form"}},
                    },
                },
                {
                    "version": "1.0",
                    "updateComponents": {"surfaceId": "booking", "components": FORM},
                },
            ],
            op_id="call_create",
            producer=Producer(kind="tool", name="travel-agent"),
            owner_invocation_id="inv_1",
            waiter_hook=hook,
        )
    )
    return accepted[0].instance_id


def _accept(actions: A2uiActionStore, instance_id: str) -> None:
    actions.accept(
        SESSION,
        instance_id,
        Submission(
            action_id=ACTION_ID,
            revision=1,
            component_id="go",
            name="go",
            context={"date": "2026-12-04"},
        ),
        "alice@example.com",
        index_revision=1,
        field_labels={"date": "Date"},
    )


def _framed_action(text: str) -> dict[str, Any]:
    block = re.search(r"Submitted values:\n```json\n(.*?)\n```", text, re.DOTALL)
    assert block is not None
    return json.loads(block.group(1))


def test_message_delivery_posts_once_with_the_stable_id_and_submitter(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
) -> None:
    instance_id = _render(service, actions, wait=False)
    _accept(actions, instance_id)
    messages = _Messages()
    deps = _deps(actions, surfaces, conversations, messages)
    action = actions.get_action(SESSION, ACTION_ID)
    surface = surfaces.get(SESSION, instance_id)
    assert action is not None and surface is not None

    assert asyncio.run(deliver_action_as_message(action, surface=surface, deps=deps)) is True

    [posted] = messages.posted
    assert posted.session_id == SESSION
    assert posted.created_by == "alice@example.com"
    assert posted.stable_id == hashlib.sha256(f"a2ui-action:{ACTION_ID}".encode()).hexdigest()[:32]
    assert posted.text.splitlines()[0] == "alice@example.com submitted Booking form"
    assert "produced by travel-agent" in posted.text
    assert '"Date"' in posted.text
    assert _framed_action(posted.text)["context"] == {"date": "2026-12-04"}
    assert "may duplicate" not in posted.text
    delivered = actions.get_action(SESSION, ACTION_ID)
    assert delivered is not None and delivered.status == "delivered"


def test_a_failed_dispatch_stays_undelivered_and_the_sweep_retries_it(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
) -> None:
    instance_id = _render(service, actions, wait=False)
    _accept(actions, instance_id)
    messages = _Messages([False])
    deps = _deps(actions, surfaces, conversations, messages)
    action = actions.get_action(SESSION, ACTION_ID)
    surface = surfaces.get(SESSION, instance_id)
    assert action is not None and surface is not None

    assert asyncio.run(deliver_action_as_message(action, surface=surface, deps=deps)) is False
    undelivered = actions.get_action(SESSION, ACTION_ID)
    assert undelivered is not None and undelivered.status != "delivered"

    sweeper = A2uiDeliverySweeper(deps)
    # A failed post is retried soon, not after the in-flight lease.
    asyncio.run(sweeper.run_once(1_000 + DELIVERY_RETRY_S - 1))
    assert len(messages.posted) == 1
    asyncio.run(sweeper.run_once(1_000 + DELIVERY_RETRY_S))
    first, retry = messages.posted
    # A retry posts identical content under the same stable id; the acceptance test
    # shows the real message path storing it once.
    assert (retry.text, retry.stable_id) == (first.text, first.stable_id)
    delivered = actions.get_action(SESSION, ACTION_ID)
    assert delivered is not None and delivered.status == "delivered"


def _action_result(actions: A2uiActionStore, action_id: str = ACTION_ID) -> dict[str, Any]:
    """The tool result a render returns for its waiter's action."""
    action = actions.get_action(SESSION, action_id)
    assert action is not None and action.waiter_id is not None
    return {"status": "action", "waiter_id": action.waiter_id, "action": {"action_id": action_id}}


def _record_tool_output(
    conversations: SqlAlchemyConversationStore,
    output: str,
    *,
    call_id: str = "toolu_render",
    session_id: str = SESSION,
) -> None:
    conversations.append(
        session_id,
        [
            NewConversationItem(
                type="function_call_output",
                response_id="resp_1",
                data=FunctionCallOutputData(call_id=call_id, output=output),
            )
        ],
    )


@pytest.mark.parametrize("recorded_in", ["session", "subagent"])
def test_an_expired_claim_with_its_tool_output_is_delivered_as_the_tool_result(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
    recorded_in: str,
) -> None:
    instance_id = _render(service, actions, wait=True)
    _accept(actions, instance_id)
    session_id = SESSION
    if recorded_in == "subagent":
        # A Claude Task subagent calls through its parent's relay, so the waiter is
        # the parent's, but Claude records the subagent's output in its own session.
        session_id = conversations.create_conversation(
            kind="sub_agent", title="claude:task", parent_conversation_id=SESSION
        ).id
    _record_tool_output(conversations, json.dumps({"status": "unrelated"}), call_id="call_other")
    # A native harness records the MCP result as its list of text blocks.
    blocks = [{"type": "text", "text": json.dumps(_action_result(actions))}]
    _record_tool_output(conversations, json.dumps(blocks), session_id=session_id)
    messages = _Messages()
    sweeper = A2uiDeliverySweeper(_deps(actions, surfaces, conversations, messages))

    asyncio.run(sweeper.run_once(1_000 + ACCEPT_CLAIM_TTL_S))

    assert messages.posted == []
    delivered = actions.get_action(SESSION, ACTION_ID)
    assert delivered is not None
    assert (delivered.status, delivered.delivery) == ("delivered", "tool_result")


@pytest.mark.parametrize(
    "output",
    [
        {"status": "action", "action": {"action_id": ACTION_ID}},
        {"status": "action", "waiter_id": "e" * 32, "action": {"action_id": ACTION_ID}},
        {"status": "still_open", "detail": f"not {ACTION_ID}"},
    ],
    ids=["no-waiter", "another-waiter", "still-open"],
)
def test_only_the_waiters_own_action_result_acknowledges_the_claim(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
    output: dict[str, Any],
) -> None:
    instance_id = _render(service, actions, wait=True)
    _accept(actions, instance_id)
    _record_tool_output(conversations, json.dumps(output))
    messages = _Messages()
    sweeper = A2uiDeliverySweeper(_deps(actions, surfaces, conversations, messages))

    asyncio.run(sweeper.run_once(1_000 + ACCEPT_CLAIM_TTL_S))

    [posted] = messages.posted
    assert _framed_action(posted.text)["action_id"] == ACTION_ID


def test_an_expired_claim_without_its_tool_output_is_redelivered_with_the_duplicate_note(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
) -> None:
    instance_id = _render(service, actions, wait=True)
    _accept(actions, instance_id)
    _record_tool_output(conversations, json.dumps({"status": "still_open"}))
    messages = _Messages()
    sweeper = A2uiDeliverySweeper(_deps(actions, surfaces, conversations, messages))

    asyncio.run(sweeper.run_once(1_000 + ACCEPT_CLAIM_TTL_S - 1))
    assert messages.posted == []
    asyncio.run(sweeper.run_once(1_000 + ACCEPT_CLAIM_TTL_S))

    [posted] = messages.posted
    assert _framed_action(posted.text)["action_id"] == ACTION_ID
    assert "may duplicate an earlier tool result" in posted.text
    delivered = actions.get_action(SESSION, ACTION_ID)
    assert delivered is not None
    assert (delivered.status, delivered.delivery) == ("delivered", "message")
    asyncio.run(sweeper.run_once(10_000))
    assert len(messages.posted) == 1


def test_open_delivery_needs_the_registry_database() -> None:
    from omnigent_a2ui.delivery import open_delivery

    class _NoStorage:
        storage_location = None

    assert open_delivery(_NoStorage(), runner_router=None, agent_store=None) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("delivered", True),
        ("failed", False),
        ("closed", "the session is closed"),
        ("not-accepted", "without accepting it"),
    ],
)
def test_open_delivery_maps_the_synthetic_message_outcome(
    conversations: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    expected: bool | str,
) -> None:
    from omnigent.server.routes import sessions as sessions_module
    from omnigent_a2ui.delivery import open_delivery

    async def _deliver(session_id: str, text: str, *, refuse_closed: bool, **kwargs: Any) -> bool:
        # The values are the user's input, so delivery asks a closed session to refuse them.
        if outcome == "closed" and refuse_closed:
            raise sessions_module.SyntheticMessageRefused("the session is closed")
        if outcome == "not-accepted":
            raise sessions_module.SyntheticMessageNotAccepted(session_id)
        return outcome == "delivered"

    monkeypatch.setattr(sessions_module, "deliver_synthetic_user_message", _deliver)
    deps = open_delivery(conversations, runner_router=None, agent_store=None)  # type: ignore[arg-type]
    assert deps is not None
    post = deps.deliver_message(SESSION, "hello", created_by=None, stable_id="ab" * 16)

    if isinstance(expected, str):
        # Final either way: a closed session stays closed, and a recorded message
        # would be copied.
        with pytest.raises(MessageRefused, match=expected):
            asyncio.run(post)
    else:
        assert asyncio.run(post) is expected


async def test_start_background_runs_the_sweep_until_stopped(
    conversations: SqlAlchemyConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent_a2ui import delivery

    swept = asyncio.Event()

    async def _run_once(self: A2uiDeliverySweeper, now: int) -> None:
        del self, now
        swept.set()

    monkeypatch.setattr(delivery.A2uiDeliverySweeper, "run_once", _run_once)
    app = SimpleNamespace(state=SimpleNamespace())

    stop = delivery.start_background(
        app, conversation_store=conversations, runner_router=None, agent_store=None
    )

    assert isinstance(app.state.a2ui_delivery, DeliveryDeps)
    await asyncio.wait_for(swept.wait(), timeout=5)
    await stop()


def test_the_sweep_drops_an_action_that_outlived_its_session(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
) -> None:
    from omnigent.db.db_models import SqlA2uiAction

    instance_id = _render(service, actions, wait=False)
    _accept(actions, instance_id)
    with actions._session("test_read") as session:
        row = session.get(SqlA2uiAction, (0, SESSION, ACTION_ID))
        assert row is not None
        values = {column.name: getattr(row, column.name) for column in SqlA2uiAction.__table__.c}
    asyncio.run(conversations.delete_conversation(SESSION))
    # An accept that committed after the session's delete drained its A2UI rows.
    with actions._session_immediate("test_setup") as session:
        session.add(SqlA2uiAction(**values))
    messages = _Messages()
    sweeper = A2uiDeliverySweeper(_deps(actions, surfaces, conversations, messages))

    asyncio.run(sweeper.run_once(1_000 + MESSAGE_LEASE_S))

    assert messages.posted == []
    assert actions.get_action(SESSION, ACTION_ID) is None


def test_the_sweep_leases_each_action_only_when_it_handles_it(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
    clock: list[int],
) -> None:
    first = _render(service, actions, wait=False)
    second = asyncio.run(
        service.accept_render(
            session_id=SESSION,
            messages=[
                {
                    "version": "1.0",
                    "createSurface": {"surfaceId": "other", "catalogId": CATALOG_ID},
                },
                {"version": "1.0", "updateComponents": {"surfaceId": "other", "components": FORM}},
            ],
            op_id="call_other",
            producer=Producer(kind="tool", name="travel-agent"),
            owner_invocation_id=None,
        )
    )[0][0].instance_id
    for instance_id, action_id in ((first, "a" * 32), (second, "b" * 32)):
        actions.accept(
            SESSION,
            instance_id,
            Submission(action_id=action_id, revision=1, component_id="go", name="go", context={}),
            "alice@example.com",
            index_revision=1,
        )
    due_at = 1_000 + MESSAGE_LEASE_S
    # Leases start from the clock, so a lease on the other action would end after due_at.
    clock[0] = due_at
    other_due: list[int | None] = []

    class _Observing(_Messages):
        async def __call__(
            self, session_id: str, text: str, *, created_by: str | None, stable_id: str
        ) -> bool:
            if not self.posted:
                rows = [actions.get_action(SESSION, letter * 32) for letter in "ab"]
                other_due.extend(
                    row.claim_expires_at
                    for row in rows
                    if row is not None and action_stable_id(row.action_id) != stable_id
                )
            return await super().__call__(
                session_id, text, created_by=created_by, stable_id=stable_id
            )

    messages = _Observing()
    sweeper = A2uiDeliverySweeper(_deps(actions, surfaces, conversations, messages))

    asyncio.run(sweeper.run_once(due_at))

    assert len(messages.posted) == 2
    # While one action was being posted, the other kept its due time instead of a lease
    # that could lapse before the sweep reached it.
    assert other_due == [due_at]


def test_the_sweep_closes_waiters_that_expired(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
) -> None:
    instance_id = _render(service, actions, wait=True)
    sweeper = A2uiDeliverySweeper(_deps(actions, surfaces, conversations, _Messages()))

    asyncio.run(sweeper.run_once(1_000 + 299))
    assert actions.open_waiter_instance_ids(SESSION) == {instance_id}
    asyncio.run(sweeper.run_once(1_000 + 300))

    # A dead runner's waiter no longer counts as open anywhere.
    assert actions.open_waiter_instance_ids(SESSION) == set()


def test_an_action_its_session_refuses_is_undeliverable_not_delivered(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
    caplog: pytest.LogCaptureFixture,
) -> None:
    instance_id = _render(service, actions, wait=False)
    _accept(actions, instance_id)

    async def refuse(
        session_id: str, text: str, *, created_by: str | None, stable_id: str
    ) -> bool:
        raise MessageRefused

    deps = _deps(actions, surfaces, conversations, refuse)
    action = actions.get_action(SESSION, ACTION_ID)
    surface = surfaces.get(SESSION, instance_id)
    assert action is not None and surface is not None

    with caplog.at_level(logging.WARNING, logger="omnigent_a2ui.delivery"):
        assert asyncio.run(deliver_action_as_message(action, surface=surface, deps=deps)) is False
    refused = actions.get_action(SESSION, ACTION_ID)
    assert refused is not None
    assert (refused.status, refused.claim_expires_at) == ("undeliverable", None)
    [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert SESSION in warning.getMessage() and ACTION_ID in warning.getMessage()


def test_an_action_still_undelivered_a_day_later_is_dropped(
    service: A2uiService,
    actions: A2uiActionStore,
    surfaces: A2uiSurfaceStore,
    conversations: SqlAlchemyConversationStore,
    clock: list[int],
    caplog: pytest.LogCaptureFixture,
) -> None:
    instance_id = _render(service, actions, wait=False)
    _accept(actions, instance_id)
    # The session has had no runner all day, so every post failed.
    messages = _Messages([False] * 100)
    clock[0] = 1_000 + MAX_DELIVERY_AGE_S

    with caplog.at_level(logging.WARNING, logger="omnigent_a2ui.delivery"):
        asyncio.run(
            A2uiDeliverySweeper(_deps(actions, surfaces, conversations, messages)).run_once(
                clock[0]
            )
        )

    assert messages.posted == []
    dropped = actions.get_action(SESSION, ACTION_ID)
    assert dropped is not None
    assert (dropped.status, dropped.claim_expires_at) == ("undeliverable", None)
    [warning] = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert SESSION in warning.getMessage() and ACTION_ID in warning.getMessage()
