"""An over-threshold Lead compacts in place with a checkpoint; rollover is the fallback."""

from __future__ import annotations

import asyncio
import dataclasses
import time
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

from omnigent.entities.conversation import CompactionData, MessageData, NewConversationItem
from omnigent.entities.project_ticket import CreateTicket, TicketActor, UpdateTicket
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import project_orchestrator_rollover as rollover
from omnigent.server.project_orchestrator_rollover import (
    _CHECKPOINT_LIMITS,
    COMPACTION_SEEN_ITEM_LABEL,
    COMPACTION_SEEN_POSITION_LABEL,
    DEFAULT_COMPACT_INSTRUCTIONS,
    checkpoint_new_compaction,
)
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore


def _message(role: str, text: str) -> NewConversationItem:
    kind = "output_text" if role == "assistant" else "input_text"
    return NewConversationItem(
        type="message",
        response_id=uuid4().hex,
        data=MessageData(
            role=role,
            content=[{"type": kind, "text": text}],
            agent="lead" if role == "assistant" else None,
        ),
    )


def _compaction() -> NewConversationItem:
    return NewConversationItem(
        type="compaction",
        response_id=uuid4().hex,
        data=CompactionData(summary="Summary.", last_item_id="msg_x", token_count=10),
    )


class _Inputs:
    """Records the messages the server queues, keeping one per stable id as the store does."""

    def __init__(self, conversations: SqlAlchemyConversationStore) -> None:
        self.conversations = conversations
        self.queued: list[tuple[str, str]] = []
        self.by_stable_id: dict[str, str] = {}

    async def enqueue(self, session_id: str, event: Any, *, user_id: str | None, **_: Any) -> None:
        assert user_id == "alice", "a message queued with no user can't be delivered"
        text = event.data["content"][0]["text"]
        stable_id = event.data.get("stable_id")
        if stable_id is not None and stable_id in self.by_stable_id:
            if self.by_stable_id[stable_id] != text:
                raise OmnigentError(
                    "This input id already belongs to a different message", code=ErrorCode.CONFLICT
                )
            return
        if stable_id is not None:
            self.by_stable_id[stable_id] = text
        self.queued.append((session_id, text))

    async def deliver_pending(self, app: Any, session_id: str) -> None:
        del app, session_id


def _setup(db_uri: str) -> SimpleNamespace:
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    tickets = ProjectTicketStore(db_uri)
    project = projects.create(uuid4().hex, "Board", "alice")
    lead = conversations.create_conversation(title="Lead", project_id=project.id)
    project = projects.set_main_session(project.id, lead.id, user_id="alice")
    inputs = _Inputs(conversations)
    app = SimpleNamespace(
        state=SimpleNamespace(
            project_ticket_notifications=SimpleNamespace(
                inputs=inputs, projects=projects, tickets=tickets
            )
        )
    )
    return SimpleNamespace(
        app=app,
        projects=projects,
        conversations=conversations,
        tickets=tickets,
        project=project,
        lead=lead,
        inputs=inputs,
    )


async def test_each_new_compaction_gets_one_short_checkpoint_of_open_work(db_uri) -> None:
    env = _setup(db_uri)
    owner = TicketActor("alice")
    asking = env.tickets.create(env.project.id, CreateTicket(title="Pick a theme"), owner)
    env.tickets.update(
        env.project.id,
        asking["id"],
        UpdateTicket(
            stage_id="in_progress", labels=[{"key": "needs-human", "value": "Light or dark?"}]
        ),
        owner,
    )
    env.conversations.append(
        env.lead.id,
        [
            _message("user", "Please add a dark mode toggle."),
            _message("user", "[Message from session s1]\nBranch ptb/login is ready."),
            _message("assistant", "Noted: I'll land ptb/login once it's verified."),
            _message("user", "Also, can you track the flaky login test?"),
        ],
    )
    lead = env.conversations.get_conversation(env.lead.id)

    # First look, before any compaction: items count from the session's start.
    lead = await checkpoint_new_compaction(env.app, env.project, lead, user_id="alice")
    assert env.inputs.queued == []
    assert lead.labels[COMPACTION_SEEN_ITEM_LABEL] == "none"
    assert lead.labels[COMPACTION_SEEN_POSITION_LABEL] == "0"

    # The harness compacts: one checkpoint, and the item count restarts there.
    env.conversations.append(env.lead.id, [_compaction()])
    lead = await checkpoint_new_compaction(env.app, env.project, lead, user_id="alice")
    [(session, text)] = env.inputs.queued
    assert session == env.lead.id
    assert len(text) <= _CHECKPOINT_LIMITS.total
    assert "just compacted" in text and "same session" in text
    assert asking["id"] in text and "Light or dark?" in text
    assert "Branch ptb/login is ready." in text
    # Only owner messages still waiting for a reply ride along; replies don't.
    assert "**Not answered yet:** Also, can you track the flaky login test?" in text
    assert "dark mode toggle" not in text and "last replies" not in text
    assert text.rstrip().endswith("before acting.")
    stored = env.conversations.get_conversation(env.lead.id)
    assert stored.labels[COMPACTION_SEEN_POSITION_LABEL] == str(stored.next_position)

    # The same boundary is never checkpointed twice, even by concurrent checks.
    await asyncio.gather(
        *(checkpoint_new_compaction(env.app, env.project, lead, user_id="alice") for _ in range(3))
    )
    assert len(env.inputs.queued) == 1
    env.conversations.append(env.lead.id, [_compaction()])
    await asyncio.gather(
        *(checkpoint_new_compaction(env.app, env.project, lead, user_id="alice") for _ in range(3))
    )
    assert len(env.inputs.queued) == 2


