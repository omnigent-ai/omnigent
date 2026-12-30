"""Board reminders preserve rotation, durable deduplication and gated database budgets."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import sqlalchemy as sa

from omnigent.db.account_authority import (
    account_authority_scope,
    account_generation,
    current_account_user,
)
from omnigent.db.db_models import SqlProjectTicket, SqlProjectTicketEvent, current_workspace_id
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import background, board_scan, ticket_store, tickets
from omnigent.factory.assignees import Roles
from omnigent.factory.board_scan import (
    MERGE_CHECKS_PER_TICK,
    SYSTEM_ACTOR,
    SYSTEM_MESSAGE_PREFIX,
    UNTIMED_WAIT_NOTE,
    BoardScanDelivery,
    reminder_id,
)
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.notifications import FactoryNotifications
from omnigent.factory.responder import ticket_batch_turn
from omnigent.factory.ticket_store import NOTIFICATION_QUEUED, EventActor
from omnigent.factory.tickets import event_view
from omnigent.factory.work_rules import software_template, work_rules_fingerprint
from omnigent.planes.api import TurnDeliveryRequest
from omnigent.planes.inprocess import InProcessTurnDelivery
from omnigent.server import github_pr_status
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.feature_flags import FEATURES_ENV_VAR, Feature, resolve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.home_space import one_shot_fault
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock
from tests.factory.test_notifications import OWNER, _Board, _Lookup, _UnreadableAnswer


@pytest.fixture
def scan_board(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[_Board, FakeClock]]:
    clock = FakeClock()
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: int(clock()))
    board = _Board(db_uri)
    board.worker = _worker(board, clock)
    try:
        yield board, clock
    finally:
        board.factory.close()


def _worker(
    board: _Board, clock: FakeClock, election: bool = True, deliver=None, **hooks
) -> FactoryNotifications:
    return FactoryNotifications(
        board.factory,
        deliver or board.sent,
        clock=clock,
        monotonic=clock,
        elect_scanner=lambda: election,
        **hooks,
        batch_writes_enabled=lambda: board.flags.enabled(Feature.FACTORY_DIGEST_WRITES),
    )


def _ticket(board: _Board, project, role=None, **kwargs):
    ticket = tickets.create_ticket(
        board.factory,
        board.person(project),
        title="Repair the import",
        labels=[{"key": "assignee", "value": role.name}] if role else [],
        **kwargs,
    )
    for event in board.factory.tickets.list_events(project.id, ticket["id"]).items:
        board.factory.tickets.set_notification_state(event, NOTIFICATION_QUEUED)
    return ticket


def _assign_person_with_agent(board: _Board, project, ticket, record: str | None, session=None):
    """Assign a person, recording their agent by an `agent` label, a linked session or neither."""
    labels = [{"key": "assignee", "value": "someone@example.com"}]
    if record == "label":
        labels.append({"key": "agent", "value": "their-own-agent"})
    tickets.update_ticket(board.factory, board.person(project), ticket["id"], add_labels=labels)
    if record == "link":
        board.factory.tickets.link_session(project.id, ticket["id"], session)
    for event in board.factory.tickets.list_events(project.id, ticket["id"]).items:
        board.factory.tickets.set_notification_state(event, NOTIFICATION_QUEUED)


def _reminders(board: _Board, project, ticket):
    return [
        event
        for event in board.factory.tickets.list_events(project.id, ticket["id"]).items
        if event.actor.agent_id == SYSTEM_ACTOR
    ]


def _turns_to(board: _Board, session_id: str, marker: str) -> list:
    return [
        turn for turn in board.sent.turns if turn.session_id == session_id and marker in turn.text
    ]


async def _flush_usage(board: _Board) -> None:
    delivery = board.factory._stores.get("usage_delivery")
    if delivery is not None:
        assert await asyncio.to_thread(delivery.flush)


def _lead_delivery(board: _Board, project):
    lead = board.conversations.create_conversation(
        project_id=project.id, agent_id=uuid.uuid4().hex, runner_id="board-scan-runner"
    ).id
    board.conversations.set_labels(lead, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    board.factory.identities.set_active_session(project.id, LEAD_IDENTITY_UUID, lead)
    board.conversations.touch_runner_liveness(["board-scan-runner"], int(time.time()))
    inputs = ManagedStartupInputs(board.conversations, HostRegistry())
    delivery = InProcessTurnDelivery(
        SimpleNamespace(
            state=SimpleNamespace(host_sharded=True, feature_flags=board.flags, tunnel_registry={})
        ),
        inputs,
    )

    async def deliver(session, text, *, actor, stable_id, automatic):
        accepted = await delivery.deliver(
            session.id,
            TurnDeliveryRequest(
                workspace_id=current_workspace_id(),
                project_id=session.project_id,
                text=text,
                user_id=actor.user_id,
                stable_id=stable_id,
                automatic=automatic,
            ),
        )
        return True if accepted else accepted

    return lead, inputs, deliver


@pytest.mark.asyncio
@pytest.mark.parametrize("reliability", [False, True])
async def test_prompt_period_notice_uses_durable_input_identity(
    scan_board, monkeypatch, reliability, record_property
):
    """Waiting periods must reach only their router once, including after a scanner restart."""
    from omnigent.stores.conversation_store import sqlalchemy_store

    board, clock = scan_board
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock()))
    project = board.project()
    SqlAlchemyProjectStore(board.db_uri).update(
        project.id, user_id=OWNER, config={"reliability": {"enabled": reliability}}
    )
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver, scan_interval=lambda: 0.5)
    source = board.session(project)
    other = board.project(owner="other@example.test")
    board.flag_off.add(other.user_id)
    foreign = board.session(other)
    board.conversations.set_pending_elicitation_count(source, 1)
    board.conversations.set_pending_elicitation_count(foreign, 1)
    await _flush_usage(board)
    counts = []
    sizes = []
    try:
        clock.now += 1799
        with recorded_statements(board.db_uri, own_work_only=True) as quiet:
            await board.worker._board_scan.maybe_scan(leased=False)
        counts.append(len(inputs.conversations.list_pending_inputs(lead)))
        assert not any(
            "FROM conversations" in sql or "FROM conversation_labels" in sql for sql in quiet
        )
        first = []
        for visit in range(3):
            clock.now += 1
            with recorded_statements(board.db_uri, own_work_only=True) as statements:
                await board.worker._board_scan.maybe_scan(leased=False)
            sizes.append(len(statements))
            if visit == 0:
                first = list(statements)
            else:
                assert not any(
                    "FROM conversations" in sql or "FROM conversation_labels" in sql
                    for sql in statements
                )
            counts.append(len(inputs.conversations.list_pending_inputs(lead)))
        board.worker = _worker(board, clock, deliver=deliver, scan_interval=lambda: 0.5)
        clock.now += 1
        with recorded_statements(board.db_uri, own_work_only=True) as restarted:
            await board.worker._board_scan.maybe_scan(leased=False)
        counts.append(len(inputs.conversations.list_pending_inputs(lead)))
        board.conversations.set_pending_elicitation_count(source, 0)
        clock.now += 1
        board.conversations.set_pending_elicitation_count(source, 1)
        clock.now += 1800
        await board.worker._board_scan.maybe_scan(leased=False)
        counts.append(len(inputs.conversations.list_pending_inputs(lead)))
        record_property("prompt_sql", str((reliability, len(quiet), sizes, len(restarted))))
        record_property("prompt_quiet_statements", "\n".join(quiet))
        record_property("prompt_first_statements", "\n".join(first))
        record_property("prompt_restart_statements", "\n".join(restarted))
        if get_or_create_engine(board.db_uri).dialect.name == "sqlite":
            assert (len(quiet), sizes, len(restarted)) == (
                (33, [79, 33, 33], 64) if reliability else (24, [70, 24, 24], 55)
            )
        assert counts == [0, 1, 1, 1, 1, 2]
        pending = inputs.conversations.list_pending_inputs(lead)
        assert all(source in str(item.data) and foreign not in str(item.data) for item in pending)
        assert pending[0].id != pending[1].id
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
async def test_prompt_period_notice_retries_after_runner_reconnects(scan_board, monkeypatch):
    """An offline router must receive its deferred period once after its runner reconnects."""
    from omnigent.stores.conversation_store import sqlalchemy_store

    board, clock = scan_board
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock()))
    project = board.project()
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver)
    source = board.session(project)
    board.conversations.set_pending_elicitation_count(source, 1)
    stable_id = uuid.uuid5(
        uuid.NAMESPACE_URL,
        f"factory-prompt-wait-v1:{current_workspace_id()}:{project.id}:{source}:{int(clock())}",
    ).hex
    board.conversations.clear_runner_liveness("board-scan-runner")
    clock.now += 1800
    try:
        await board.worker._board_scan.maybe_scan(leased=False)
        assert inputs.conversations.list_pending_inputs(lead) == []
        board.conversations.touch_runner_liveness(["board-scan-runner"], int(time.time()))
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        assert [item.id for item in inputs.conversations.list_pending_inputs(lead)] == [stable_id]
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        assert [item.id for item in inputs.conversations.list_pending_inputs(lead)] == [stable_id]
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
async def test_prompt_period_revalidates_a_reopened_prompt(scan_board, monkeypatch):
    """A prompt answered and reopened during the router read must age again before delivery."""
    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.stores.conversation_store import sqlalchemy_store

    board, clock = scan_board
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock()))
    project = board.project()
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver, scan_interval=lambda: 0.5)
    source = board.session(project)
    board.conversations.set_pending_elicitation_count(source, 1)
    clock.now += 1800
    await _flush_usage(board)
    engine = get_or_create_engine(board.db_uri)
    reopened = False

    def reopen_on_router_read(connection, _cursor, statement, parameters, context, _many):
        nonlocal reopened
        parameter_sets = context.compiled_parameters or [parameters]
        values = (
            value
            for bound in parameter_sets
            for value in (bound.values() if isinstance(bound, Mapping) else bound)
        )
        keys = {
            value.hex() if isinstance(value, (bytes, memoryview)) else str(value).replace("-", "")
            for value in values
        }
        if not reopened and "FROM conversations" in statement and lead in keys:
            reopened = True
            connection.execute(
                sa.update(SqlConversationMetadata)
                .where(SqlConversationMetadata.id == source)
                .values(pending_elicitation_since=int(clock()))
            )

    sa.event.listen(engine, "before_cursor_execute", reopen_on_router_read)
    try:
        await board.worker._board_scan.maybe_scan(leased=False)
        assert reopened
        assert inputs.conversations.list_pending_inputs(lead) == []
        assert board.conversations.get_conversation(
            source, factory_pending_period=True
        ).pending_elicitation_since == int(clock())
        clock.now += 1800
        # The stale candidate advanced the bounded cursor; finish that page before wrapping.
        await board.worker._board_scan.maybe_scan(leased=False)
        clock.now += 1
        await board.worker._board_scan.maybe_scan(leased=False)
        pending = inputs.conversations.list_pending_inputs(lead)
        assert len(pending) == 1
        assert source in str(pending[0].data)
    finally:
        sa.event.remove(engine, "before_cursor_execute", reopen_on_router_read)
        await inputs.shutdown()


@pytest.mark.asyncio
async def test_prompt_period_scan_rotates_past_a_full_session_page(scan_board, monkeypatch):
    """A later aged member must be found without scanning past the per-project page budget."""
    from omnigent.stores.conversation_store import sqlalchemy_store

    board, clock = scan_board
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock()))
    project = board.project()
    SqlAlchemyProjectStore(board.db_uri).update(
        project.id, user_id=OWNER, config={"reliability": {"enabled": False}}
    )
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver)
    for number in range(1, 130):
        board.session(project, session_id=f"{number:032x}")
    source = board.session(project, session_id="f" * 32)
    board.conversations.set_pending_elicitation_count(source, 1)
    clock.now += 1800
    try:
        await board.worker._board_scan.maybe_scan(leased=False)
        assert inputs.conversations.list_pending_inputs(lead) == []
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        pending = inputs.conversations.list_pending_inputs(lead)
        assert len(pending) == 1 and source in str(pending[0].data)
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
async def test_prompt_notice_and_router_stall_share_one_conversation_read(scan_board, monkeypatch):
    """A prompt notice and a stall assigned to the router must share its conversation read."""
    from omnigent.stores.conversation_store import sqlalchemy_store

    board, clock = scan_board
    clock.now = time.time()
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock()))
    project = board.project()
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver)
    role = board.factory.identities.get_identity(project.id, LEAD_IDENTITY_UUID)
    ticket = _ticket(board, project, role, stage_id="in_progress")
    source = board.session(project)
    board.conversations.set_pending_elicitation_count(source, 1)
    clock.now += 1801
    await _flush_usage(board)
    read = board.conversations.get_conversation
    router_reads = []

    def observe_read(session_id, **options):
        # Role-qualified reads exclude admission's independent recipient checks.
        if session_id == lead and PROJECT_IDENTITY_LABEL_KEY in (options.get("label_keys") or ()):
            with recorded_statements(board.db_uri, own_work_only=True) as statements:
                result = read(session_id, **options)
            router_reads.extend(sql for sql in statements if "FROM conversations" in sql)
            return result
        return read(session_id, **options)

    monkeypatch.setattr(board.conversations, "get_conversation", observe_read)
    try:
        await board.worker._board_scan.maybe_scan(leased=False)
        assert len(router_reads) == 1, router_reads
        pending = inputs.conversations.list_pending_inputs(lead)
        assert len(pending) == 1 and source in str(pending[0].data)
        reminders = _reminders(board, project, ticket)
        assert len(reminders) == 1
        assert ticket_store.notification_singleton_recipient(reminders[0]) == lead
        assert "has stalled" in reminders[0].payload["text"]
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
async def test_prompt_router_read_failure_preserves_same_pass_stall_reminder(scan_board):
    """A failed prompt-router read must not suppress an unrelated ticket's stall reminder."""
    board, clock = scan_board
    clock.now = time.time()
    project = board.project()
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver)
    role = board.factory.identities.get_identity(project.id, LEAD_IDENTITY_UUID)
    ticket = _ticket(board, project, role, stage_id="in_progress")
    source = board.session(project)
    board.conversations.set_pending_elicitation_count(source, 1)
    clock.now = time.time() + 1801
    try:
        # The projected prompt page reads metadata; its router lookup first reads conversations.
        with one_shot_fault(board.db_uri, "conversations") as fault:
            fault["armed"] = True
            await board.worker._board_scan.maybe_scan(leased=False)
        assert not fault["armed"]
        reminders = _reminders(board, project, ticket)
        assert len(reminders) == 1
        assert ticket_store.notification_singleton_recipient(reminders[0]) == lead
        assert "has stalled" in reminders[0].payload["text"]
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
async def test_failed_prompt_period_notice_is_not_retried_each_visit(scan_board, monkeypatch):
    """A refused database admission must consume its period attempt until the scanner restarts."""
    from omnigent.stores.conversation_store import sqlalchemy_store

    board, clock = scan_board
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(clock()))
    project = board.project()
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver)
    source = board.session(project)
    board.conversations.set_pending_elicitation_count(source, 1)
    clock.now += 1800
    engine = get_or_create_engine(board.db_uri)

    def refuse_input(_connection, _cursor, statement, parameters, _context, _many):
        if statement.startswith("INSERT INTO conversation_items"):
            raise sa.exc.OperationalError(
                statement, parameters, RuntimeError("storage unavailable")
            )

    try:
        sa.event.listen(engine, "before_cursor_execute", refuse_input)
        try:
            await board.worker._board_scan.maybe_scan(leased=False)
        finally:
            sa.event.remove(engine, "before_cursor_execute", refuse_input)
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        assert inputs.conversations.list_pending_inputs(lead) == []
        board.worker = _worker(board, clock, deliver=deliver)
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        assert len(inputs.conversations.list_pending_inputs(lead)) == 1
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["open", "done"])
async def test_due_wait_reaches_its_setter_once_across_scanner_restarts(scan_board, stage):
    # Finished tickets and a second scanner expose gaps hidden by active-only, local deduplication.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role, stage_id=stage)
    until = datetime.fromtimestamp(clock() + 120, UTC).isoformat() + " Check the import now"
    tickets.update_ticket(
        board.factory,
        board.agent(project, role.active_session_id),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": until}],
    )
    await board.worker._board_scan.maybe_scan(leased=False)
    assert _reminders(board, project, ticket) == []
    clock.now += 121
    await board.worker._board_scan.maybe_scan(leased=False)
    wakes = _reminders(board, project, ticket)
    assert len(wakes) == 1
    stored = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert stored is not None
    assert not any(label["key"] == "waiting" for label in stored.labels)
    await board.worker.run_pass()
    delivered = [turn for turn in board.sent.turns if "Check the import now" in turn.text]
    assert len(delivered) == 1
    assert delivered[0].session_id == role.active_session_id
    assert f"T-{ticket['number']}" in delivered[0].text
    assert ticket["title"] in delivered[0].text
    assert role.active_session_id in delivered[0].text
    wake_text = delivered[0].text
    assert (
        "The project owner did not write this message." in wake_text
        and f'Note from {role.active_session_id}: "Check the import now"' in wake_text
        and wake_text.count("Check the import now") == 1
    )
    board.worker = _worker(board, clock)
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    await board.worker.run_pass()
    assert len(_reminders(board, project, ticket)) == 1
    assert (
        len([turn for turn in board.sent.turns if turn.stable_id == delivered[0].stable_id]) == 1
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "gone",
        "changed",
        "readded",
        "malformed",
        "old-origin",
        "labels",
        "capped",
        "recent-origin-old-baseline",
        "timezone-less",
        "future",
        "empty",
    ],
)
async def test_wait_generations_revalidate_labels_and_choose_one_recipient(
    scan_board, case, caplog
):
    # Label races, reused text and missing provenance otherwise lose wakes
    # or choose the wrong session.
    board, clock = scan_board
    project = board.project()
    lead = board.lead(project)
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    if case == "recent-origin-old-baseline":
        for _ in range(21):
            board.comment(project, ticket["id"], "Still looking", by=role.active_session_id)
    until = datetime.fromtimestamp(clock(), UTC).isoformat() + " Inspect the logs"
    if case == "malformed":
        until = "tomorrow Inspect the logs"
    elif case == "timezone-less":
        until = datetime.fromtimestamp(clock(), UTC).replace(tzinfo=None).isoformat() + " Wait"
    elif case == "future":
        until = datetime.fromtimestamp(clock() + 3600, UTC).isoformat() + " Later"
    elif case == "empty":
        until = ""
    tickets.update_ticket(
        board.factory,
        board.agent(project, role.active_session_id),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": until}],
    )
    snapshot = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert snapshot is not None
    if case == "gone":
        board.conversations.update_conversation(role.active_session_id, archived=True)
    elif case == "old-origin":
        for _ in range(21):
            board.comment(project, ticket["id"], "Still looking", by=role.active_session_id)
    elif case == "labels":
        tickets.update_ticket(
            board.factory,
            board.agent(project, lead),
            ticket["id"],
            add_labels=[{"key": "unrelated", "value": "keep"}],
        )
    elif case == "capped":
        with get_or_create_engine(board.db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.id == ticket["id"],
                    SqlProjectTicket.workspace_id == current_workspace_id(),
                    SqlProjectTicket.project_id == project.id,
                )
                .values(next_event_position=ticket_store.TICKET_EVENT_CAP)
            )
    elif case == "changed":
        replacement = datetime.fromtimestamp(clock() + 3600, UTC).isoformat() + " New wait"
        tickets.update_ticket(
            board.factory,
            board.agent(project, role.active_session_id),
            ticket["id"],
            add_labels=[{"key": "waiting", "value": replacement}],
        )
        assert not board.factory.tickets.append_scan_reminder(
            snapshot,
            event_id=uuid.uuid4().hex,
            actor=EventActor(user_id=OWNER, agent_id=SYSTEM_ACTOR),
            text="Automatic wake",
            waiting=until,
            recipient=lead,
        )
    clock.now += 1801
    await board.worker._board_scan.maybe_scan(leased=False)
    wakes = _reminders(board, project, ticket)
    stored = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert stored is not None
    if case in {"malformed", "timezone-less", "empty"}:
        assert len(wakes) == 1
        assert ticket_store.notification_singleton_recipient(wakes[0]) == role.active_session_id
        assert {"key": "waiting", "value": until} in stored.labels
        assert "invalid waits=1" not in caplog.text
        return
    if case in {"changed", "capped", "future"}:
        assert wakes == []
        assert any(label["key"] == "waiting" for label in stored.labels)
        if case == "changed":
            assert any(label.get("value") == replacement for label in stored.labels)
        if case == "capped":
            assert "unwritten waits=1" in caplog.text
        return
    assert len(wakes) == 1
    assert ticket_store.notification_singleton_recipient(wakes[0]) == (
        lead
        if case in {"gone", "old-origin", "recent-origin-old-baseline"}
        else role.active_session_id
    )
    if case == "labels":
        assert {"key": "unrelated", "value": "keep"} in stored.labels
    if case == "readded":
        tickets.update_ticket(
            board.factory,
            board.agent(project, role.active_session_id),
            ticket["id"],
            add_labels=[{"key": "waiting", "value": until}],
        )
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        assert len({event.id for event in _reminders(board, project, ticket)}) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["stage", "labels", "activity"])
async def test_reminder_rejects_changed_snapshot_before_writing(scan_board, change):
    # A real intervening write must defeat the stale read, even when eligibility remains.
    board, _clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    snapshot = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert snapshot is not None
    if change == "activity":
        board.comment(project, ticket["id"], "Investigating", by=role.active_session_id)
    else:
        tickets.update_ticket(
            board.factory,
            board.person(project),
            ticket["id"],
            **(
                {"stage_id": "in_progress"}
                if change == "stage"
                else {"add_labels": [{"key": "context", "value": "new"}]}
            ),
        )
    event_id = uuid.uuid4().hex
    assert not board.factory.tickets.append_scan_reminder(
        snapshot,
        event_id=event_id,
        actor=EventActor(user_id=OWNER, agent_id=SYSTEM_ACTOR),
        text="Automatic reminder",
    )
    assert _reminders(board, project, ticket) == []
    current = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert current is not None and current.next_event_position > snapshot.next_event_position
    assert board.factory.tickets.append_scan_reminder(
        current,
        event_id=event_id,
        actor=EventActor(user_id=OWNER, agent_id=SYSTEM_ACTOR),
        text="Automatic reminder",
    )
    assert len(_reminders(board, project, ticket)) == 1


