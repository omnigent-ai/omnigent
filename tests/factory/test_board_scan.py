"""Board reminders preserve rotation, durable deduplication and gated database budgets."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import SqlProjectTicket, SqlProjectTicketEvent, current_workspace_id
from omnigent.db.query_context import current_query_name
from omnigent.db.utils import get_or_create_engine
from omnigent.factory import ticket_store, tickets
from omnigent.factory.board_scan import SYSTEM_ACTOR, reminder_id
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.notifications import FactoryNotifications
from omnigent.factory.ticket_store import NOTIFICATION_QUEUED, EventActor
from omnigent.planes.api import TurnDeliveryRequest
from omnigent.planes.inprocess import InProcessTurnDelivery
from omnigent.server.feature_flags import FEATURES_ENV_VAR, Feature, resolve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import recorded_statements
from tests.factory._beta_helpers import FakeClock
from tests.factory.test_notifications import OWNER, _Board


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
    board: _Board, clock: FakeClock, election: bool = True, deliver=None
) -> FactoryNotifications:
    return FactoryNotifications(
        board.factory,
        deliver or board.sent,
        clock=clock,
        monotonic=clock,
        elect_scanner=lambda: election,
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
    wake_text = json.loads(
        delivered[0].text.split("<<<TICKET_EVENT\n", 1)[1].split("\nTICKET_EVENT>>>", 1)[0]
    )["text"]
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
    if case in {"changed", "malformed", "timezone-less", "capped", "future", "empty"}:
        assert wakes == []
        assert any(label["key"] == "waiting" for label in stored.labels)
        if case == "changed":
            assert any(label.get("value") == replacement for label in stored.labels)
        if case == "capped":
            assert "unwritten waits=1" in caplog.text
        if case in {"malformed", "timezone-less", "empty"}:
            assert "invalid waits=1" in caplog.text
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
@pytest.mark.parametrize("owner", ["role", "label", "link"])
async def test_stall_delivery_survives_repeated_pass_restart_and_new_activity(scan_board, owner):
    # Durable generations prevent duplicate wakes while genuine activity starts a new clock.
    board, clock = scan_board
    project = board.project()
    lead, inputs, deliver = _lead_delivery(board, project)
    board.worker = _worker(board, clock, deliver=deliver)
    role = board.role(project, "Engineer")
    ticket = _ticket(board, project, role if owner == "role" else None)
    if owner != "role":
        # A person's ticket worked by their own agent, recorded at handoff.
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
        clock.now += 181
        await board.worker.run_pass()
        pending = board.conversations.list_pending_inputs(lead)
        assert len(pending) == 1
        assert "stalled" in str(pending[0].data)
        if owner != "role":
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
    clock.now += 1801
    await board.worker._board_scan.maybe_scan(leased=False)
    assert _reminders(board, project, ticket) == []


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
@pytest.mark.parametrize("state", ["empty", "stalled", "finished-wait"])
@pytest.mark.parametrize("gate", ["background", "deployment", "digests"])
async def test_disabled_scan_has_main_zero_statement_shape(scan_board, state, gate):
    # A populated off-path grid catches label, lease and continuation reads hidden by empty tests.
    board, clock = scan_board
    if state != "empty":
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


@pytest.mark.asyncio
async def test_write_budget_resumes_before_repeatedly_active_tickets(scan_board):
    # Busy tickets at the start of a page must not starve its later tickets.
    board, clock = scan_board
    project = board.project()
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
async def test_project_read_failure_does_not_stall_other_projects(scan_board, caplog):
    # A real connection fault must not starve later boards or prevent cursor continuation.
    board, clock = scan_board
    projects = [board.project(f"{number:x}" + "0" * 31) for number in range(1, 6)]
    broken, following, _, _, last = projects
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
        clock.now += 181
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