async def test_a_lead_first_seen_after_a_compaction_starts_counting_there(db_uri) -> None:
    env = _setup(db_uri)
    env.conversations.append(env.lead.id, [_message("user", "Hello."), _compaction()])

    lead = await checkpoint_new_compaction(
        env.app, env.project, env.conversations.get_conversation(env.lead.id), user_id="alice"
    )

    assert env.inputs.queued == [], "nothing is known to be missing, so no checkpoint"
    assert lead.labels[COMPACTION_SEEN_POSITION_LABEL] == str(lead.next_position)


async def test_the_item_trigger_counts_from_the_last_compaction(db_uri) -> None:
    env = _setup(db_uri)
    lead = dataclasses.replace(
        env.lead, next_position=2000, labels={COMPACTION_SEEN_POSITION_LABEL: "1000"}
    )
    assert rollover._over_threshold(lead, 1500, 0.5) is None

    lead.labels[COMPACTION_SEEN_POSITION_LABEL] = "400"
    assert rollover._over_threshold(lead, 1500, 0.5) == "automatic: 1600 items ≥ 1500"


@pytest.mark.parametrize(
    ("mode", "minutes_since_compaction", "expected"),
    [
        ("compact", None, "compact"),
        ("compact", 90, "compact"),
        ("compact", 5, None),
        ("compact", 30, "rollover"),
        ("rollover", None, "rollover"),
    ],
    ids=["first", "an-hour-later", "cooling-down", "compaction-did-not-help", "rollover-mode"],
)
async def test_a_lead_past_its_threshold_compacts_and_rolls_over_only_as_a_fallback(
    db_uri,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    minutes_since_compaction: int | None,
    expected: str | None,
) -> None:
    env = _setup(db_uri)
    config = {rollover.ROLLOVER_CONFIG_KEY: {"items": 3, "mode": mode}}
    env.projects.update(env.project.id, user_id="alice", config=config)
    env.conversations.append(env.lead.id, [_message("user", f"Note {n}.") for n in range(4)])
    if minutes_since_compaction is not None:
        stamp = time.monotonic() - minutes_since_compaction * 60
        monkeypatch.setitem(rollover._last_compaction, env.lead.id, stamp)
    actions: list[tuple[str, str, str | None]] = []

    def schedule_compaction(request, project, session_id, *, user_id, reason, instructions):
        actions.append(("compact", session_id, instructions))
        return True

    def schedule_rollover(request, session_id, *, user_id, reason):
        actions.append(("rollover", session_id, None))
        return True

    monkeypatch.setattr(rollover, "schedule_compaction", schedule_compaction)
    monkeypatch.setattr(rollover, "schedule_rollover", schedule_rollover)
    monkeypatch.setattr(rollover, "_owner_request", lambda app, key: SimpleNamespace(app=app))

    scheduled = await rollover.check_auto_rollover(env.app)

    if expected is None:
        assert actions == [] and scheduled == []
    else:
        instructions = DEFAULT_COMPACT_INSTRUCTIONS if expected == "compact" else None
        assert actions == [(expected, env.lead.id, instructions)]
        assert scheduled == [env.lead.id]