@pytest.mark.asyncio
async def test_finished_only_board_scans_waits_without_an_invalid_active_page(scan_board, caplog):
    # A one-column board has no active stage to seek after its finished page.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    board.factory.settings.update_stages(
        project.id,
        actor=EventActor(user_id=OWNER),
        actor_level=None,
        moves={},
        document={
            "stages": [{"id": "done", "name": "Done", "is_complete": True, "outcome": "done"}]
        },
    )
    ticket = _ticket(board, project, role, stage_id="done")
    tickets.update_ticket(
        board.factory,
        board.agent(project, role.active_session_id),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": datetime.fromtimestamp(clock(), UTC).isoformat()}],
    )
    for _ in range(2):
        await board.worker._board_scan.maybe_scan(leased=False)
        clock.now += 61
    assert len(_reminders(board, project, ticket)) == 1
    assert "deferred project" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("project_minutes", "override", "age", "expected"),
    [(2, -1, 121, 1), (60, -1, 1801, 0), (60, 2, 121, 1), (2, 60, 1801, 0)],
)
async def test_stage_threshold_uses_project_fallback_and_valid_overrides(
    scan_board, project_minutes, override, age, expected
):
    # Both sides of thirty minutes expose a fallback that silently ignores project settings.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    SqlAlchemyProjectStore(board.db_uri).update(
        project.id,
        user_id=OWNER,
        config={
            "reliability": {"stall_minutes": project_minutes, "stage_minutes": {"open": override}}
        },
    )
    clock.now += age
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, project, ticket)) == expected


