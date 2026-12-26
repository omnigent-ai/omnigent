"""Guard consent reservation races, rollback and retry on every supported SQL database."""

from __future__ import annotations

import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
import sqlalchemy as sa

from omnigent.db.db_models import workspace_scope
from omnigent.db.query_context import current_query_name
from omnigent.factory.ticket_store import (
    EventActor,
    PromptCitationUsedError,
    SqlAlchemyProjectTicketStore,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


@pytest.mark.parametrize("conflict", [False, True], ids=["race", "rollback-and-retry"])
def test_prompt_answer_reservation_is_atomic(db_uri: str, conflict: bool) -> None:
    store = SqlAlchemyProjectTicketStore(db_uri)
    project, target, source, anchor = (uuid.uuid4().hex for _ in range(4))
    owner = EventActor(user_id="owner@example.test")
    router = EventActor(user_id=owner.user_id, session_id=source)
    with workspace_scope(0):
        SqlAlchemyProjectStore(db_uri).create(project, "Prompt reservations", owner.user_id)
        ticket = store.create_ticket(
            project, title="Question", description="", stage_id="open", actor=owner
        )
        store.link_session(project, ticket.id, target)
        comment = store.append_event(
            project, ticket.id, kind="comment", payload={"text": "OK"}, actor=owner
        )
        assert comment is not None
        before = store.get_ticket(project, ticket.id).next_event_position
    payload = {
        "type": "prompt_answer",
        "version": 1,
        "action": "accept",
        "outcome": "delivery_unknown",
        "content_recorded": False,
        "citation": {"kind": "ticket_comment", "ticket_id": ticket.id, "event_id": comment.id},
    }
    injected = threading.Event()
    fault_lock = threading.Lock()
    automatic = store._engine.dialect.name in ("mysql", "cockroachdb")

    class SerializationFailure(Exception):
        sqlstate = "40001"

    def driver_conflict(_conn, _cursor, sql, *_args):
        if (
            conflict
            and current_query_name() == "omnigent.factory.ticket_store.record_prompt_answer"
            and sql.lstrip()
            .lower()
            .replace('"', "")
            .replace("`", "")
            .startswith("insert into project_ticket_events")
        ):
            with fault_lock:
                if injected.is_set():
                    return
                injected.set()
            # The statement ran; the driver's failure must roll back its row and counter.
            raise sa.exc.DBAPIError(
                sql, {}, SerializationFailure(1213, "concurrency conflict"), False
            )

    def linked(locked_project, session):
        return store.linked_prompt_tickets(
            locked_project.id, [ticket.id], [target], session=session
        )

    def reserve():
        with workspace_scope(0):
            return store.record_prompt_answer(
                project,
                [ticket.id],
                answer_id=anchor,
                payload=payload,
                actor=router,
                authorize=linked,
                citation_ticket_id=ticket.id,
            )

    start = threading.Barrier(2)

    def contender():
        start.wait(timeout=10)
        try:
            return "reserved", reserve()
        except PromptCitationUsedError:
            return "used", None
        except sa.exc.DBAPIError:
            return "database_failure", None

    sa.event.listen(store._engine, "after_cursor_execute", driver_conflict)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(contender) for _ in range(2)]
            results = [future.result(timeout=20) for future in futures]
    finally:
        sa.event.remove(store._engine, "after_cursor_execute", driver_conflict)
    assert injected.is_set() is conflict
    assert sorted(result for result, _ in results) == (
        ["database_failure", "reserved"] if conflict and not automatic else ["reserved", "used"]
    )
    with workspace_scope(0):
        events = store.list_events(project, ticket.id).items
        audits = [event for event in events if event.payload.get("type") == "prompt_answer"]
        assert len(audits) == 1 and audits[0].id == anchor
        assert audits[0].position == before
        assert store.get_ticket(project, ticket.id).next_event_position == before + 1
        with pytest.raises(PromptCitationUsedError):
            reserve()
        store.finish_prompt_answer(project, [ticket.id], anchor, "not_delivered")
        retry = reserve()
        retry_id = retry[0][1].id
        assert retry_id != anchor
        store.finish_prompt_answer(project, [ticket.id], retry_id, "accepted")
        with pytest.raises(PromptCitationUsedError):
            reserve()
        audits = [
            event
            for event in store.list_events(project, ticket.id).items
            if event.payload.get("type") == "prompt_answer"
        ]
        assert {event.position for event in audits} == {before, before + 1}
        assert {event.payload["outcome"] for event in audits} == {"not_delivered", "accepted"}
        assert store.get_ticket(project, ticket.id).next_event_position == before + 2