@pytest.mark.parametrize(("status", "compacts"), [(200, True), (204, False), (None, False)])
async def test_compacting_sends_the_keep_rule_and_waits_for_the_boundary(
    db_uri, monkeypatch: pytest.MonkeyPatch, status: int | None, compacts: bool
) -> None:
    env = _setup(db_uri)
    lead = await checkpoint_new_compaction(
        env.app, env.project, env.conversations.get_conversation(env.lead.id), user_id="alice"
    )
    forwarded: list[dict[str, Any]] = []

    async def forward(session_id, runner_router, event, timeout_s):
        forwarded.append(event)
        if status is None:
            return None
        if status == 200:
            env.conversations.append(session_id, [_compaction()])
        return SimpleNamespace(status_code=status)

    monkeypatch.setattr(session_helpers, "_forward_session_change_to_runner", forward)
    monkeypatch.setattr(rollover, "_COMPACT_POLL_S", 0)

    compacted = await rollover._compact_now(
        env.app, env.project, lead, "Keep the board.", user_id="alice"
    )
    assert compacted is compacts
    assert forwarded == [{"type": "compact", "instructions": "Keep the board."}]
    assert len(env.inputs.queued) == (1 if compacts else 0)


async def test_a_lead_that_cannot_compact_rolls_over(db_uri, monkeypatch: pytest.MonkeyPatch):
    env = _setup(db_uri)
    rolled: list[str] = []

    waited: list[bool] = []

    async def wait_until_idle(conversations, session_id, action, *, background_ok=False):
        waited.append(background_ok)
        return env.conversations.get_conversation(session_id)

    async def compact_now(app, project, conv, instructions, *, user_id):
        assert user_id == "alice", "the checkpoint is delivered as the project owner"
        return False

    def schedule_rollover(request, session_id, *, user_id, reason):
        rolled.append(reason)
        return True

    monkeypatch.setattr(rollover, "_wait_until_idle", wait_until_idle)
    monkeypatch.setattr(rollover, "_compact_now", compact_now)
    monkeypatch.setattr(rollover, "schedule_rollover", schedule_rollover)
    request = SimpleNamespace(app=env.app)

    assert rollover.schedule_compaction(
        request, env.project, env.lead.id, user_id="alice", reason="full", instructions="x"
    )
    assert not rollover.schedule_compaction(
        request, env.project, env.lead.id, user_id="alice", reason="full", instructions="x"
    ), "one compaction at a time"
    await rollover._pending_compactions[env.lead.id]

    assert waited == [True], "a monitor running in the background doesn't hold off compaction"
    assert rolled == ["full; it couldn't compact"]
    assert not rollover.compaction_pending(env.lead.id)


def test_background_work_holds_off_a_rollover_but_not_a_compaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._sessions import tool_reload

    session_id = uuid4().hex
    monkeypatch.setitem(tool_reload._session_background_task_count_cache, session_id, 1)

    assert not tool_reload._session_settled(session_id, "idle")
    assert tool_reload._session_settled(session_id, "idle", background_ok=True)
    assert not tool_reload._session_settled(session_id, "running", background_ok=True)


async def test_two_servers_noticing_the_same_compaction_post_one_checkpoint(db_uri) -> None:
    env = _setup(db_uri)
    lead = await checkpoint_new_compaction(
        env.app, env.project, env.conversations.get_conversation(env.lead.id), user_id="alice"
    )
    env.conversations.append(env.lead.id, [_compaction()])
    boundary = env.conversations.list_items(env.lead.id, limit=1, order="desc", type="compaction")
    boundary_id = boundary.data[0].id

    await checkpoint_new_compaction(env.app, env.project, lead, user_id="alice")
    # A second server read the labels before the first wrote them, so it posts too.
    env.conversations.set_labels(
        env.lead.id,
        {COMPACTION_SEEN_ITEM_LABEL: "none", COMPACTION_SEEN_POSITION_LABEL: "0"},
    )
    env.tickets.create(
        env.project.id, CreateTicket(title="Filed in between"), TicketActor("alice")
    )
    await checkpoint_new_compaction(env.app, env.project, lead, user_id="alice")

    assert len(env.inputs.queued) == 1, "one checkpoint per boundary, whichever server posts"
    assert list(env.inputs.by_stable_id) == [
        rollover.checkpoint_stable_id(env.lead.id, boundary_id)
    ]


async def test_a_manual_rollover_waits_for_a_pending_compaction(
    db_uri, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _setup(db_uri)
    request = SimpleNamespace(app=env.app)

    async def never_idle(conversations, session_id, action, *, background_ok=False):
        return None

    monkeypatch.setattr(rollover, "_wait_until_idle", never_idle)
    results: list[bool] = []

    async def compacting() -> None:
        await started.wait()
        # The compaction's own fallback still rolls over.
        results.append(rollover.schedule_rollover(request, env.lead.id, user_id="alice"))

    started = asyncio.Event()
    task = asyncio.create_task(compacting())
    monkeypatch.setitem(rollover._pending_compactions, env.lead.id, task)

    assert rollover.compaction_blocks_rollover(env.lead.id)
    assert not rollover.schedule_rollover(request, env.lead.id, user_id="alice")
    assert not rollover.rollover_pending(env.lead.id)
    started.set()
    await task
    assert results == [True]