@pytest.mark.asyncio
async def test_damaged_wait_payload_does_not_poison_peers_or_the_next_page(scan_board, caplog):
    # A real corrupt envelope must not pin a project's cursor ahead of healthy due waits.
    board, clock = scan_board
    project = board.project()
    lead = board.lead(project)
    role = board.role(project, "Engineer")
    ordered = sorted(
        [_ticket(board, project, role, stage_id="done") for _ in range(101)],
        key=lambda ticket: ticket["id"],
        reverse=True,
    )
    damaged, peer, oldest = ordered[0], ordered[1], ordered[-1]
    until = datetime.fromtimestamp(clock(), UTC).isoformat() + " Inspect private logs"
    for ticket in (damaged, peer, oldest):
        tickets.update_ticket(
            board.factory,
            board.agent(project, role.active_session_id),
            ticket["id"],
            add_labels=[{"key": "waiting", "value": until}],
        )
    bad = board.comment(project, damaged["id"], "Private details", by=role.active_session_id)
    with get_or_create_engine(board.db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                SqlProjectTicketEvent.project_id == project.id,
                SqlProjectTicketEvent.ticket_id == damaged["id"],
                SqlProjectTicketEvent.id == bad["id"],
            )
            .values(payload=sa.type_coerce(b"broken", sa.LargeBinary))
        )
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, project, peer)) == 1
    metadata = board.factory.tickets.scan_ticket_activity(project.id, [damaged["id"]])
    wake = next(event for event in metadata[damaged["id"]] if event.actor.agent_id == SYSTEM_ACTOR)
    event = board.factory.tickets.notification_event(wake)
    assert event is not None and ticket_store.notification_singleton_recipient(event) == lead
    assert f"unreadable tickets={[damaged['number']]}" in caplog.text
    assert "Private" not in caplog.text and "Inspect private logs" not in caplog.text
    assert _reminders(board, project, oldest) == []
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, project, oldest)) == 1


@pytest.mark.asyncio
async def test_finished_wait_cursor_rotates_without_adding_another_write_budget(scan_board):
    # A due wait beyond the finished page and ten attempts exposes two independent cursor skips.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    finished = [_ticket(board, project, role, stage_id="done") for _ in range(101)]
    ordered = sorted(finished, key=lambda ticket: ticket["id"], reverse=True)
    waiting = [*ordered[:7], ordered[-1], *[_ticket(board, project, role) for _ in range(5)]]
    until = datetime.fromtimestamp(clock(), UTC).isoformat() + " Continue finished work"
    for ticket in waiting:
        tickets.update_ticket(
            board.factory,
            board.agent(project, role.active_session_id),
            ticket["id"],
            add_labels=[{"key": "waiting", "value": until}],
        )
    await _flush_usage(board)
    with recorded_statements(board.db_uri) as finished_reads:
        page = board.factory.tickets.scan_ticket_page(project.id, ["done"])
    assert len(page.items) == 100
    finished_selects = [sql for sql in finished_reads if sql.startswith("SELECT")]
    assert len(finished_selects) == 2
    print(f"FINISHED PAGE BUDGET: {len(finished_selects)} SELECTs for 100 tickets")
    with recorded_statements(board.db_uri) as statements:
        await board.worker._board_scan.maybe_scan(leased=False)
    counts = [len(_reminders(board, project, ticket)) for ticket in waiting]
    assert sum(counts) == 10
    assert sum(counts[:8]) == 7 and sum(counts[8:]) == 3
    queries = [sql for sql in statements if not sql.startswith(("PRAGMA", "BEGIN"))]
    assert len(queries) <= 83
    print(f"FINISHED WAIT BUDGET: {len(queries)} queries, ten atomic wakes")
    for _ in range(2):
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
    assert all(len(_reminders(board, project, ticket)) == 1 for ticket in waiting)


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["label", "link"])
async def test_stall_delivery_survives_repeated_pass_restart_and_new_activity(scan_board, owner):
    # Durable generations prevent duplicate wakes while genuine activity starts a new clock.
    # A person's ticket worked by their own agent: the router gets the digest, no follow-up.
    board, clock = scan_board
    project = board.project()
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver)
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project)
    _assign_person_with_agent(board, project, ticket, owner, role.active_session_id)
    try:
        clock.now += 1801
        await board.worker._run_owned_pass()
        assert len(_reminders(board, project, ticket)) == 1
        assert (
            _reminders(board, project, ticket)[0]
            .payload["text"]
            .startswith("Automatic board check:")
        )
        # A digest window closes within BACKGROUND_DIGEST_SECONDS (600), so wait past it.
        clock.now += 601
        await board.worker.run_pass()
        pending = board.conversations.list_pending_inputs(lead)
        assert len(pending) == 1
        assert "stalled" in str(pending[0].data)
        reason = "agent: their-own-agent" if owner == "label" else "a linked agent session"
        assert f"Assignee: someone@example.com ({reason})" in str(pending[0].data)
        board.worker = _worker(board, clock, deliver=deliver)
        for _ in range(2):
            await board.worker._board_scan.maybe_scan(leased=False)
            clock.now += 61
        assert len(_reminders(board, project, ticket)) == 1
        clock.now += 1801
        await board.worker._board_scan.maybe_scan(leased=False)
        await board.worker.run_pass()
        assert len(_reminders(board, project, ticket)) == 1
        assert len(board.conversations.list_pending_inputs(lead)) == 1
        board.comment(project, ticket["id"], "Investigating the import", by=role.active_session_id)
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        assert len(_reminders(board, project, ticket)) == 1
        clock.now += 1801
        await board.worker._board_scan.maybe_scan(leased=False)
        reminders = _reminders(board, project, ticket)
        assert len(reminders) == 2
        assert all(
            event.actor.session_id is None and event.payload["system_actor"] for event in reminders
        )
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "role_acts", "role_stalls", "router_stalls", "follow_ups"),
    [
        ("live-role", False, 1, 1, 1),
        ("live-role-acts", True, 2, 0, 0),
        ("no-live-role", False, 0, 1, 0),
        ("late-role", False, 1, 0, 0),
        ("router-assignee", False, 1, 1, 0),
        ("late-first-scan", False, 1, 1, 1),
    ],
)
async def test_stall_reminder_reaches_the_live_role_then_one_router_follow_up(
    scan_board, case, role_acts, role_stalls, router_stalls, follow_ups
):
    # Stall messages to the assignee's session and to the router (follow-ups included). A
    # router follow-up needs a live role's reminder; a router that is the assignee hears once.
    board, clock = scan_board
    project = board.project()
    lead = None if case == "late-role" else board.lead(project)
    if case == "router-assignee":
        role = board.factory.identities.get_identity(project.id, LEAD_IDENTITY_UUID)
    else:
        role = board.role(project, "Engineer", running=case not in ("no-live-role", "late-role"))
    assert role is not None
    ticket = _ticket(board, project, role)
    # The late row's first scan is 61 minutes after the ticket went quiet: its reminder must
    # start the clock for the follow-up, so a rescan a minute later sends nothing.
    clock.now += 3660 if case == "late-first-scan" else 1801
    await board.worker._board_scan.maybe_scan(leased=False)
    role_session = role.active_session_id
    if case == "late-role":
        # The assignee gets a session two days later, with the Lead still offline.
        clock.now += 2 * 86400
        await board.worker.run_pass()
        role_session = board.session(project, role)
        await board.worker._board_scan.maybe_scan(leased=False)
    clock.now += 181
    await board.worker.run_pass()
    if role_acts:
        board.comment(project, ticket["id"], "Investigating the import", by=role.active_session_id)
    if case == "late-first-scan":
        clock.now += 60
        await board.worker._board_scan.maybe_scan(leased=False)
        await board.worker.run_pass()
        assert _turns_to(board, lead, "has not acted") == []
    clock.now += 1801
    board.worker = _worker(board, clock)
    await board.worker._board_scan.maybe_scan(leased=False)
    await board.worker.run_pass()
    if not role_acts:
        # One more silent threshold must not add a second follow-up.
        clock.now += 1801
        await board.worker._board_scan.maybe_scan(leased=False)
        await board.worker.run_pass()
    assert len(_turns_to(board, role_session, "stalled")) == role_stalls
    assert len(_turns_to(board, lead, "stalled")) == router_stalls
    assert len(_turns_to(board, lead, "has not acted")) == follow_ups


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hook_failure", "asks_per_failure"),
    [("raised", 1), ("unreadable-answer", 2)],
    ids=["raised", "unreadable-answer"],
)
async def test_a_failing_router_lookup_waits_out_its_backoff_across_board_scans(
    scan_board, caplog, hook_failure, asks_per_failure
):
    # A due timed wait set by a person has no setter, so each scan asks the router. The router's
    # lookup fails, so the scans inside its backoff do not ask the hook again. Without a delivery
    # adapter the scan logs a traceback, which must not carry the hook's error text. An unreadable
    # answer also costs a second ask per scan, for the id the router reads from it.
    board, clock = scan_board
    private_marker = "private-hook-detail-7f3a"
    project = board.project()
    board.lead(project)
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    due = datetime.fromtimestamp(clock() + 60, UTC).isoformat()
    tickets.update_ticket(
        board.factory,
        board.person(project),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": f"{due} Check the schema"}],
    )
    calls: list[tuple[str, ...]] = []

    def lookup(project, session_ids):
        calls.append(tuple(session_ids))
        if hook_failure == "raised":
            raise TimeoutError(f"The session plane timed out: {private_marker}")
        return _UnreadableAnswer(private_marker)

    board.worker = _worker(board, clock, resolve_sessions=lookup, scan_interval=lambda: 5.0)
    clock.now += 120
    for _ in range(6):  # Six scans, 5 s apart, all inside the 30 s backoff of the first failure.
        board.worker._end_pass_sessions()  # Each scan runs in a pass that starts with no answers.
        await board.worker._board_scan.maybe_scan(leased=False)
        clock.now += 5
    assert "deferred project" in caplog.text
    assert private_marker not in caplog.text
    assert len(calls) == asks_per_failure
    clock.now += 1  # Past the backoff, so the next scan asks again.
    board.worker._end_pass_sessions()
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(calls) == 2 * asks_per_failure
    assert private_marker not in caplog.text


@pytest.mark.asyncio
async def test_a_board_scan_after_a_pass_that_spent_its_budget_still_reminds_the_router(
    scan_board, monkeypatch
):
    # A pass that uses the project's lookup budget must not refuse the next board scan's router.
    monkeypatch.setattr(
        "omnigent.factory.notifications.MAX_SESSION_LOOKUPS_PER_PROJECT_PER_PASS", 2
    )
    board, clock = scan_board
    project = board.project()
    board.lead(project)
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    due = datetime.fromtimestamp(clock() + 60, UTC).isoformat()
    tickets.update_ticket(
        board.factory,
        board.person(project),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": f"{due} Check the schema"}],
    )
    board.worker = _worker(board, clock, resolve_sessions=_Lookup(board))
    for _ in range(3):  # Three sessions, each a unit that needs a lookup: the third is held.
        board.comment(project, board.ticket(project, board.session(project)), "Status?")
    await board.worker.run_pass()
    clock.now += 120
    await board.worker._board_scan.maybe_scan(leased=False)
    reminders = _reminders(board, project, ticket)
    assert len(reminders) == 1
    assert "is due" in reminders[0].payload["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wait", "silent_hours", "expected"),
    [
        ("untimed", 25, "stalled"),
        ("untimed", 23, "quiet"),
        ("timed", 25, "due"),
        ("needs-human", 25, "quiet"),
        ("person", 25, "quiet"),
    ],
    ids=["untimed-25h", "untimed-23h", "timed-due", "needs-human-25h", "person-25h"],
)
async def test_untimed_wait_stalls_only_after_a_day_of_silence(
    scan_board, wait, silent_hours, expected
):
    # An untimed wait in a working stage stays quiet for a day, then the stall path reminds the
    # role. A timed wait still reaches its setter when due, and never as a stall. needs-human
    # and a person's ticket never take the untimed path.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    person = wait == "person"
    ticket = _ticket(board, project, None if person else role, stage_id="in_progress")
    value = "tomorrow Check the schema"
    if wait == "timed":
        value = datetime.fromtimestamp(clock() + 3600, UTC).isoformat() + " Check the schema"
    if person:
        tickets.update_ticket(
            board.factory,
            board.person(project),
            ticket["id"],
            add_labels=[{"key": "assignee", "value": "someone@example.com"}],
        )
    if wait == "needs-human":
        tickets.update_ticket(
            board.factory,
            board.person(project),
            ticket["id"],
            add_labels=[{"key": "needs-human", "value": "question"}],
        )
    tickets.update_ticket(
        board.factory,
        board.agent(project, role.active_session_id),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": value}],
    )
    clock.now += silent_hours * 3600
    await board.worker._board_scan.maybe_scan(leased=False)
    reminders = _reminders(board, project, ticket)
    if expected == "quiet":
        assert reminders == []
    elif expected == "due":
        assert len(reminders) == 1
        assert "is due" in reminders[0].payload["text"]
        assert "stalled" not in reminders[0].payload["text"]
    else:
        assert len(reminders) == 1
        assert "has stalled" in reminders[0].payload["text"]
        assert UNTIMED_WAIT_NOTE in reminders[0].payload["text"]
        assert (
            ticket_store.notification_singleton_recipient(reminders[0]) == role.active_session_id
        )


