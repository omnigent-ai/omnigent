"""Ticket writes preserve JSON receipts, stored authority and single-dispatch outcomes."""

import asyncio
import json
from functools import partial
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from pydantic import BaseModel, ValidationError

from omnigent.db.db_models import (
    SqlProjectTicket,
    SqlProjectTicketEvent,
    SqlSessionPermission,
    current_workspace_id,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import agent_caller
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.intake import FileTicket, file_ticket, read_audit
from omnigent.factory.runtime import TicketActivityChange, collect_ticket_writes
from omnigent.factory.ticket_routes import CommentCreate, TicketCreate, TicketEdit
from omnigent.factory.ticket_store import EventActor
from omnigent.factory.tickets import get_ticket
from omnigent.factory.tools import _write_receipt
from omnigent.planes.api import (
    CommentReceipt,
    IntakeReceipt,
    TicketCommentRequest,
    TicketCreateRequest,
    TicketIntakeRequest,
    TicketReceipt,
    TicketUpdateRequest,
    TicketWriteActor,
    TicketWriteError,
    TicketWriteErrorCode,
    TicketWrites,
)
from omnigent.planes.inprocess import InProcessTicketWrites
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
from omnigent.server.permissions import session_owner_id
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import recorded_statements
from tests.factory.test_notifications import OWNER, _Board


def _json[Model: BaseModel](value: Model) -> Model:
    model: type[Model] = type(value)
    return model.model_validate_json(json.dumps(value.model_dump(mode="json")))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("turn_user", "claimed_user", "numbers_ready"),
    [
        (None, None, True),
        ("asker@example.com", None, True),
        ("asker@example.com", "asker@example.com", True),
        (None, None, False),
    ],
    ids=["owner-fallback", "stored-actor", "matching-claim", "numbers-unavailable"],
)
async def test_ticket_write_contract(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    turn_user: str | None,
    claimed_user: str | None,
    numbers_ready: bool,
) -> None:
    """Guard wire-model parity, attribution and persisted writes with optional ticket numbers."""
    permissions = SqlAlchemyPermissionStore(db_uri)
    board = _Board(
        db_uri,
        session_owner=partial(session_owner_id, SqlAlchemyConversationStore(db_uri), permissions),
        permission_store=permissions,
        ticket_numbers_ready=lambda: numbers_ready,
    )
    factory = board.factory
    factory.ticket_url = lambda ticket: (
        f"https://app.example.com/projects/{ticket.project_id}/T-{ticket.number}"
    )
    app = FastAPI()
    app.state.factory = factory
    app.state.factory_forwarded_caps_enabled = lambda: True
    receiver: TicketWrites = InProcessTicketWrites(factory, app=app)
    try:
        own = board.project()
        target = board.project()
        factory.settings.update(
            target.id, actor_user_id=OWNER, changes={"board_readers": [own.id]}
        )
        session_id = board.lead(own)
        permissions.grant(OWNER, session_id, LEVEL_OWNER)
        board.conversations.set_labels(session_id, {"unrelated": "not needed by writes"})
        if turn_user is not None:
            board.conversations.set_labels(session_id, {_TURN_ACTOR_LABEL: turn_user})
        derived_user = turn_user or OWNER
        actor = TicketWriteActor(
            session_id=session_id,
            user_id=claimed_user,
            agent_identity_id=LEAD_IDENTITY_UUID,
        )
        scope = {"workspace_id": current_workspace_id(), "project_id": own.id, "actor": actor}
        receipt_keys = {
            "id",
            "number",
            "title",
            "stage_id",
            "labels",
            "last_position",
            "ticket_url",
        }

        if turn_user is None and numbers_ready:
            for arguments, wire, sample in (
                (TicketCreate, TicketCreateRequest, {"title": "Check"}),
                (TicketEdit, TicketUpdateRequest, {"ticket_id": "f" * 32}),
                (CommentCreate, TicketCommentRequest, {"ticket_id": "f" * 32, "text": "Check"}),
                (FileTicket, TicketIntakeRequest, {"source_project_id": own.id, "title": "Check"}),
            ):
                assert set(arguments.model_fields) <= set(wire.model_fields)
                assert "unknown" not in wire(**scope, **sample, unknown=True).model_dump()
            for missing in ("session_id", "user_id", "agent_identity_id"):
                values = actor.model_dump()
                del values[missing]
                with pytest.raises(ValidationError):
                    TicketWriteActor.model_validate(values)
            with pytest.raises(ValidationError):
                TicketWriteActor.model_validate({**actor.model_dump(), "level_cap": "100"})
            error_statuses: dict[TicketWriteErrorCode, int] = {
                "resource_not_found": 404,
                "refused": 403,
                "invalid": 422,
                "conflict": 409,
                "outcome_unknown": 504,
                "rate_limited": 429,
                "storage_unavailable": 503,
            }
            for code, status in error_statuses.items():
                error = _json(TicketWriteError(code=code, message="Write failed", retry_after=30))
                assert (
                    error.code == code and error.status_code == status and error.retry_after == 30
                )
                assert error.model_dump() == {
                    "code": code,
                    "message": "Write failed",
                    "retry_after": 30,
                }

        with collect_ticket_writes() as published, recorded_statements(db_uri) as statements:
            created = _json(
                await receiver.create(
                    _json(
                        TicketCreateRequest(
                            **scope,
                            title="Investigate",
                            description="Initial details",
                            priority=2,
                            labels=[{"key": "priority", "value": "low"}],
                        )
                    )
                )
            )
        print(f"Create statements: {len(statements)}")
        assert isinstance(created, TicketReceipt), created
        label_reads = [query for query in statements if "FROM conversation_labels" in query]
        assert label_reads and all(
            "conversation_labels.key IN" in query.replace('"', "").replace("`", "")
            for query in label_reads
        )
        owner_reads = [
            query
            for query in statements
            if "FROM session_permissions" in query and "JOIN users" in query
        ]
        assert len(owner_reads) == 1 and "ORDER BY session_permissions.user_id" in owner_reads[0]
        assert len(published) == 1 and published[0].ticket_id == created.id
        assert set(created.model_dump()) == receipt_keys
        assert created.title == "Investigate" and created.last_position == 0
        assert created.labels == [{"key": "priority", "value": "low"}]
        ticket = factory.tickets.get_ticket(own.id, created.id)
        assert ticket is not None and ticket.requested_by == derived_user
        assert ticket.priority == 2
        update = _json(TicketUpdateRequest(**scope, ticket_id=created.id, title="Investigated"))
        assert update.related_ids is None
        assert _json(update.model_copy(update={"related_ids": []})).related_ids == []
        updated = _json(await receiver.update(update))
        assert isinstance(updated, TicketReceipt), updated
        assert set(updated.model_dump()) == {*receipt_keys, "ask"} and updated.ask is None
        assert updated.id == created.id and updated.title == "Investigated"
        assert updated.last_position == 1
        expected_url = (
            f"https://app.example.com/projects/{own.id}/T-{created.number}"
            if numbers_ready
            else None
        )
        assert created.ticket_url == updated.ticket_url == expected_url
        persisted = factory.tickets.get_ticket(own.id, created.id)
        assert persisted is not None and persisted.title == "Investigated"
        assert persisted.priority == 2

        commented = _json(
            await receiver.comment(
                _json(TicketCommentRequest(**scope, ticket_id=created.id, text="Findings"))
            )
        )
        assert isinstance(commented, CommentReceipt), commented
        assert set(commented.model_dump()) == {"ticket", "comment"}
        assert set(commented.ticket.model_dump()) == receipt_keys
        assert set(commented.comment.model_dump()) == {"id", "position", "kind"}
        assert commented.ticket.last_position == commented.comment.position == 2
        if not numbers_ready:
            for receipt in (created, updated, commented.ticket):
                assert "number" in receipt.model_dump() and receipt.number is None
        events = factory.tickets.list_events(own.id, created.id).items
        assert [event.position for event in events] == [0, 1, 2]
        assert [event.kind for event in events] == ["created", "updated", "comment"]
        assert events[0].payload["priority"] == 2
        assert all(
            event.actor == EventActor(user_id=derived_user, session_id=session_id)
            for event in events
        )
        assert events[-1].id == commented.comment.id
        caller = agent_caller(factory, own, session_id, derived_user)
        assert commented.ticket.model_dump() == _write_receipt(
            get_ticket(factory, caller, created.id)
        )

        for priority in (1, 0):
            receipt = _json(
                await receiver.update(
                    _json(TicketUpdateRequest(**scope, ticket_id=created.id, priority=priority))
                )
            )
            assert isinstance(receipt, TicketReceipt), receipt
            saved = factory.tickets.get_ticket(own.id, created.id)
            assert saved is not None and saved.priority == priority

        with recorded_statements(db_uri) as statements:
            filed = _json(
                await receiver.intake(
                    _json(
                        TicketIntakeRequest(
                            workspace_id=current_workspace_id(),
                            project_id=target.id,
                            actor=actor,
                            source_project_id=own.id,
                            title="Follow up",
                            description="Please triage",
                        )
                    )
                )
            )
        assert isinstance(filed, IntakeReceipt), filed
        # Two core reads, plus the target locks for admission and ticket creation.
        assert sum("FROM projects" in query for query in statements) == 4
        label_reads = [query for query in statements if "FROM conversation_labels" in query]
        assert label_reads and all(
            "conversation_labels.key IN" in query.replace('"', "").replace("`", "")
            for query in label_reads
        )
        unprojected = factory.session_conversation(session_id)
        assert unprojected is not None and "unrelated" in unprojected.labels
        assert filed.model_dump() == {
            "object": "project.intake_ticket",
            "project_id": target.id,
            "id": filed.id,
        }
        intake_events = factory.tickets.list_events(target.id, filed.id).items
        assert intake_events[0].position == 0
        assert intake_events[0].actor == EventActor(user_id=derived_user)
        intake_ticket = factory.tickets.get_ticket(target.id, filed.id)
        assert intake_ticket is not None and intake_ticket.requested_by == derived_user
        audit = read_audit(factory, target, after=None, limit=10)
        assert [event["filed_for"] for event in audit["data"]] == [derived_user]

        if turn_user is not None or not numbers_ready:
            return

        board.conversations.set_labels(session_id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)})
        for enabled in (False, True):
            factory.settings.update(target.id, actor_user_id=OWNER, changes={"enabled": enabled})
            if enabled:
                factory.identities.delete_project_identities(target.id)
            refused_intake = await receiver.intake(
                TicketIntakeRequest(
                    **{**scope, "project_id": target.id},
                    source_project_id=own.id,
                    title="Refused",
                )
            )
            with pytest.raises(OmnigentError) as local:
                file_ticket(
                    factory,
                    unprojected,
                    {"run_as": OWNER, "level_cap": str(LEVEL_READ)},
                    FileTicket(project_id=target.id, title="Refused"),
                )
            assert isinstance(refused_intake, TicketWriteError)
            assert (refused_intake.status_code, refused_intake.message) == (
                local.value.http_status,
                local.value.message,
            )
        board.conversations.delete_label(session_id, TURN_LEVEL_CAP_LABEL)

        missing = _json(
            await receiver.update(
                _json(TicketUpdateRequest(**scope, ticket_id="f" * 32, title="Missing"))
            )
        )
        assert isinstance(missing, TicketWriteError)
        assert missing.code == "resource_not_found" and missing.status_code == 404

        # A stored reservation without a readable cap must never become uncapped access.
        board.conversations.set_labels(
            session_id, {FORWARDED_INPUT_CAP_LABEL: json.dumps({"a" * 32: None})}
        )
        refused = _json(await receiver.update(update))
        assert isinstance(refused, TicketWriteError)
        assert refused.code == "refused" and refused.status_code == 403
        board.conversations.set_labels(
            session_id,
            {FORWARDED_INPUT_CAP_LABEL: "{}", TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)},
        )
        refused = _json(await receiver.update(update))
        assert isinstance(refused, TicketWriteError) and refused.code == "refused"
        board.conversations.delete_label(session_id, TURN_LEVEL_CAP_LABEL)

        invalid = _json(await receiver.create(_json(TicketCreateRequest(**scope, title=" "))))
        assert isinstance(invalid, TicketWriteError)
        assert invalid.code == "invalid" and invalid.status_code == 422

        original_to_thread = asyncio.to_thread
        calls = 0

        async def lose_reply(function: Any, *args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            await original_to_thread(function, *args, **kwargs)
            raise TimeoutError("Reply lost after dispatch")

        with monkeypatch.context() as fault:
            fault.setattr(asyncio, "to_thread", lose_reply)
            unknown = _json(
                await receiver.create(_json(TicketCreateRequest(**scope, title="Lost reply")))
            )
        assert isinstance(unknown, TicketWriteError)
        assert unknown.code == "outcome_unknown" and unknown.status_code == 504
        assert calls == 1
        assert [ticket.title for ticket in factory.tickets.list_tickets(own.id).items].count(
            "Lost reply"
        ) == 1

        # A typed error during receipt enrichment still follows a committed write.
        written: list[TicketActivityChange] = []
        remove_listener = factory.on_ticket_events(written.append)

        def fail_enrichment(*_args: Any) -> None:
            if written:
                raise OmnigentError("Receipt read failed", code=ErrorCode.FORBIDDEN)

        engine = factory.tickets._engine
        sa.event.listen(engine, "before_cursor_execute", fail_enrichment)
        try:
            enriched = _json(
                await receiver.update(
                    _json(TicketUpdateRequest(**scope, ticket_id=created.id, stage_id="done"))
                )
            )
        finally:
            sa.event.remove(engine, "before_cursor_execute", fail_enrichment)
            remove_listener()
        assert isinstance(enriched, TicketWriteError)
        assert enriched.code == "outcome_unknown"
        stored = factory.tickets.get_ticket(own.id, created.id)
        assert stored is not None and stored.stage_id == "done"
    finally:
        factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "authority",
    [
        "forged-user",
        "missing-session",
        "archived-session",
        "agent-identity",
        "project",
        "workspace",
        "owner-truncated",
    ],
)
async def test_ticket_write_refuses_changed_authority(db_uri: str, authority: str) -> None:
    board = _Board(db_uri)
    factory = board.factory
    try:
        own = board.project()
        destination = own
        session_id = board.lead(own)
        SqlAlchemyPermissionStore(db_uri).grant(OWNER, session_id, LEVEL_OWNER)
        user_id = OWNER
        identity_id = LEAD_IDENTITY_UUID
        workspace_id = current_workspace_id()
        if authority == "forged-user":
            user_id = "member@example.com"
            board.share(own, user_id, LEVEL_EDIT)
        elif authority == "missing-session":
            session_id = "e" * 32
        elif authority == "archived-session":
            board.conversations.update_conversation(session_id, archived=True)
        elif authority == "agent-identity":
            identity_id = "f" * 32
        elif authority == "project":
            destination = board.project()
        elif authority == "workspace":
            workspace_id += 1
        elif authority == "owner-truncated":
            with factory.tickets._engine.begin() as connection:
                connection.execute(
                    sa.insert(SqlSessionPermission),
                    [
                        {
                            "workspace_id": workspace_id,
                            "conversation_id": session_id,
                            "user_id": f"member{index}@example.com",
                            "level": LEVEL_READ,
                        }
                        for index in range(100)
                    ],
                )

        with recorded_statements(db_uri) as statements:
            refused = _json(
                await InProcessTicketWrites(factory).create(
                    _json(
                        TicketCreateRequest(
                            workspace_id=workspace_id,
                            project_id=destination.id,
                            actor=TicketWriteActor(
                                session_id=session_id,
                                user_id=user_id,
                                agent_identity_id=identity_id,
                            ),
                            title="Refused write",
                        )
                    )
                )
            )
        with factory.tickets._engine.connect() as connection:
            for model in (SqlProjectTicket, SqlProjectTicketEvent):
                assert connection.scalar(sa.select(sa.func.count()).select_from(model)) == 0
        assert isinstance(refused, TicketWriteError), refused
        assert (refused.code, refused.status_code) == (
            ("resource_not_found", 404)
            if authority in {"project", "workspace"}
            else ("refused", 403)
        )
        if authority == "workspace":
            assert refused.message == "Project or ticket not found"
            assert statements == []
        if authority in {"missing-session", "archived-session"}:
            assert refused.message == "The source session is unavailable"
    finally:
        factory.close()