@pytest.mark.asyncio
async def test_prose_wait_relabels_remind_until_the_linked_work_starts(scan_board):
    """Model the Lead's hand-off by relabelling its queue, then moving to Building."""
    board, clock = scan_board
    project = board.project()
    lead, inputs, _ = _lead_delivery(board, project)
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)

    controls = [_ticket(board, project, role) for _ in range(2)]
    for control, label in zip(
        controls,
        [
            {"key": "waiting", "value": datetime.fromtimestamp(clock() + 86_400, UTC).isoformat()},
            {"key": "needs-human", "value": "Which import should we repair?"},
        ],
        strict=True,
    ):
        tickets.update_ticket(
            board.factory, board.agent(project, lead), control["id"], add_labels=[label]
        )
    try:
        for generation, prose in enumerate(
            [
                "queued: Engineer after #123, T-12 and T-34",
                "queued: Engineer after the current repair",
            ],
            start=1,
        ):
            tickets.update_ticket(
                board.factory,
                board.agent(project, lead),
                ticket["id"],
                add_labels=[{"key": "waiting", "value": prose}],
            )
            clock.now += 1799
            await board.worker._run_owned_pass()
            assert len(_reminders(board, project, ticket)) == generation - 1
            assert len(_turns_to(board, role.active_session_id, "stalled")) == generation - 1
            clock.now += 61
            await board.worker._run_owned_pass()
            assert len(_reminders(board, project, ticket)) == generation
            clock.now += 181
            await board.worker.run_pass()
            assert len(_turns_to(board, role.active_session_id, "stalled")) == generation
            stored = board.factory.tickets.get_ticket(project.id, ticket["id"])
            assert stored is not None and {"key": "waiting", "value": prose} in stored.labels
            clock.now += 40
        tickets.link_session(
            board.factory,
            board.agent(project, lead),
            ticket["id"],
            role.active_session_id,
            involvement="Started the import repair",
        )
        tickets.update_ticket(
            board.factory,
            board.agent(project, role.active_session_id),
            ticket["id"],
            stage_id="in_progress",
        )
        board.comment(
            project, ticket["id"], "Running the first import check", by=role.active_session_id
        )
        for _ in range(2):
            clock.now += 1801
            await board.worker._run_owned_pass()
        assert len(_reminders(board, project, ticket)) == 2
        assert len(_turns_to(board, role.active_session_id, "stalled")) == 2
        assert all(_reminders(board, project, control) == [] for control in controls)
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
async def test_prose_wait_generation_dedupes_across_scans_activity_and_restart(scan_board):
    """Unchanged queue labels keep one reminder even when other activity arrives."""
    board, clock = scan_board
    project = board.project()
    lead = board.lead(project)
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    tickets.update_ticket(
        board.factory,
        board.agent(project, lead),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": "queued: Engineer after the current repair"}],
    )
    for scan in range(4):
        if scan == 2:
            board.worker = _worker(board, clock)
            board.comment(project, ticket["id"], "The queue is unchanged", by=lead)
            tickets.update_ticket(
                board.factory,
                board.agent(project, lead),
                ticket["id"],
                add_labels=[{"key": "priority", "value": "high"}],
            )
        clock.now += 1801
        await board.worker._board_scan.maybe_scan(leased=False)
        # One reminder to the role, then one router follow-up; the unchanged queue adds no more.
        assert len(_reminders(board, project, ticket)) == min(scan + 1, 2)


@pytest.mark.asyncio
async def test_prose_wait_without_an_earlier_label_snapshot_reminds_once(scan_board, caplog):
    """Truncated label history keeps a bounded clock and durable dedupe without warnings."""
    board, clock = scan_board
    project = board.project()
    lead = board.lead(project)
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    for _ in range(20):
        board.comment(project, ticket["id"], "Investigating the import", by=lead)
    clock.now += 1801
    tickets.update_ticket(
        board.factory,
        board.agent(project, lead),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": "queued: Engineer after the current repair"}],
    )
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    assert _reminders(board, project, ticket) == []
    clock.now += 1738
    await board.worker._board_scan.maybe_scan(leased=False)
    assert _reminders(board, project, ticket) == []
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, project, ticket)) == 1
    for _ in range(21):
        clock.now += 1
        board.comment(project, ticket["id"], "The queue is unchanged", by=lead)
    board.worker = _worker(board, clock)
    for _ in range(3):
        clock.now += 1801
        await board.worker._board_scan.maybe_scan(leased=False)
        assert len(_reminders(board, project, ticket)) == 1
    assert "Board stall scan" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "excluded",
    [
        "needs-human",
        "person-stage",
        "person",
        "label-needs-human",
        "label-waiting",
        "link-needs-human",
        "link-waiting",
        "legacy-name-link",
        "inactive",
        "completed",
        "disabled",
        "threshold",
    ],
)
async def test_stall_exclusion_grid(scan_board, excluded):
    # Explicit waits and human ownership must never produce automatic stall work.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role, stage_id="done" if excluded == "completed" else "open")
    if excluded == "legacy-name-link":
        # A role stored by name before the identity encoding isn't a person.
        with get_or_create_engine(board.db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicket)
                .where(
                    SqlProjectTicket.workspace_id == current_workspace_id(),
                    SqlProjectTicket.project_id == project.id,
                    SqlProjectTicket.id == ticket["id"],
                )
                .values(labels=[{"key": "assignee", "value": "Engineer"}])
            )
        board.factory.tickets.link_session(project.id, ticket["id"], role.active_session_id)
    if excluded.startswith(("label-", "link-")):
        record = excluded.split("-")[0]
        _assign_person_with_agent(board, project, ticket, record, role.active_session_id)
        later = datetime.fromtimestamp(clock() + 86_400, UTC).isoformat()
        label = ("needs-human", "question") if excluded.endswith("human") else ("waiting", later)
        tickets.update_ticket(
            board.factory,
            board.person(project),
            ticket["id"],
            add_labels=[{"key": label[0], "value": label[1]}],
        )
    if excluded in ("needs-human", "person"):
        label = {
            "needs-human": ("needs-human", "question"),
            "person": ("assignee", "someone@example.com"),
        }[excluded]
        tickets.update_ticket(
            board.factory,
            board.person(project),
            ticket["id"],
            add_labels=[{"key": label[0], "value": label[1]}],
        )
    if excluded == "person-stage":
        SqlAlchemyProjectStore(board.db_uri).update(
            project.id, user_id=OWNER, config={"reliability": {"stage_minutes": {"open": 0}}}
        )
    if excluded == "inactive":
        board.factory.settings.update(project.id, actor_user_id=OWNER, changes={"enabled": False})
    if excluded in {"disabled", "threshold"}:
        SqlAlchemyProjectStore(board.db_uri).update(
            project.id,
            user_id=OWNER,
            config={"reliability": {"enabled": excluded != "disabled", "stall_minutes": 60}},
        )
    cipher = None
    if excluded == "disabled":
        from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, set_envelope_cipher
        from omnigent.stores.project_store.factory_seal import clear_opened_settings_cache
        from tests.factory.test_project_settings import _CountingCipher

        # Sealed settings, cold: opening them is a key-service call, which reminders that are off
        # must not make.
        cipher = _CountingCipher()
        set_envelope_cipher(cipher, domain=FACTORY_ENVELOPE_DOMAIN)
        board.factory.settings.update(
            project.id, actor_user_id=OWNER, changes={"mandate": "Sealed while reminders are off."}
        )
        clear_opened_settings_cache()
    try:
        clock.now += 1801
        await board.worker._board_scan.maybe_scan(leased=False)
        assert _reminders(board, project, ticket) == []
        assert cipher is None or cipher.decrypts == 0
    finally:
        if cipher is not None:
            set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
            clear_opened_settings_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize(("people", "link_reads"), [(None, 0), ("label", 0), ("unlabelled", 1)])
async def test_person_tickets_add_at_most_one_batched_link_read_per_page(
    scan_board, people, link_reads
):
    # A per-ticket link read would grow with the board; labels cost nothing to check.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    _ticket(board, project, role)
    for index in range(3 if people else 0):
        record = "label" if people == "label" else ("link" if index % 2 else None)
        _assign_person_with_agent(
            board, project, _ticket(board, project), record, role.active_session_id
        )
    clock.now += 1801
    await _flush_usage(board)
    with recorded_statements(board.db_uri) as statements:
        await _worker(board, clock)._board_scan.maybe_scan(leased=False)
    assert sum("project_ticket_sessions" in sql for sql in statements) == link_reads


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["empty", "stalled", "finished-wait", "merged-link"])
@pytest.mark.parametrize("gate", ["background", "deployment", "digests"])
async def test_disabled_scan_has_main_zero_statement_shape(scan_board, github, state, gate):
    # A populated off-path grid catches label, lease and continuation reads hidden by empty tests.
    board, clock = scan_board
    fake = _GitHub({7: "merged"}, clock)
    if state == "merged-link":
        project = board.project()
        _in_review(board, project, board.role(project, "Engineer"), [7])
        board.worker = _scanner(board, clock, fake)
    elif state != "empty":
        project = board.project()
        role = board.role(project, "Engineer")
        ticket = _ticket(
            board, project, role, stage_id="done" if state == "finished-wait" else "open"
        )
        if state == "finished-wait":
            tickets.update_ticket(
                board.factory,
                board.person(project),
                ticket["id"],
                add_labels=[
                    {
                        "key": "waiting",
                        "value": datetime.fromtimestamp(clock(), UTC).isoformat(),
                    }
                ],
            )
    await _flush_usage(board)
    if gate == "background":
        board.factory._background_enabled = lambda: False
    elif gate == "deployment":
        board.worker._enabled = lambda: False
    else:
        board.flags = resolve_feature_flags({FEATURES_ENV_VAR: "factory,-factory_digest_writes"})
    clock.now += 1801
    with recorded_statements(board.db_uri) as statements:
        await board.worker._board_scan.maybe_scan(leased=True)
        await board.worker._board_scan.maybe_scan(leased=False)
    assert statements == []  # Every closed gate stops the scan before any statement.
    assert not fake.pull_reads


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "closed",
        "unavailable",
        "timeout",
        "foreign",
        "local",
        "retry",
        "exception",
        "refused",
        "offline",
        "triage",
        "wait",
        "mixed",
        "ten_retries",
        "eleven_retries",
        "merge",
    ],
)
async def test_board_ownership_and_delivery(scan_board, github, monkeypatch, case):
    board, clock = scan_board
    foreign, project = (board.project(digit * 32) for digit in "12")
    lead = board.lead(project)
    role = board.role(project, "Engineer")
    retry_count = {"ten_retries": 10, "eleven_retries": 11}.get(case, 0)
    if retry_count:
        # The outbox orders a project's reservations by ticket ID. Only the last is ready.
        created = [_ticket(board, project, role) for _ in range(retry_count + 1)]
        ticket = max(created, key=lambda item: item["id"])
    elif case == "merge":
        ticket = _in_review(board, project, role, [7])
    else:
        ticket = _ticket(board, project, None if case == "triage" else role)
    if case in ("wait", "mixed"):
        tickets.update_ticket(
            board.factory,
            board.agent(project, role.active_session_id),
            ticket["id"],
            add_labels=[
                {"key": "waiting", "value": datetime.fromtimestamp(clock(), UTC).isoformat()}
            ],
        )
        for event in board.factory.tickets.list_events(project.id, ticket["id"]).items:
            board.factory.tickets.set_notification_state(event, NOTIFICATION_QUEUED)
    ownership = AsyncMock(return_value=set() if case == "foreign" else {project.id})
    if case == "unavailable":
        ownership.side_effect = RuntimeError()
    delivery = Mock(spec=BoardScanDelivery)
    live = {lead: LEAD_IDENTITY_UUID}
    if case != "offline":
        live[role.active_session_id] = role.id
    delivery.resolve_sessions.return_value = live
    delivery.deliver.side_effect = [
        {"exception": RuntimeError(), "retry": "retry", "refused": "refused"}.get(
            case, "delivered"
        ),
        "delivered",
    ]
    worker = _worker(
        board,
        clock,
        owned_projects=None if case == "local" else ownership,
        board_scan_delivery=None if case == "local" else delivery,
    )
    if case != "local":
        monkeypatch.setattr(board.factory, "project_session", Mock(side_effect=AssertionError()))
    if case == "merge":
        worker._board_scan._github_transport = httpx.MockTransport(_GitHub({7: "merged"}, clock))
        worker._board_scan._github_credential = _owner_account
    worker._enabled = lambda: case != "closed"
    clock.now += 61 if case == "merge" else 1801
    with recorded_statements(board.db_uri, own_work_only=True) as statements:
        await worker._board_scan.maybe_scan(leased=False)
    if case == "closed":
        assert statements == []
        ownership.assert_not_called()
    elif case != "local":
        ownership.assert_awaited_once_with((foreign.id, project.id))
        if case in ("unavailable", "foreign"):
            assert sum(not sql.startswith("PRAGMA") for sql in statements) == 1
        else:
            assert sum("projects.config" in sql for sql in statements) == 1
    if case in ("closed", "unavailable", "foreign"):
        assert not delivery.mock_calls
        return
    if retry_count:
        clock.now += 61
        await worker._board_scan.maybe_scan(leased=False)
        [ready] = _reminders(board, project, ticket)
        ready_id = worker._singleton_input_id(ready)

        async def deliver(_project, _targets, reminder):
            return "delivered" if reminder.stable_id == ready_id else "retry"

        delivery.deliver.side_effect = deliver
        await worker.run_pass()
        assert delivery.deliver.await_count == 10
        [pending] = _reminders(board, project, ticket)
        assert pending.notification_state == ticket_store.NOTIFICATION_SINGLETON_PENDING
        clock.now += 60
        await worker.run_pass()
        [settled] = _reminders(board, project, ticket)
        assert settled.notification_state == NOTIFICATION_QUEUED
        assert delivery.deliver.await_count == retry_count + 1
        return
    if case == "mixed":
        with monkeypatch.context() as patch:
            patch.setattr(board.factory, "project_session", Mock(return_value=None))
            await board.worker.run_pass()
        [pending] = _reminders(board, project, ticket)
        assert pending.notification_state == ticket_store.NOTIFICATION_SINGLETON_PENDING
        assert pending.payload[ticket_store.BATCH_PAYLOAD_KEY]["version"] == 2
        assert not board.sent.turns
    if case == "timeout":
        release = asyncio.Event()

        async def delayed_lookup(_ids):
            await release.wait()
            return {project.id}

        ownership.side_effect = delayed_lookup
        clock.now += 61
        resolve = board.factory.project_ownership.for_tick(ownership)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(background, "OWNED_PROJECTS_TIMEOUT_SECONDS", 0.01)
                with recorded_statements(board.db_uri, own_work_only=True) as statements:
                    await worker.run_pass(resolve=resolve)
                    await worker._board_scan.maybe_scan(leased=False, resolve=resolve)
            pending = board.factory.project_ownership._pending
            assert pending is not None
        finally:
            release.set()
        await pending
        assert ownership.await_count == 2
        assert not any("projects.config" in sql for sql in statements)
        delivery.deliver.assert_not_called()
        [reserved] = _reminders(board, project, ticket)
        assert reserved.notification_state == ticket_store.NOTIFICATION_SINGLETON_PENDING
        clock.now += 61
    await worker.run_pass()
    [event] = _reminders(board, project, ticket)
    terminal = ticket_store.NOTIFICATION_SKIPPED if case == "refused" else NOTIFICATION_QUEUED
    retrying = case in ("retry", "exception")
    assert event.notification_state == (
        ticket_store.NOTIFICATION_SINGLETON_PENDING if retrying else terminal
    )
    if case == "local":
        assert board.sent.to() == [role.active_session_id]
        return
    delivery.resolve_sessions.assert_awaited_once()
    assert set(delivery.resolve_sessions.await_args.args[1]) == {lead, role.active_session_id}
    delivery.deliver.assert_awaited_once()
    destination, targets, reminder = delivery.deliver.await_args.args
    assert destination.id == project.id
    expected = lead if case in ("triage", "offline") else role.active_session_id
    assert targets == (expected,)
    assert reminder.stable_id == worker._singleton_input_id(event)
    assert reminder.text == ticket_batch_turn([event])
    clock.now += 120
    await worker.run_pass()
    [settled] = _reminders(board, project, ticket)
    assert settled.notification_state == terminal
    assert delivery.deliver.await_count == (2 if retrying else 1)
    assert delivery.deliver.await_args.args[2] == reminder
    assert not board.sent.turns
    board.factory.project_session.assert_not_called()


@pytest.mark.asyncio
async def test_write_budget_resumes_before_repeatedly_active_tickets(scan_board):
    # Busy tickets must not starve later tickets or the next project.
    board, clock = scan_board
    project, following = (board.project(digit * 32) for digit in "12")
    following_ticket = _ticket(board, following, board.role(following, "Engineer"))
    clock.now += 1801
    role = board.role(project, "Engineer")
    SqlAlchemyProjectStore(board.db_uri).update(
        project.id, user_id=OWNER, config={"reliability": {"stage_minutes": {"open": 0.5}}}
    )
    created = [_ticket(board, project, role) for _ in range(11)]
    ordered = sorted(
        created, key=lambda ticket: (ticket["created_at"], ticket["id"]), reverse=True
    )
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    assert all(len(_reminders(board, project, ticket)) == 1 for ticket in ordered[:10])
    assert _reminders(board, project, ordered[10]) == []
    assert not _reminders(board, following, following_ticket)
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, following, following_ticket)) == 1
    for _ in range(3):
        for ticket in ordered[:10]:
            board.comment(
                project, ticket["id"], "Investigating the import", by=role.active_session_id
            )
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        if _reminders(board, project, ordered[10]):
            break
    assert len(_reminders(board, project, ordered[10])) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("assigned", [True, False], ids=["stalls", "untriaged"])
async def test_rotation_over_500_tied_tickets_and_activity_query_plan(
    scan_board, caplog, assigned
):
    # A stale ticket beyond the first budget catches prefix starvation and timestamp-only cursors.
    board, clock = scan_board
    project = board.project()
    board.lead(project)
    role = board.role(project, "Engineer", running=False)
    board.factory._background_enabled = lambda: False
    created = [
        tickets.create_ticket(
            board.factory,
            board.person(project),
            title="Import repair",
            labels=[{"key": "assignee", "value": role.name}] if assigned else [],
        )
        for _ in range(501)
    ]
    oldest = min(created, key=lambda ticket: ticket["id"])
    same_page = sorted(created, key=lambda ticket: ticket["id"], reverse=True)[10]
    await _flush_usage(board)
    board.factory._background_enabled = lambda: True
    assert len({ticket["created_at"] for ticket in created}) == 1
    if not assigned:
        # Triage reads at most one activity window for each of the five active pages.
        clock.now += 239
        counts = []
        for minutes, stage_minutes in (
            (0, {}),
            (5, {}),
            (0, {"open": 0, "in_progress": 0, "review": 0}),
            (5, {"open": 0, "in_progress": 0, "review": 0}),
        ):
            SqlAlchemyProjectStore(board.db_uri).update(
                project.id,
                user_id=OWNER,
                config={
                    "reliability": {"triage_minutes": minutes, "stage_minutes": stage_minutes}
                },
            )
            with recorded_statements(board.db_uri) as measured:
                await _worker(board, clock)._board_scan.maybe_scan(leased=False)
            counts.append(len([sql for sql in measured if sql.startswith("SELECT")]))
        assert counts[1] - counts[0] == 5
        assert counts[3] <= counts[1]
        print(f"TRIAGE READ BUDGET: normal off/on={counts[:2]}, stall stages off={counts[2:]}")
        SqlAlchemyProjectStore(board.db_uri).update(
            project.id, user_id=OWNER, config={"reliability": {"triage_minutes": 5}}
        )
    clock.now += 1801
    engine = get_or_create_engine(board.db_uri)
    plans = {"activity": [], "tickets": []}
    query_names = Counter()

    def plan_query(connection, _cursor, statement, parameters, _context, _many):
        if not statement.startswith("EXPLAIN"):
            query_names[current_query_name()] += 1
        activity_query = "UNION ALL" in statement and "project_ticket_events" in statement
        ticket_query = (
            current_query_name() == "omnigent.factory.ticket_store.scan_ticket_page"
            and "LIMIT" in statement
        )
        if statement.startswith("SELECT") and (activity_query or ticket_query):
            plans["activity" if activity_query else "tickets"].extend(
                connection.exec_driver_sql(
                    ("EXPLAIN QUERY PLAN " if engine.dialect.name == "sqlite" else "EXPLAIN ")
                    + statement,
                    parameters,
                ).all()
            )

    sa.event.listen(engine, "before_cursor_execute", plan_query)
    try:
        with recorded_statements(board.db_uri) as statements:
            await board.worker._board_scan.maybe_scan(leased=False)
        plans["tickets"].clear()
        ordered = sorted(created, key=lambda ticket: ticket["id"], reverse=True)
        with recorded_statements(board.db_uri) as page_statements:
            page = board.factory.tickets.scan_ticket_page(
                project.id,
                ["open", "in_progress", "review"],
                after=f"{ordered[9]['created_at']}:{ordered[9]['id']}",
            )
        assert [ticket.id for ticket in page.items] == [ticket["id"] for ticket in ordered[10:110]]
    finally:
        sa.event.remove(engine, "before_cursor_execute", plan_query)
    activity = [
        sql
        for sql in statements
        if sql.startswith("SELECT") and "UNION ALL" in sql and "project_ticket_events" in sql
    ]
    queries = [sql for sql in statements if not sql.startswith(("PRAGMA", "BEGIN", "EXPLAIN"))]
    print(f"BOARD SCAN: {len(queries)} queries; names={dict(query_names)}")
    assert len(activity) == 1
    assert activity[0].count("LIMIT") == 100
    assert activity[0].count("UNION ALL") == 99
    seeks = next(sql for sql in page_statements if "LIMIT" in sql and sql.startswith("SELECT"))
    assert seeks.count("project_tickets.stage_id =") == 3 and seeks.count("LIMIT") == 4
    assert len(queries) <= 101
    assert all(plans.values())
    if engine.dialect.name == "sqlite":
        assert (
            sum(
                "SEARCH" in str(row) and "ix_project_ticket_events_position" in str(row)
                for row in plans["activity"]
            )
            == 100
        )
        assert (
            sum(
                "SEARCH" in str(row)
                and "ix_project_tickets_stage" in str(row)
                and "created_at" in str(row)
                for row in plans["tickets"]
            )
            == 3
        )
    print(
        f"BOARD SCAN PLANS ({engine.dialect.name}): "
        f"activity={plans['activity'][:3]}, ticket seek={plans['tickets'][:5]}"
    )
    assert _reminders(board, project, oldest) == []
    assert _reminders(board, project, same_page) == []
    for visit in range(51):
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        if visit == 0:
            # Either reminder type must leave the rest of its first page reachable.
            assert len(_reminders(board, project, same_page)) == 1
        if _reminders(board, project, oldest):
            break
    assert len(_reminders(board, project, oldest)) == 1
    assert "more tickets=True" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("election", [False, True])
async def test_frequent_wakes_do_not_starve_timed_board_scan(scan_board, election):
    # Frequent wakes must not postpone the worker loop's timed board pass indefinitely.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    SqlAlchemyProjectStore(board.db_uri).update(
        project.id, user_id=OWNER, config={"reliability": {"stage_minutes": {"open": 0.5}}}
    )
    board.worker = _worker(board, clock, election=election)
    board.worker.start(turn_end_enabled=lambda: True)
    try:
        await poll_until_async(lambda: bool(board.worker._wake._waiters), interval_s=0)
        for _ in range(2):
            for _ in range(36):
                waiting = tuple(board.worker._wake._waiters)
                clock.now += 2
                board.worker.wake()
                await poll_until_async(
                    lambda waiting=waiting: (
                        bool(board.worker._wake._waiters)
                        and all(waiter not in waiting for waiter in board.worker._wake._waiters)
                    ),
                    interval_s=0,
                )
            assert len(_reminders(board, project, ticket)) == 1
    finally:
        await board.worker.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("election", [False, True])
async def test_two_replicas_have_one_scanner_and_sixty_second_pacing(scan_board, election):
    # Real shared leases catch redundant replica scans that event deduplication alone hides.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    first = board.worker
    second = _worker(board, clock, election=election)
    await _flush_usage(board)
    clock.now += 1801
    if election:
        await first._run_owned_pass()
        with recorded_statements(board.db_uri) as loser:
            await second._run_owned_pass()
    else:
        await first._board_scan.maybe_scan(leased=True)
        with recorded_statements(board.db_uri) as loser:
            await second._board_scan.maybe_scan(leased=True)
    assert not any("FROM projects" in sql or "FROM project_tickets" in sql for sql in loser)
    assert sum("beta_factory_queue" in sql for sql in loser) == 1
    with recorded_statements(board.db_uri) as repeated:
        await first._board_scan.maybe_scan(leased=not election)
        if election:
            await second._run_owned_pass()
        else:
            await second._board_scan.maybe_scan(leased=True)
    assert repeated == []
    assert len(_reminders(board, project, ticket)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("system_count", [1, 21])
async def test_other_system_writers_do_not_reset_activity_or_truncate_into_a_stall(
    scan_board, system_count, caplog
):
    # Another system actor must neither reset the clock nor make an exhausted window look idle.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    clock.now += 1801
    for _ in range(system_count):
        board.factory.tickets.append_event(
            project.id,
            ticket["id"],
            kind="execution",
            payload={"text": "System maintenance"},
            actor=EventActor(user_id=OWNER, agent_id=uuid.uuid4().hex),
        )
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, project, ticket)) == (1 if system_count == 1 else 0)
    if system_count == 21:
        assert "system windows=1" in caplog.text
        assert "Repair the import" not in caplog.text


def test_reminder_identity_is_workspace_scoped():
    # Equal project and generation ids in different tenants must not share reminder identities.
    project, ticket, generation = (uuid.uuid4().hex for _ in range(3))
    assert reminder_id(1, project, ticket, generation) != reminder_id(
        2, project, ticket, generation
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("supplied_scope", [False, True], ids=["no-owner-hook", "owner-hook"])
async def test_scan_binds_the_project_owner_as_the_outbox_does(
    scan_board, monkeypatch, supplied_scope
):
    # The default scope stands in for a deployment that reads users only inside a request.
    # Without an owner hook the scan never calls it: it binds the owner's tickets-store
    # generation, as the outbox's passes do. A supplied hook still binds the owner.
    board, clock = scan_board
    owner = SqlAlchemyAccountStore(board.db_uri).create_user_with_password(OWNER, "initial")
    project = board.project()
    board.lead(project)
    ticket = _ticket(board, project, board.role(project, "Engineer"))
    hook_owners: list[str | None] = []

    def request_only_scope(_owner_id: str | None):
        raise RuntimeError("no request is bound")

    @contextmanager
    def owner_scope(owner_id: str | None) -> Iterator[None]:
        hook_owners.append(owner_id)
        with account_authority_scope(owner_id, owner.account_generation):
            yield

    bound: list[tuple[str | None, str | None]] = []
    append = board.factory.tickets.append_scan_reminder

    def recorded_append(*args, **kwargs):
        bound.append((current_account_user(), account_generation(OWNER)))
        return append(*args, **kwargs)

    monkeypatch.setattr(board.factory.tickets, "append_scan_reminder", recorded_append)
    board.worker = _worker(
        board,
        clock,
        default_owner_scope=request_only_scope,
        owner_scope=owner_scope if supplied_scope else None,
    )
    clock.now += 1801
    await board.worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, project, ticket)) == 1
    assert bound == [(OWNER, owner.account_generation)]
    assert hook_owners == ([OWNER] if supplied_scope else [])


def test_scan_owner_scope_is_revoked_when_the_owner_generation_rotates(scan_board):
    # The scope the scan binds without a hook is the outbox's: a generation rotated after it
    # was bound fails the authority check, as test_poll_binds_owner_generation's revoke row does.
    board, _ = scan_board
    accounts = SqlAlchemyAccountStore(board.db_uri)
    permissions = SqlAlchemyPermissionStore(board.db_uri)
    accounts.create_user_with_password(OWNER, "initial")
    project = board.project()
    with asyncio.run(background.project_owner_scope(board.factory, project)):
        permissions.validate_account_authority(OWNER)
        accounts.update_password(OWNER, "rotated", revoke_sessions=True)
        with pytest.raises(OmnigentError) as revoked:
            permissions.validate_account_authority(OWNER)
    assert revoked.value.code == ErrorCode.UNAUTHORIZED


@pytest.mark.asyncio
async def test_project_read_failure_does_not_stall_other_projects(scan_board, caplog):
    # A real connection fault must not starve later boards or prevent cursor continuation.
    board, clock = scan_board
    projects = [board.project(f"{number:x}" + "0" * 31) for number in range(1, 6)]
    broken, following, _, _, last = projects
    board.lead(following)
    board.lead(last)
    role = board.role(following, "Engineer", running=False)
    next_ticket = _ticket(board, following, role)
    last_role = board.role(last, "Engineer", running=False)
    last_ticket = _ticket(board, last, last_role)
    await _flush_usage(board)
    clock.now += 1801
    engine = get_or_create_engine(board.db_uri)

    def fail_project_read(_connection, _cursor, statement, parameters, _context, _many):
        parameter_sets = _context.compiled_parameters or [parameters]
        values = [
            value
            for bound in parameter_sets
            for value in (bound.values() if isinstance(bound, dict) else bound)
        ]
        keys = [
            value.hex() if isinstance(value, (bytes, memoryview)) else str(value).replace("-", "")
            for value in values
        ]
        if "projects.config" in statement and broken.id in keys:
            raise RuntimeError("Project metadata read unavailable")

    sa.event.listen(engine, "before_cursor_execute", fail_project_read)
    try:
        await board.worker._board_scan.maybe_scan(leased=False)
        assert len(_reminders(board, following, next_ticket)) == 1
        assert _reminders(board, last, last_ticket) == []
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        assert len(_reminders(board, last, last_ticket)) == 1
    finally:
        sa.event.remove(engine, "before_cursor_execute", fail_project_read)
    assert broken.id in caplog.text


@pytest.mark.asyncio
async def test_person_filed_untriaged_ticket_reaches_router_once_across_restarts(scan_board):
    # Creator provenance, system notes and fresh processes can defeat process-local triage dedup.
    board, clock = scan_board
    project = board.project()
    SqlAlchemyProjectStore(board.db_uri).update(
        project.id, user_id=OWNER, config={"reliability": {"stage_minutes": {"open": 0}}}
    )
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver)
    ticket = _ticket(board, project)
    with get_or_create_engine(board.db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicket)
            .where(
                SqlProjectTicket.workspace_id == current_workspace_id(),
                SqlProjectTicket.project_id == project.id,
                SqlProjectTicket.id == ticket["id"],
            )
            .values(requested_by=f"project:{uuid.uuid4().hex}")
        )
    board.factory.tickets.append_event(
        project.id,
        ticket["id"],
        kind="execution",
        payload={"text": "Automatic maintenance"},
        actor=EventActor(user_id=OWNER, agent_id=uuid.uuid4().hex),
        notification_state=NOTIFICATION_QUEUED,
    )
    try:
        clock.now += 239
        await board.worker._run_owned_pass()
        assert _reminders(board, project, ticket) == []
        clock.now += 61
        await board.worker._run_owned_pass()
        assert len(_reminders(board, project, ticket)) == 1
        replica = _worker(board, clock, deliver=deliver)
        await replica._board_scan.maybe_scan(leased=False)
        assert len(_reminders(board, project, ticket)) == 1
        clock.now += 601  # The digest window closes within BACKGROUND_DIGEST_SECONDS (600).
        await replica.run_pass()
        pending = board.conversations.list_pending_inputs(lead)
        assert len(pending) == 1
        assert "untriaged" in str(pending[0].data)
        assert "Needs triage" not in str(pending[0].data)
        board.comment(project, ticket["id"], "Please pick this up")
        clock.now += 61
        restarted = _worker(board, clock, deliver=deliver)
        await restarted._board_scan.maybe_scan(leased=False)
        assert len(_reminders(board, project, ticket)) == 1
    finally:
        await inputs.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    [
        "agent-filed",
        "system-filed",
        "agent-comment",
        "agent-edit",
        "assignee",
        "waiting",
        "needs-human",
        "another-stage",
        "disabled",
        "long-human-history",
        "old-agent-history",
    ],
)
async def test_untriaged_exclusions_remain_quiet(scan_board, reason, caplog):
    # Each cell prevents a false reminder; truncated history cannot establish untouched work.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    if reason == "agent-filed":
        ticket = tickets.create_ticket(
            board.factory, board.agent(project, role.active_session_id), title="Agent-filed work"
        )
    else:
        ticket = _ticket(board, project)
    if reason == "system-filed":
        with get_or_create_engine(board.db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlProjectTicketEvent)
                .where(
                    SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                    SqlProjectTicketEvent.project_id == project.id,
                    SqlProjectTicketEvent.ticket_id == ticket["id"],
                    SqlProjectTicketEvent.position == 0,
                )
                .values(agent_id=uuid.uuid4().hex)
            )
    if reason in ("agent-comment", "old-agent-history"):
        board.comment(project, ticket["id"], "I am triaging this", by=role.active_session_id)
    if reason == "agent-edit":
        tickets.update_ticket(
            board.factory,
            board.agent(project, role.active_session_id),
            ticket["id"],
            title="Triage started",
        )
    if reason in ("assignee", "waiting", "needs-human"):
        key, value = {
            "assignee": ("assignee", role.name),
            "waiting": ("waiting", "later"),
            "needs-human": ("needs-human", "question"),
        }[reason]
        tickets.update_ticket(
            board.factory,
            board.person(project),
            ticket["id"],
            add_labels=[{"key": key, "value": value}],
        )
    if reason == "another-stage":
        tickets.update_ticket(
            board.factory, board.person(project), ticket["id"], stage_id="in_progress"
        )
    if reason == "disabled":
        SqlAlchemyProjectStore(board.db_uri).update(
            project.id, user_id=OWNER, config={"reliability": {"triage_minutes": 0}}
        )
    if reason in ("long-human-history", "old-agent-history"):
        caplog.set_level("INFO", logger="omnigent.factory.board_scan")
        for _ in range(21):
            board.comment(project, ticket["id"], "More context from the requester")
    clock.now += 601
    await board.worker._board_scan.maybe_scan(leased=False)
    assert _reminders(board, project, ticket) == []
    if reason in ("long-human-history", "old-agent-history"):
        assert "untriageable tickets=1" in caplog.text
        assert "ticket number" not in caplog.text


_PR = "https://github.com/example-org/example-repo/pull/{}"


# Repository visibility by fake state; only an exact ``private: false`` is public.
_VISIBILITY: dict[str, dict] = {
    "merged-private": {"base": {"repo": {"private": True}}},
    "merged-no-visibility": {"base": {"repo": {}}},
    "merged-string-visibility": {"base": {"repo": {"private": "false"}}},
}


class _GitHub:
    """GitHub's REST API for pull requests, with a fixed state per PR number."""

    def __init__(self, states: dict[int, str], clock: FakeClock | None = None) -> None:
        self.states = states
        self.clock = clock or FakeClock()
        self.pull_reads: Counter[int] = Counter()
        self.anonymous_reads = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        if parts[3] != "pulls":
            body = {"check_runs": []} if parts[-1] == "check-runs" else {"statuses": []}
            return httpx.Response(200, json=body)
        number = int(parts[4])
        self.pull_reads[number] += 1
        self.anonymous_reads += "authorization" not in request.headers
        state = self.states[number]
        if state == "error":
            return httpx.Response(500)
        if state == "hidden":
            return httpx.Response(404, json={"message": "Not Found"})
        if state == "limited":
            return httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "0", "retry-after": "60"},
                json={"message": "API rate limit exceeded"},
            )
        age = 3 * 86400 if state == "merged-long-ago" else 60 if "merged" in state else None
        merged_at = (
            datetime.fromtimestamp(self.clock() - age, UTC).isoformat()
            if age is not None
            else None
        )
        return httpx.Response(
            200,
            json={
                "state": "open" if state == "open" else "closed",
                "title": "PR title read with the owner's token",
                "body": "PR body read with the owner's token",
                "merged_at": merged_at,
                "draft": False,
                "head": {"sha": "a" * 40},
                **_VISIBILITY.get(state, {"base": {"repo": {"private": False}}}),
            },
        )


@pytest.fixture
def github() -> Iterator[None]:
    github_pr_status.clear_cache()
    yield
    github_pr_status.clear_cache()


async def _owner_account(_user_id: str | None) -> tuple[str, str | None]:
    return "account:owner", "owner-token"


def _scanner(board: _Board, clock: FakeClock, fake: _GitHub, *, connected: bool = True):
    worker = _worker(board, clock)
    worker._board_scan._github_transport = httpx.MockTransport(fake)
    if connected:
        worker._board_scan._github_credential = _owner_account
    return worker


def _in_review(board: _Board, project, role, numbers: list[int], stage_id: str = "review"):
    ticket = _ticket(board, project, role)
    tickets.update_ticket(board.factory, board.person(project), ticket["id"], stage_id=stage_id)
    if numbers:
        tickets.comment_on_ticket(
            board.factory,
            board.agent(project, role.active_session_id),
            ticket["id"],
            text="Published the change",
            outputs=[{"type": "pull_request", "url": _PR.format(n)} for n in numbers],
        )
    for event in board.factory.tickets.list_events(project.id, ticket["id"]).items:
        board.factory.tickets.set_notification_state(event, NOTIFICATION_QUEUED)
    return ticket


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("question", "sign_off", "cleared"),
    [
        ("Please merge {url}", False, True),
        ("Which release should include {url}?", False, False),
        ("Please merge {url}", True, False),
    ],
    ids=[
        "merge-url",
        "unrelated-question",
        "sign-off",
    ],
)
async def test_external_merge_wakes_the_role_once_across_rescans_and_restarts(
    scan_board, github, question, sign_off, cleared
):
    """External merges settle only their merge asks, atomically with a durable, deduped wake."""
    board, clock = scan_board
    project = board.project()
    if sign_off:
        project = board.factory.settings.update(
            project.id,
            actor_user_id=OWNER,
            changes={"work_rules": software_template().document()},
            expected_config='"' + work_rules_fingerprint({}) + '"',
        )
        assert project is not None
    role = board.role(project, "Engineer")
    ticket = _in_review(board, project, role, [7])
    fake = _GitHub({7: "merged"}, clock)
    number = next(iter(fake.states))
    url = _PR.format(number)
    preserved = [
        {"key": "approved", "value": "a" * 40},
        {"key": "gate-ok", "value": "a" * 40},
        {"key": "waiting", "value": datetime.fromtimestamp(clock() + 86_400, UTC).isoformat()},
    ]
    if sign_off:
        preserved.append({"key": "risk", "value": "Check the release"})
    tickets.update_ticket(board.factory, board.person(project), ticket["id"], add_labels=preserved)
    asked = tickets.update_ticket(
        board.factory,
        board.agent(project, role.active_session_id),
        ticket["id"],
        add_labels=[{"key": "needs-human", "value": "Check the published change"}],
        comment=question.format(url=url),
    )["ask"]
    assert asked is not None
    assert asked["reason"] == ("risk-ok" if sign_off else "question")
    board.worker = _scanner(board, clock, fake)
    await board.worker._board_scan.maybe_scan(leased=False)
    reminders = _reminders(board, project, ticket)
    assert len(reminders) == 1
    stored = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert stored is not None
    current = tickets.get_ticket(board.factory, board.person(project), ticket["id"])
    assert current["ask"] == (None if cleared else asked), (
        "merged PR left its merge ask open" if cleared else "merged PR cleared an unfinished ask"
    )
    assert all(label in stored.labels for label in preserved)
    # Only the ticket's own number and title, the URL and that it merged; nothing else
    # read with the owner's token reaches project members.
    expected = (
        f'{SYSTEM_MESSAGE_PREFIX}T-{stored.number} "{stored.title}": '
        f"linked PR {_PR.format(7)} merged. Verify it delivers this ticket's approved change, "
        "then finish any duties still open on the ticket. This reminder doesn't move or "
        "accept the ticket."
    )
    if cleared:
        expected += " The merge ask was cleared because this PR has merged."
        assert reminders[0].payload["cleared_by"] == "merge"
        assert reminders[0].payload["changes"]["labels"] == stored.labels
    assert reminders[0].payload["text"] == expected
    await board.worker.run_pass()
    woken = [turn for turn in board.sent.turns if _PR.format(7) in turn.text]
    assert [turn.session_id for turn in woken] == [role.active_session_id]
    for restart in (False, True):
        if restart:
            board.worker = _scanner(board, clock, fake)
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
        await board.worker.run_pass()
    assert len(_reminders(board, project, ticket)) == 1
    assert len([turn for turn in board.sent.turns if _PR.format(7) in turn.text]) == 1
    stored = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert stored is not None and stored.stage_id == "review"  # Only the role closes it.
    current = tickets.get_ticket(board.factory, board.person(project), ticket["id"])
    assert current["ask"] == (None if cleared else asked)
    events = board.factory.tickets.list_events(project.id, ticket["id"]).items
    assert sum(event.kind == "ask" for event in events) == 1
    assert fake.pull_reads == {number: 2}  # One existing read per scanner instance.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("states", "reminded"),
    [
        ({7: "closed"}, []),
        ({7: "error"}, []),
        ({7: "limited"}, []),
        ({7: "hidden"}, []),
        ({7: "merged-private"}, []),
        ({7: "merged-no-visibility"}, []),
        ({7: "merged-string-visibility"}, []),
        ({7: "merged-long-ago"}, []),
        ({7: "merged", 8: "open"}, [7]),
        ({7: "merged", 8: "merged"}, [7, 8]),
    ],
    ids=[
        "closed-unmerged",
        "provider-error",
        "rate-limited",
        "hidden",
        "private-repo",
        "visibility-missing",
        "visibility-not-boolean",
        "old-merge",
        "one-of-two-merged",
        "two-merged",
    ],
)
async def test_only_a_merged_link_sends_a_reminder(scan_board, github, states, reminded):
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _in_review(board, project, role, list(states))
    fake = _GitHub(states, clock)
    board.worker = _scanner(board, clock, fake)
    await board.worker._board_scan.maybe_scan(leased=False)
    texts = [event.payload["text"] for event in _reminders(board, project, ticket)]
    assert [n for n in states if any(_PR.format(n) in text for text in texts)] == reminded
    assert fake.anonymous_reads == 0  # A PR the owner can't see isn't retried publicly.
    stored = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert stored is not None and stored.stage_id == "review"


@pytest.mark.asyncio
async def test_one_tick_reads_at_most_ten_linked_pull_requests_per_project(scan_board, github):
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    for number in range(1, 13):
        _in_review(board, project, role, [number])
    fake = _GitHub(dict.fromkeys(range(1, 13), "open"))
    engine = get_or_create_engine(board.db_uri)
    names: Counter[str] = Counter()

    def count(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("SELECT"):
            names[current_query_name() or ""] += 1

    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        await _scanner(board, clock, fake)._board_scan.maybe_scan(leased=False)
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)
    assert sum(fake.pull_reads.values()) == MERGE_CHECKS_PER_TICK
    # Each ticket's link list is a read too, so the same cap bounds them.
    link_reads = sum(n for name, n in names.items() if name.endswith("list_recent_ticket_events"))
    assert link_reads <= MERGE_CHECKS_PER_TICK
    assert fake.anonymous_reads == 0


_MERGE_STAGES = [
    {"id": "open", "name": "Not started"},
    {"id": "in_progress", "name": "Tests running"},
    {"id": "review", "name": "Agent review"},
    {"id": "verify", "name": "Human review"},
    {"id": "done", "name": "Done", "is_complete": True, "outcome": "done"},
    {"id": "shipped", "name": "Shipped", "is_complete": True, "outcome": "done"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage_id", "hold", "reminded"),
    [
        ("open", None, 1),
        ("in_progress", "waiting", 1),
        ("review", "needs-human", 1),
        ("verify", None, 1),
        ("done", None, 0),
        ("shipped", None, 0),
    ],
    ids=["not-started", "future-wait", "needs-human", "custom-active", "final", "custom-final"],
)
async def test_every_active_stage_hears_its_pr_merged(
    scan_board, github, stage_id, hold, reminded
):
    # Any active stage can hold a merged PR; a wait or a question never hides it.
    board, clock = scan_board
    project = board.project()
    board.factory.settings.update_stages(
        project.id,
        actor=EventActor(user_id=OWNER),
        actor_level=None,
        moves={},
        document={"stages": _MERGE_STAGES},
    )
    role = board.role(project, "Engineer")
    ticket = _in_review(board, project, role, [7], stage_id=stage_id)
    label = {
        "waiting": {
            "key": "waiting",
            "value": datetime.fromtimestamp(clock() + 86_400, UTC).isoformat() + " CI",
        },
        "needs-human": {"key": "needs-human", "value": f"Please merge {_PR.format(7)}"},
    }.get(hold)
    if label:
        tickets.update_ticket(
            board.factory, board.person(project), ticket["id"], add_labels=[label]
        )
    await _scanner(board, clock, _GitHub({7: "merged"}, clock))._board_scan.maybe_scan(
        leased=False
    )
    texts = [event.payload["text"] for event in _reminders(board, project, ticket)]
    assert sum(_PR.format(7) in text for text in texts) == reminded
    stored = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert stored is not None and stored.stage_id == stage_id
    if hold == "needs-human":
        assert all(label["key"] != "needs-human" for label in stored.labels)
    else:
        assert label is None or label in stored.labels


@pytest.mark.asyncio
async def test_a_ticket_with_many_links_reads_each_in_turn(scan_board, github):
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _in_review(board, project, role, list(range(1, 11)))
    tickets.comment_on_ticket(
        board.factory,
        board.agent(project, role.active_session_id),
        ticket["id"],
        text="Published a follow-up",
        outputs=[{"type": "pull_request", "url": _PR.format(11)}],
    )
    fake = _GitHub(dict.fromkeys(range(1, 12), "open"), clock)
    board.worker = _scanner(board, clock, fake)
    for _ in range(3):
        await board.worker._board_scan.maybe_scan(leased=False)
        clock.now += 61
    assert all(fake.pull_reads[number] == 1 for number in range(1, 12))


@pytest.mark.asyncio
async def test_a_refused_token_pauses_the_accounts_merge_checks(scan_board, github):
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    _in_review(board, project, role, [7])
    _in_review(board, project, role, [8])
    fake = _GitHub({7: "limited", 8: "limited"}, clock)
    board.worker = _scanner(board, clock, fake)
    await board.worker._board_scan.maybe_scan(leased=False)
    assert sum(fake.pull_reads.values()) == 1  # The refusal stops the rest of the batch.
    for _ in range(2):
        clock.now += 400  # Past each PR's five-minute re-read, inside the pause.
        await board.worker._board_scan.maybe_scan(leased=False)
    assert sum(fake.pull_reads.values()) == 1
    clock.now += 400
    await board.worker._board_scan.maybe_scan(leased=False)
    assert sum(fake.pull_reads.values()) > 1


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["closed", "merged-long-ago", "merged-private"])
async def test_a_settled_pull_request_is_read_once(scan_board, github, state):
    board, clock = scan_board
    project = board.project()
    _in_review(board, project, board.role(project, "Engineer"), [7])
    fake = _GitHub({7: state}, clock)
    board.worker = _scanner(board, clock, fake)
    for _ in range(3):
        await board.worker._board_scan.maybe_scan(leased=False)
        clock.now += 400
    assert fake.pull_reads[7] == 1


@pytest.mark.asyncio
async def test_a_project_without_a_recipient_does_not_hide_a_merge_from_another(
    scan_board, github
):
    # Projects of one owner share each PR's read; the earlier project's status is reused.
    board, clock = scan_board
    silent = board.project("a" * 32)  # Scanned first: its role has no running session.
    ticket = _ticket(board, silent, board.role(silent, "Engineer", running=False))
    tickets.update_ticket(board.factory, board.person(silent), ticket["id"], stage_id="review")
    tickets.comment_on_ticket(
        board.factory,
        board.person(silent),
        ticket["id"],
        text="Published the change",
        outputs=[{"type": "pull_request", "url": _PR.format(7)}],
    )
    other = board.project("b" * 32)
    woken = _in_review(board, other, board.role(other, "Engineer"), [7])
    fake = _GitHub({7: "merged"}, clock)
    await _scanner(board, clock, fake)._board_scan.maybe_scan(leased=False)
    assert fake.pull_reads[7] == 1
    assert _reminders(board, silent, ticket) == []
    assert len(_reminders(board, other, woken)) == 1


@pytest.mark.asyncio
async def test_one_accounts_read_never_answers_another_account(scan_board, github):
    # Each owner's read stays under that owner's credential, so both PRs are read.
    board, clock = scan_board
    first = board.project("a" * 32)
    second = board.project("b" * 32, owner="other@example.com")
    for project in (first, second):
        _in_review(board, project, board.role(project, "Engineer"), [7])
    fake = _GitHub({7: "open"}, clock)
    scanner = _scanner(board, clock, fake)

    async def per_owner(user_id: str | None) -> tuple[str, str | None]:
        return f"account:{user_id}", f"token-{user_id}"

    scanner._board_scan._github_credential = per_owner
    await scanner._board_scan.maybe_scan(leased=False)
    assert fake.pull_reads[7] == 2


@pytest.mark.asyncio
async def test_merge_checks_need_the_owners_github_account(scan_board, github):
    # Reads without credentials would spend the ticket page's small shared allowance.
    board, clock = scan_board
    project = board.project()
    ticket = _in_review(board, project, board.role(project, "Engineer"), [7])
    fake = _GitHub({7: "merged"}, clock)
    await _scanner(board, clock, fake, connected=False)._board_scan.maybe_scan(leased=False)
    assert not fake.pull_reads
    assert _reminders(board, project, ticket) == []


@pytest.mark.asyncio
async def test_a_pull_request_shared_by_two_tickets_is_read_once(scan_board, github):
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    first = _in_review(board, project, role, [7])
    second = _in_review(board, project, role, [7], stage_id="in_progress")
    fake = _GitHub({7: "merged"}, clock)
    board.worker = _scanner(board, clock, fake)
    await board.worker._board_scan.maybe_scan(leased=False)
    assert fake.pull_reads[7] == 1
    for restart in (False, True):
        if restart:
            board.worker = _scanner(board, clock, fake)
        clock.now += 400  # Past the five-minute re-read.
        await board.worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, project, first)) == len(_reminders(board, project, second)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("linked", "probes"), [("none-active", 0), ("no-pr", 1)])
async def test_merge_check_reads_links_only_for_active_tickets(scan_board, github, linked, probes):
    # An active ticket costs one batched link probe per page, and no per-ticket read without a PR.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    for _ in range(3):
        if linked == "no-pr":
            _in_review(board, project, role, [])
        else:
            _ticket(board, project, role, stage_id="done")
    fake = _GitHub({})
    engine = get_or_create_engine(board.db_uri)
    names: Counter[str] = Counter()

    def count(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("SELECT"):
            names[current_query_name() or ""] += 1

    sa.event.listen(engine, "before_cursor_execute", count)
    try:
        await _scanner(board, clock, fake)._board_scan.maybe_scan(leased=False)
    finally:
        sa.event.remove(engine, "before_cursor_execute", count)
    assert sum(n for name, n in names.items() if name.endswith("scan_output_tickets")) == probes
    assert sum(n for name, n in names.items() if name.endswith("list_recent_ticket_events")) == 0
    assert sum(fake.pull_reads.values()) == 0


@pytest.mark.asyncio
async def test_merge_checks_resume_after_a_full_read_budget(scan_board, github):
    # Without a resume point, the same first ten links would use every tick's budget forever.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    by_number = {number: _in_review(board, project, role, [number]) for number in range(1, 12)}
    states = dict.fromkeys(by_number, "open")
    fake = _GitHub(states, clock)
    board.worker = _scanner(board, clock, fake)
    await board.worker._board_scan.maybe_scan(leased=False)
    unread = [number for number in states if not fake.pull_reads[number]]
    assert len(unread) == 1
    states[unread[0]] = "merged"
    clock.now += 61
    await board.worker._board_scan.maybe_scan(leased=False)
    assert fake.pull_reads[unread[0]] == 1
    texts = [event.payload["text"] for event in _reminders(board, project, by_number[unread[0]])]
    assert sum(_PR.format(unread[0]) in text for text in texts) == 1


@pytest.mark.asyncio
async def test_merge_reminders_share_the_ticks_ten_write_budget(scan_board, github):
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    stalled = [_ticket(board, project, role) for _ in range(10)]
    clock.now += 1801
    # Fresh activity keeps the merged ticket out of the stall pass, so only its merge writes.
    merged = _in_review(board, project, role, [7])
    board.worker = _scanner(board, clock, _GitHub({7: "merged"}, clock))
    await board.worker._board_scan.maybe_scan(leased=False)
    written = sum(len(_reminders(board, project, ticket)) for ticket in [*stalled, merged])
    assert written == 10
    # The deferred reminder lands once the board's rotation reaches its ticket again.
    for _ in range(3):
        clock.now += 61
        await board.worker._board_scan.maybe_scan(leased=False)
    texts = [event.payload["text"] for event in _reminders(board, project, merged)]
    assert sum(_PR.format(7) in text for text in texts) == 1


@pytest.mark.asyncio
async def test_an_unreadable_link_skips_only_its_ticket(scan_board, github):
    # A damaged output payload must not stop the project's scan on the same page every tick.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    healthy = _in_review(board, project, role, [8])
    clock.now += 1
    damaged = _in_review(board, project, role, [7])  # Newest, so the page reads it first.
    output = next(
        event
        for event in board.factory.tickets.list_events(project.id, damaged["id"]).items
        if event.kind == "output"
    )
    with get_or_create_engine(board.db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlProjectTicketEvent)
            .where(
                SqlProjectTicketEvent.workspace_id == current_workspace_id(),
                SqlProjectTicketEvent.project_id == project.id,
                SqlProjectTicketEvent.ticket_id == damaged["id"],
                SqlProjectTicketEvent.id == output.id,
            )
            .values(payload=sa.type_coerce(b"broken", sa.LargeBinary))
        )
    board.worker = _scanner(board, clock, _GitHub({7: "merged", 8: "merged"}, clock))
    await board.worker._board_scan.maybe_scan(leased=False)
    activity = board.factory.tickets.scan_ticket_activity(project.id, [damaged["id"]])
    assert not any(event.actor.agent_id == SYSTEM_ACTOR for event in activity[damaged["id"]])
    assert len(_reminders(board, project, healthy)) == 1


def test_system_reminder_reads_as_system_in_activity_and_digest(scan_board):
    # The reminder keeps the owner's user id for authorization, but display names the system.
    board, _clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role)
    snapshot = board.factory.tickets.get_ticket(project.id, ticket["id"])
    assert snapshot is not None
    assert board.factory.tickets.append_scan_reminder(
        snapshot,
        event_id=uuid.uuid4().hex,
        actor=EventActor(user_id=OWNER, agent_id=SYSTEM_ACTOR),
        text="Automatic board check: this ticket has stalled.",
    )
    board.comment(project, ticket["id"], "Looking into it")
    events = board.factory.tickets.list_events(project.id, ticket["id"]).items
    reminder = next(event for event in events if event.actor.agent_id == SYSTEM_ACTOR)
    person = next(
        event for event in events if event.kind == "comment" and event.actor.agent_id is None
    )

    assert event_view(reminder, Roles())["system"] is True
    assert "system" not in event_view(person, Roles())
    assert "From System:" in ticket_batch_turn([reminder])
    assert "From System:" not in ticket_batch_turn([person])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interval, expected",
    [(None, board_scan.SCAN_SECONDS), (300, 300), (0, 60), ("300", 60), ("raise", 60)],
)
async def test_scan_interval_sets_the_wait_before_the_next_scan(scan_board, interval, expected):
    # Only a positive number changes the wait; zero, non-numbers and failed reads keep 60 s.
    board, clock = scan_board

    def read() -> float:
        if interval == "raise":
            raise RuntimeError("flag store unavailable")
        return interval

    worker = FactoryNotifications(
        board.factory,
        board.sent,
        clock=clock,
        monotonic=clock,
        elect_scanner=lambda: True,
        batch_writes_enabled=lambda: board.flags.enabled(Feature.FACTORY_DIGEST_WRITES),
        scan_interval=None if interval is None else read,
    )
    started = clock()
    await worker._board_scan.maybe_scan(leased=False)
    assert worker._board_scan._next_at == started + expected


@pytest.mark.asyncio
async def test_a_negative_scan_interval_turns_the_scan_off_until_it_changes(scan_board):
    # A due wake proves the scan ran: off holds it back, and turning the scan on delivers it.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role, stage_id="open")
    until = datetime.fromtimestamp(clock() + 1, UTC).isoformat() + " Check the import now"
    tickets.update_ticket(
        board.factory,
        board.agent(project, role.active_session_id),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": until}],
    )
    interval = [-1]
    worker = FactoryNotifications(
        board.factory,
        board.sent,
        clock=clock,
        monotonic=clock,
        elect_scanner=lambda: True,
        batch_writes_enabled=lambda: board.flags.enabled(Feature.FACTORY_DIGEST_WRITES),
        scan_interval=lambda: interval[0],
    )
    clock.now += 2
    await worker._board_scan.maybe_scan(leased=False)
    assert _reminders(board, project, ticket) == []
    assert worker._board_scan._next_at == clock() + board_scan.SCAN_SECONDS
    interval[0] = 300
    clock.now += board_scan.SCAN_SECONDS
    await worker._board_scan.maybe_scan(leased=False)
    assert len(_reminders(board, project, ticket)) == 1


@pytest.mark.parametrize(
    "value, expected",
    [
        (5, 5.0),
        (-1, None),
        (0, 60.0),
        (float("nan"), 60.0),
        (float("inf"), 60.0),
        (float("-inf"), 60.0),
        (True, 60.0),
        ("5", 60.0),
    ],
)
def test_only_a_finite_negative_value_turns_a_loop_off(value, expected):
    # Every cadence hook shares this normalization, so a malformed value never stops a loop.
    assert board_scan.seconds_or_off(value, 60.0) == expected


@pytest.mark.asyncio
async def test_a_saved_reminder_hints_open_panels(scan_board):
    # Reminders reach no ticket listener, so the activity hint is how an open panel learns.
    board, clock = scan_board
    project = board.project()
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role, stage_id="open")
    until = datetime.fromtimestamp(clock() + 1, UTC).isoformat() + " Check the import now"
    tickets.update_ticket(
        board.factory,
        board.agent(project, role.active_session_id),
        ticket["id"],
        add_labels=[{"key": "waiting", "value": until}],
    )
    hints = []
    stop = board.factory.on_ticket_activity(hints.append)
    try:
        hints.clear()
        clock.now += 2
        await board.worker._board_scan.maybe_scan(leased=False)
    finally:
        stop()
    assert len(_reminders(board, project, ticket)) == 1
    assert [(hint.project_id, hint.ticket_ids) for hint in hints] == [
        (project.id, frozenset({ticket["id"]}))
    ]
