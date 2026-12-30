"""Private ticket writes keep service attribution and never replay ambiguous outcomes."""

import asyncio
import contextlib
import json
import ssl
import threading
from collections.abc import Iterator
from functools import partial
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI, Request
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from omnigent.db.db_models import SqlConversation, current_workspace_id, workspace_scope
from omnigent.entities.conversation import MessageData, NewConversationItem
from omnigent.errors import OmnigentError
from omnigent.factory import tickets as ticket_actions
from omnigent.factory.access import FactoryAccess
from omnigent.factory.intake_routes import create_intake_router
from omnigent.factory.notifications import OPENER_PROOF_ACTOR_KEY, FactoryNotifications
from omnigent.factory.runtime import _ROLE_LINEAGE_MAX
from omnigent.factory.ticket_store import NOTIFICATION_PENDING, EventActor
from omnigent.factory.tools import FactoryTools
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.planes.api import (
    GUARDED_COMMENT_OPERATION,
    GUARDED_UPDATE_OPERATION,
    PLANE_TOKEN_HEADER,
    PRIORITY_CREATE_OPERATION,
    PRIORITY_UPDATE_OPERATION,
    TICKET_WRITE_HEADER,
    TICKET_WRITE_PATH,
    TicketCreateRequest,
    TicketWriteError,
)
from omnigent.planes.guards import CONVERSATION_READS, guard_store
from omnigent.planes.handlers import SharedTokenAuth, create_project_plane_app
from omnigent.planes.http_client import HttpTicketWrites
from omnigent.planes.listeners import install_forwarding
from omnigent.planes.supervisor import ChildTransport
from omnigent.planes.ticket_writes import (
    TicketWriteFailure,
    TicketWriteNotSent,
    dispatch_ticket_write,
    ticket_write_actor,
)
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    UnifiedAuthProvider,
)
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.permissions import session_owner_id
from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
from omnigent.server.sharing_settings import PublicSharingMaxLevel
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.factory.test_notifications import OWNER, _Board

TOKEN = "ticket-plane-token"
MEMBER = "member@example.com"


def _opening_item(
    store: Any, session_id: str, author: str, role: Literal["user", "assistant"] = "user"
) -> str:
    message = NewConversationItem(
        type="message",
        response_id="turn",
        created_by=author,
        data=MessageData(role=role, content=[], agent="agent" if role == "assistant" else None),
    )
    return store.append(session_id, [message])[0].id


@pytest.fixture
def plane(db_uri: str) -> Iterator[Any]:
    permissions = SqlAlchemyPermissionStore(db_uri)
    board = _Board(
        db_uri,
        session_owner=partial(session_owner_id, SqlAlchemyConversationStore(db_uri), permissions),
        permission_store=permissions,
        ticket_numbers_ready=lambda: False,
    )
    project = board.project()
    source = board.conversations.get_conversation(board.lead(project))
    permissions.grant(OWNER, source.id, LEVEL_OWNER)
    board.factory._sessions = guard_store(
        board.conversations, name="conversation", plane="project", reads=CONVERSATION_READS
    )
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.state.base_path = ""
    app.state.factory = board.factory
    app.state.feature_flags = board.flags
    app.state.factory_push = board.worker
    app.state.public_sharing_max_level = lambda: PublicSharingMaxLevel.EDIT
    install_forwarding(app, "project", ChildTransport(TOKEN, "unused", "unused", 0, None))
    responses = []

    async def tracked_app(scope: Any, receive: Any, send: Any) -> None:
        async def sent(message: Any) -> None:
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                responses.append(True)

        await app(scope, receive, sent)

    fixture = SimpleNamespace(
        board=board,
        permissions=permissions,
        project=project,
        source=source,
        app=app,
        transport=httpx.ASGITransport(app=tracked_app),
        responses=responses,
        wire={
            "workspace_id": current_workspace_id(),
            "project_id": project.id,
            "actor": ticket_write_actor(source, OWNER).model_dump(),
            "title": "Investigate",
        },
    )
    try:
        yield fixture
    finally:
        board.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token,claims,status",
    [
        ("user", None, 401),
        ("user", "valid", 401),
        ("agent", None, 401),
        ("agent", "valid", 401),
        ("plane", None, 422),
        ("plane", "valid", 200),
        ("plane", "edit", 403),
        ("plane", "read", 403),
        ("plane", "admin", 200),
        ("plane", "project-edit", 200),
        ("plane", "public-edit", 403),
        ("plane", "no-grant", 403),
        ("plane", "intake-route", 403),
        ("plane", "intake-legacy", 403),
        ("plane", "intake-mcp-no-grant", 403),
        ("plane", "ancestry-depth", 403),
        ("plane", "ancestry-cycle", 403),
        ("plane", "publication-failure", 200),
        ("plane", "agent_identity_id", 403),
        ("plane", "workspace", 404),
        ("plane", "factory-off", 503),
        ("plane", "inactive-project", 404),
    ]
    + [
        ("plane", f"{operation}:{proof}", 403)
        for operation in (
            "create",
            "update",
            "comment",
            "intake",
            GUARDED_UPDATE_OPERATION,
            GUARDED_COMMENT_OPERATION,
        )
        for proof in ("none", "missing", "author", "session", "workspace", "assistant")
    ],
)
async def test_service_token_and_stored_actor(
    plane: Any, token: str, claims: str | None, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    plane.board.factory.ticket_writes_enabled = True
    headers = {
        "user": {"Authorization": "Bearer user-token", "X-Forwarded-Email": OWNER},
        "agent": {"X-Omnigent-Runner-Tunnel-Token": "agent-token"},
        "plane": {PLANE_TOKEN_HEADER: TOKEN},
    }[token]
    wire = {**plane.wire, "actor": dict(plane.wire["actor"])}
    publication_after_response = []
    project_reads = []
    statements: list[str] = []
    operation = "create"
    invalid_proof = claims is not None and ":" in claims
    if claims is None:
        wire.pop("actor")
    elif claims in {
        "edit",
        "read",
        "admin",
        "project-edit",
        "public-edit",
        "no-grant",
        "intake-route",
        "intake-legacy",
        "intake-mcp-no-grant",
    }:
        wire["actor"]["user_id"] = MEMBER
        if claims in {"edit", "read", "intake-route", "intake-legacy"}:
            plane.permissions.grant(
                MEMBER, plane.source.id, LEVEL_READ if claims == "read" else LEVEL_EDIT
            )
        elif claims == "admin":
            plane.permissions.ensure_user(MEMBER, is_admin=True)
        elif claims == "project-edit":
            plane.board.factory.grant_project(plane.project, MEMBER, LEVEL_EDIT, actor=OWNER)
            wire["ticket_id"] = plane.board.ticket(plane.project)

            def publication_gate() -> bool:
                project_reads.append(sum("FROM projects" in sql for sql in statements))
                return plane.board.factory.background_enabled()

            plane.app.state.factory_push = FactoryNotifications(
                plane.board.factory, plane.board.sent, background_enabled=publication_gate
            )
        elif claims == "public-edit":
            plane.permissions.grant(RESERVED_USER_PUBLIC, plane.source.id, LEVEL_EDIT)
        if claims.startswith("intake-"):
            wire.update(source_project_id=plane.project.id, project_id=plane.board.project().id)
            if claims != "intake-legacy":
                wire["ingress"] = "mcp" if claims == "intake-mcp-no-grant" else "route"
    elif claims in {"ancestry-depth", "ancestry-cycle"}:
        source = plane.source
        for _ in range(_ROLE_LINEAGE_MAX if claims == "ancestry-depth" else 1):
            source = plane.board.conversations.create_conversation(
                project_id=plane.project.id, parent_conversation_id=source.id
            )
        if claims == "ancestry-cycle":
            with plane.board.conversations._conv_engine.begin() as connection:
                connection.execute(
                    sa.update(SqlConversation)
                    .where(
                        SqlConversation.workspace_id == current_workspace_id(),
                        SqlConversation.id == plane.source.id,
                    )
                    .values(parent_conversation_id=source.id)
                )
        plane.permissions.grant(MEMBER, plane.source.id, LEVEL_EDIT)
        wire.update(
            actor=ticket_write_actor(source, MEMBER).model_dump(),
            ticket_id=plane.board.ticket(plane.project),
            text="Refused comment",
        )
    elif claims == "agent_identity_id":
        wire["actor"][claims] = "f" * 32
    elif claims == "publication-failure":

        def fail_publication() -> bool:
            publication_after_response.append(bool(plane.responses))
            raise RuntimeError("Publication unavailable")

        plane.app.state.factory_push = FactoryNotifications(
            plane.board.factory, plane.board.sent, background_enabled=fail_publication
        )
    elif claims == "workspace":
        wire["workspace_id"] += 1
    elif claims == "factory-off":
        plane.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    elif claims == "inactive-project":
        plane.board.factory.settings.update(
            plane.project.id, actor_user_id=OWNER, changes={"enabled": False}
        )
    elif claims is not None and ":" in claims:
        operation, proof = claims.split(":")
        wire["actor"]["user_id"] = MEMBER
        plane.permissions.grant(MEMBER, plane.source.id, LEVEL_EDIT)
        if operation in {"update", "comment", GUARDED_UPDATE_OPERATION, GUARDED_COMMENT_OPERATION}:
            wire.update(ticket_id=plane.board.ticket(plane.project), text="Refused")
        if operation in {GUARDED_UPDATE_OPERATION, GUARDED_COMMENT_OPERATION}:
            wire["expected_last_position"] = 0
        if operation == "intake":
            target = plane.board.project()
            plane.board.factory.settings.update(
                target.id, actor_user_id=OWNER, changes={"board_readers": [plane.project.id]}
            )
            plane.permissions.grant(OWNER, plane.board.lead(target), LEVEL_OWNER)
            wire.update(project_id=target.id, source_project_id=plane.project.id, ingress="mcp")
        with workspace_scope(current_workspace_id() + int(proof == "workspace")):
            source_id = (
                plane.board.conversations.create_conversation(
                    conversation_id=plane.source.id if proof == "workspace" else None
                ).id
                if proof in {"session", "workspace"}
                else plane.source.id
            )
            item_id = _opening_item(
                plane.board.conversations,
                source_id,
                OWNER if proof == "author" else MEMBER,
                "assistant" if proof == "assistant" else "user",
            )
        if proof != "none":
            wire["opener_item_id"] = "f" * 32 if proof == "missing" else item_id
    if not invalid_proof and wire.get("actor", {}).get("user_id") == MEMBER:
        wire["opener_item_id"] = _opening_item(
            plane.board.conversations, wire["actor"]["session_id"], MEMBER
        )
    async with httpx.AsyncClient(transport=plane.transport, base_url="http://plane") as client:
        with recorded_statements(plane.board.db_uri, own_work_only=True) as statements:
            if claims and claims.startswith("intake-"):
                operation = "intake"
            elif claims and claims.startswith("ancestry-"):
                operation = "comment"
            elif claims == "project-edit":
                operation = "update"
            response = await client.post(
                TICKET_WRITE_PATH + "/" + operation, json=wire, headers=headers
            )
        assert response.status_code == status, response.text
        if invalid_proof:
            assert response.json()["code"] == "refused"
            assert not any(is_write_statement(sql) for sql in statements)
            assert sum("FROM conversation_items" in sql for sql in statements) == int(
                bool(wire.get("opener_item_id"))
            )
            return
        if claims == "project-edit":
            assert project_reads == [1]
        if status in {401, 422, 503}:
            assert statements == []
        if claims == "inactive-project":
            assert not any(
                "conversation" in query or "session_permissions" in query for query in statements
            )
        if token == "plane" and claims == "valid":
            internal = plane.app.user_middleware[0].kwargs["internal_app"]
            assert {route.path for route in internal.routes} == {
                TICKET_WRITE_PATH + "/" + op
                for op in (
                    "create",
                    "update",
                    "comment",
                    "intake",
                    PRIORITY_CREATE_OPERATION,
                    PRIORITY_UPDATE_OPERATION,
                    GUARDED_UPDATE_OPERATION,
                    GUARDED_COMMENT_OPERATION,
                )
            }
            for route in internal.routes:
                assert route.methods == {"POST"}
                assert (await client.post(route.path, json={})).status_code == 401
            assert (await client.post(TICKET_WRITE_PATH + "/missing", json={})).status_code == 401
            for path in (
                "/internal/missing",
                "/internal/v1/projects/example/session-events",
                TICKET_WRITE_PATH + "-other/create",
            ):
                assert (await client.post(path, json={})).status_code == 404
                assert (await client.post(path, json={}, headers=headers)).status_code == 404
    tickets = plane.board.factory.tickets.list_tickets(plane.project.id).items
    ancestry = claims is not None and claims.startswith("ancestry-")
    assert len(tickets) == int(status == 200 or ancestry)
    if status == 200:
        assert "number" in response.json() and response.json()["number"] is None
        assert response.json()["id"] == tickets[0].id
        events = plane.board.factory.tickets.list_events(plane.project.id, tickets[0].id).items
        assert [event.kind for event in events] == (
            ["created", "updated"] if claims == "project-edit" else ["created"]
        )
        event = events[-1]
        if claims == "publication-failure":
            assert publication_after_response == [False]
            assert "Could not push a project-plane ticket write" in caplog.text
        else:
            assert event.notification_state != NOTIFICATION_PENDING
        credited = MEMBER if claims in {"edit", "admin", "project-edit", "public-edit"} else OWNER
        assert event.actor.user_id == credited
        assert tickets[0].requested_by == (OWNER if claims == "project-edit" else credited)
    elif status == 403:
        assert response.json()["code"] == "refused"
        if claims and claims.startswith("intake-"):
            assert response.json()["message"] == (
                "The session user has changed"
                if claims == "intake-mcp-no-grant"
                else "Session is not owned or available"
            )
            assert plane.board.factory.tickets.list_tickets(wire["project_id"]).items == []
        if ancestry:
            assert sum("FROM conversations" in sql for sql in statements) <= _ROLE_LINEAGE_MAX
            events = plane.board.factory.tickets.list_events(plane.project.id, wire["ticket_id"])
            assert [event.kind for event in events.items] == ["created"]
    elif status == 404:
        assert response.json()["code"] == "resource_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("with_token", [False, True])
async def test_disabled_ticket_namespace_is_missing(plane: Any, with_token: bool) -> None:
    enabled = [False]
    plane.board.factory.ticket_writes_enabled = lambda: enabled[0]
    headers = {PLANE_TOKEN_HEADER: TOKEN} if with_token else {}
    methods = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT")
    paths = (
        "",
        "/create",
        "/update",
        "/comment",
        "/intake",
        "/missing/nested",
        f"/{GUARDED_UPDATE_OPERATION}",
        f"/{GUARDED_COMMENT_OPERATION}",
    )
    async with httpx.AsyncClient(transport=plane.transport, base_url="http://plane") as client:
        for active in (False, True, False):
            enabled[0] = active
            cases = [("POST", "/create")] if active else product(methods, paths)
            with recorded_statements(plane.board.db_uri) as statements:
                for method, path in cases:
                    response = await client.request(
                        method, TICKET_WRITE_PATH + path, content=b"{", headers=headers
                    )
                    assert response.status_code == (
                        (422 if with_token else 401) if active else 404
                    )
                    assert TICKET_WRITE_HEADER not in response.headers
                    if not active:
                        assert response.content == b""
                assert statements == []
    assert plane.board.factory.tickets.list_tickets(plane.project.id).items == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,code",
    [
        *[
            (kind, kind)
            for kind in ("ConnectError", "ConnectTimeout", "PoolTimeout", "404", "405", "501")
        ],
        ("receiver-off", "404"),
        *[(kind, "503_no_route") for kind in ("no route", "no healthy upstream", "envoy")],
        *[
            (kind, None)
            for kind in (
                "timeout",
                "reset",
                "cancel",
                "handler-500",
                "unmarked-422",
                "bare-503",
                "marked-404",
            )
        ],
    ],
)
async def test_single_dispatch_and_safe_fallback(
    plane: Any,
    failure: str,
    code: str | None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
    monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
    attempts = []

    async def network(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if failure == "receiver-off":
            plane.board.factory.ticket_writes_enabled = False
        if failure in {"ConnectError", "ConnectTimeout", "PoolTimeout"}:
            raise getattr(httpx, failure)("Before send", request=request)
        if failure == "404":
            old = create_project_plane_app(plane.app, auth=SharedTokenAuth(TOKEN))
            return await httpx.ASGITransport(app=old).handle_async_request(request)
        if failure == "bare-503":
            return httpx.Response(503, json={"error": "upstream request failed"})
        if failure == "unmarked-422":
            request = httpx.Request(
                "POST", request.url, headers=request.headers, json={"actor": {}}
            )
            return await plane.transport.handle_async_request(request)
        if failure in {"405", "501", "no route", "no healthy upstream", "envoy"}:
            return httpx.Response(
                int(failure) if failure.isdecimal() else 503,
                text=failure,
                headers={"x-envoy-response-flags": "UH"} if failure == "envoy" else {},
            )
        if failure == "marked-404":
            request = httpx.Request(
                "POST",
                request.url,
                headers=request.headers,
                json={**json.loads(request.content), "project_id": "e" * 32},
            )
        response = await plane.transport.handle_async_request(request)
        lost_reply = {
            "timeout": httpx.ReadTimeout,
            "reset": httpx.ReadError,
            "cancel": asyncio.CancelledError,
        }
        if failure in lost_reply:
            raise lost_reply[failure]("Reply lost after commit")
        if failure.startswith("handler-"):
            return httpx.Response(
                int(failure.rsplit("-", 1)[1]),
                headers={TICKET_WRITE_HEADER: "1"},
                json={"code": "outcome_unknown", "message": "Ticket write failed"},
            )
        return response

    factory = plane.board.factory
    factory.ticket_writes_enabled = True
    try:
        async with HttpTicketWrites(
            token=TOKEN,
            transport=httpx.MockTransport(network),
        ) as writer:
            factory.ticket_writes = writer

            async def prepare() -> TicketCreateRequest:
                return TicketCreateRequest(**plane.wire)

            caller = FactoryTools(factory)._caller(plane.source, {"run_as": OWNER})
            try:
                result = await dispatch_ticket_write(factory, prepare)
                if result is None:
                    result = await to_thread_joined(
                        ticket_actions.create_ticket, factory, caller, title=plane.wire["title"]
                    )
            except TicketWriteFailure as exc:
                result = exc.error
            except asyncio.CancelledError:
                assert failure == "cancel"
                result = None
        assert len(attempts) == 1
        tickets = factory.tickets.list_tickets(plane.project.id).items
        committed = failure in {"timeout", "reset", "cancel", "handler-500"}
        assert len(tickets) == int(code is not None or committed)
        assert (result is None) is (failure == "cancel")
        assert isinstance(result, TicketWriteError) is (code is None and failure != "cancel"), (
            result
        )
        if isinstance(result, TicketWriteError):
            expected = {"marked-404": "resource_not_found", "unmarked-422": "invalid"}
            assert result.code == expected.get(failure, "outcome_unknown")
            if result.code == "outcome_unknown":
                assert "re-read the ticket before retrying" in result.message
            elif failure == "unmarked-422":
                assert "re-read" not in result.message
        data = reader.get_metrics_data()
        assert caplog.text.count("Ticket write fallback") == int(code is not None)
        if code is None:
            assert data is None
        else:
            [metric] = data.resource_metrics[0].scope_metrics[0].metrics
            [point] = metric.data.data_points
            assert metric.name == "omnigent.planes.ticket_writes.fallback"
            assert point.value == 1 and point.attributes == {"op": "create", "code_class": code}
            assert f"code={code}" in caplog.text
    finally:
        provider.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["absent", "local", "remote", "missing"])
async def test_live_gate_preserves_local_actions(plane: Any, mode: str) -> None:
    """Guard local, remote and fallback writes preserving content, priority and receipts."""
    factory = plane.board.factory
    assert factory.ticket_writes_enabled is False
    factory.grant_project(plane.project, MEMBER, LEVEL_EDIT, actor=OWNER)
    plane.board.conversations.set_labels(plane.source.id, {_TURN_ACTOR_LABEL: OWNER})
    plane.source = plane.board.conversations.get_conversation(plane.source.id)
    target = plane.board.project()
    factory.settings.update(
        target.id, actor_user_id=OWNER, changes={"board_readers": [plane.project.id]}
    )
    target_lead = plane.board.lead(target)
    plane.permissions.grant(OWNER, target_lead, LEVEL_OWNER)
    factory.grant_project(target, MEMBER, LEVEL_EDIT, actor=OWNER)
    opening_id = _opening_item(plane.board.conversations, plane.source.id, MEMBER)
    session_app = FastAPI()
    session_app.state.factory_push = plane.board.worker if mode == "local" else None
    attempts, allocations, intake_project_reads, enabled = [], [], [], [False]
    ask_receipts = []

    async def network(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        if mode == "missing":
            old = create_project_plane_app(plane.app, auth=SharedTokenAuth(TOKEN))
            return await httpx.ASGITransport(app=old).handle_async_request(request)
        with recorded_statements(plane.board.db_uri, own_work_only=True) as statements:
            response = await plane.transport.handle_async_request(request)
        if request.url.path.endswith("/intake") and response.status_code == 200:
            # Two core reads, two transaction locks, the publication gate lookup, and the
            # project grant's read for the caller's access.
            intake_project_reads.append(sum("FROM projects" in sql for sql in statements))
        return response

    def transport() -> httpx.AsyncBaseTransport:
        allocations.append(True)
        return httpx.MockTransport(network)

    async with HttpTicketWrites(token=TOKEN, transport=transport) as writer:
        factory.ticket_writes = writer if mode in {"remote", "missing"} else None
        factory.ticket_writes_enabled = lambda: enabled[0]

        async def tool(name: str, user: str = OWNER, **arguments: Any) -> Any:
            result = await FactoryTools(factory).call(
                plane.source,
                name,
                arguments,
                {"run_as": user, OPENER_PROOF_ACTOR_KEY: MEMBER},
                request=Request(
                    {
                        "type": "http",
                        "app": session_app,
                        "headers": [(b"x-omnigent-turn-item-id", opening_id.encode())],
                    }
                ),
            )
            assert not result["isError"], result
            return json.loads(result["result"]["output"])

        if mode == "absent":
            enabled[0] = True
            await tool("ticket_create", title="Local")
            assert attempts == allocations == []
            assert len(factory.tickets.list_tickets(plane.project.id).items) == 1
            return
        for active in (False, True, False):
            enabled[0] = active
            before = len(attempts)

            ticket = await tool("ticket_create", title="調査 <b>text</b>")
            for name, arguments in [
                (
                    "ticket_update",
                    {"ticket_id": ticket["id"], "description": "Δ" * 3000, "priority": 1},
                ),
                ("ticket_comment", {"ticket_id": ticket["id"], "text": "Δ <em>findings</em>"}),
                ("project_ticket_file", {"project_id": target.id, "title": "Follow up"}),
            ]:
                with recorded_statements(plane.board.db_uri) as statements:
                    await tool(
                        name, user=MEMBER if name == "project_ticket_file" else OWNER, **arguments
                    )
                if (
                    name == "project_ticket_file"
                    and mode != "local"
                    and (not active or mode == "missing")
                ):
                    assert tuple(
                        sum(f"FROM {table}" in sql for sql in statements)
                        for table in ("projects", "conversations")
                    ) == ((4, 5) if active else (8, 5))
            for attribution, expected in (("source_owner", OWNER), ("caller", MEMBER)):
                follow_up = await tool(
                    "ticket_create",
                    user=MEMBER,
                    title="Follow-up",
                    source_ticket_id=ticket["id"],
                    follow_up_for=attribution,
                )
                saved = ticket_actions.get_ticket(
                    factory, plane.board.person(plane.project), follow_up["id"]
                )
                assert saved["related_ids"] == [ticket["id"]]
                assert saved["requested_by"] == saved["owner_id"] == expected
                [creation, *_] = factory.tickets.list_events(
                    plane.project.id, follow_up["id"]
                ).items
                assert creation.actor.user_id == MEMBER
            asked = await tool("ticket_create", title="Asked")
            ask_receipts.append(
                await tool(
                    "ticket_update",
                    ticket_id=asked["id"],
                    add_labels=[{"key": "needs-human"}],
                    comment=f"@{OWNER} Which branch should ship?",
                )
            )
            assert len(attempts) - before == (8 if active and mode != "local" else 0)
            if not active and before == 0:
                assert allocations == []
            events = factory.tickets.list_events(plane.project.id, ticket["id"]).items
            stored = factory.tickets.get_ticket(plane.project.id, ticket["id"])
            assert stored.description == "Δ" * 3000 and stored.title == "調査 <b>text</b>"
            assert stored.priority == 1
            assert events[1].payload["changes"]["priority"] == {"before": 0, "after": 1}
            assert [event.kind for event in events] == ["created", "updated", "comment"]
            assert all(
                event.actor == EventActor(user_id=OWNER, session_id=plane.source.id)
                for event in events
            )
    assert len(factory.tickets.list_tickets(plane.project.id).items) == 12
    # Local (gate off) and remote (gate on) update receipts carry the same open ask.
    assert all(
        set(receipt) == {"id", "number", "title", "stage_id", "labels", "last_position", "ask"}
        and receipt["ask"] is not None
        for receipt in ask_receipts
    )
    comparable = [
        {key: value for key, value in receipt.items() if key not in {"id", "number"}}
        for receipt in ask_receipts
    ]
    assert comparable == [comparable[0]] * 3, comparable
    filed = factory.tickets.list_tickets(target.id).items
    assert len(filed) == 3
    for saved in filed:
        assert saved.requested_by == MEMBER
        [event] = factory.tickets.list_events(target.id, saved.id).items
        assert event.actor == EventActor(user_id=MEMBER)
    expected_wakes = 3 if mode == "local" else int(mode == "remote")
    assert plane.board.sent.to() == [target_lead] * expected_wakes
    assert intake_project_reads == ([6] if mode == "remote" else [])


@pytest.mark.asyncio
async def test_older_receiver_never_drops_priority(plane: Any) -> None:
    """Priority writes to a receiver that predates priority apply once, locally, in full."""
    factory = plane.board.factory
    opening_id = _opening_item(plane.board.conversations, plane.source.id, MEMBER)
    session_app = FastAPI()
    session_app.state.factory_push = None
    paths = []

    async def older_receiver(request: httpx.Request) -> httpx.Response:
        # It has no priority routes and its request models ignore the priority field.
        paths.append(request.url.path.removeprefix(TICKET_WRITE_PATH))
        if request.url.path.endswith("-with-priority"):
            return httpx.Response(404, json={"detail": "Not Found"})
        body = {k: v for k, v in json.loads(request.content).items() if k != "priority"}
        stripped = httpx.Request("POST", request.url, headers=request.headers, json=body)
        return await plane.transport.handle_async_request(stripped)

    async with HttpTicketWrites(
        token=TOKEN, transport=httpx.MockTransport(older_receiver)
    ) as writer:
        factory.ticket_writes = writer
        factory.ticket_writes_enabled = True

        async def tool(name: str, **arguments: Any) -> Any:
            result = await FactoryTools(factory).call(
                plane.source,
                name,
                arguments,
                {"run_as": OWNER, OPENER_PROOF_ACTOR_KEY: MEMBER},
                request=Request(
                    {
                        "type": "http",
                        "app": session_app,
                        "headers": [(b"x-omnigent-turn-item-id", opening_id.encode())],
                    }
                ),
            )
            assert not result["isError"], result
            return json.loads(result["result"]["output"])

        ticket = await tool("ticket_create", title="Urgent", priority=1)
        steps: list[tuple[dict[str, Any], tuple[str, int]]] = [
            ({"priority": 3}, ("Urgent", 3)),
            ({"title": "Medium", "priority": 3}, ("Medium", 3)),
            ({"title": "Low", "priority": 4}, ("Low", 4)),
            ({"priority": 0}, ("Low", 0)),
        ]
        for changes, expected in steps:
            await tool("ticket_update", ticket_id=ticket["id"], **changes)
            stored = factory.tickets.get_ticket(plane.project.id, ticket["id"])
            assert (stored.title, stored.priority) == expected

    assert paths == [
        f"/{PRIORITY_CREATE_OPERATION}",
        *[f"/{PRIORITY_UPDATE_OPERATION}"] * 4,
    ]
    [saved] = factory.tickets.list_tickets(plane.project.id).items
    assert saved.id == ticket["id"]
    events = factory.tickets.list_events(plane.project.id, ticket["id"]).items
    assert [event.kind for event in events] == ["created", *["updated"] * 4]
    assert [event.payload["changes"] for event in events[1:]] == [
        {"priority": {"before": 1, "after": 3}},
        {"title": "Medium"},
        {"title": "Low", "priority": {"before": 3, "after": 4}},
        {"priority": {"before": 4, "after": 0}},
    ]


@pytest.mark.asyncio
async def test_first_writes_build_one_client_off_event_loop(
    plane: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The production factory shape: a Unix-socket transport whose SSL setup reads CA files.
    loop_thread = threading.get_ident()
    verify_threads, builds = [], []
    load_verify_locations = ssl.SSLContext.load_verify_locations

    def recording_load(context: ssl.SSLContext, *args: Any, **kwargs: Any) -> None:
        verify_threads.append(threading.get_ident())
        return load_verify_locations(context, *args, **kwargs)

    def transport() -> httpx.AsyncBaseTransport:
        builds.append(True)
        return httpx.AsyncHTTPTransport(uds=str(tmp_path / "project.sock"))

    monkeypatch.setattr(ssl.SSLContext, "load_verify_locations", recording_load)
    request = TicketCreateRequest(**plane.wire)
    async with HttpTicketWrites(token=TOKEN, transport=transport) as writer:
        results = await asyncio.gather(
            writer.create(request), writer.create(request), return_exceptions=True
        )
    # No socket is listening, so both writes fall back locally without sending.
    assert all(isinstance(result, TicketWriteNotSent) for result in results), results
    assert len(builds) == 1
    assert verify_threads and loop_thread not in verify_threads


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["local", "remote", "fallback", "slow-push"])
async def test_stale_forwarded_cap_off_preserves_update(
    plane: Any, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    factory = plane.board.factory
    plane.app.state.factory_forwarded_caps_enabled = lambda: False
    ticket_id = plane.board.ticket(plane.project)
    plane.board.conversations.set_labels(
        plane.source.id, {FORWARDED_INPUT_CAP_LABEL: json.dumps({"a" * 32: LEVEL_READ})}
    )
    source = plane.board.conversations.get_conversation(plane.source.id)
    attempts = []

    async def network(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if mode == "fallback":
            raise httpx.ConnectError("Before send", request=request)
        return await plane.transport.handle_async_request(request)

    async with HttpTicketWrites(token=TOKEN, transport=httpx.MockTransport(network)) as writer:
        factory.ticket_writes = writer
        factory.ticket_writes_enabled = mode != "local"
        # The plane pushes the write before it responds; a held push lock keeps that push
        # waiting until its own cap ends it, and the client's deadline must outlast it.
        held = plane.board.worker._push_lock if mode == "slow-push" else contextlib.nullcontext()
        async with held:
            with recorded_statements(plane.board.db_uri, own_work_only=True) as statements:
                result = await FactoryTools(factory).call(
                    source,
                    "ticket_update",
                    {"ticket_id": ticket_id, "title": "Updated"},
                    {"run_as": OWNER},
                    request=Request({"type": "http", "app": plane.app}),
                )
    assert not result["isError"], result
    assert len(attempts) == int(mode != "local")
    assert sum("FROM projects" in sql for sql in statements) == (3 if mode == "remote" else 2)
    [saved] = factory.tickets.list_tickets(plane.project.id).items
    assert saved.id == ticket_id and saved.title == "Updated"
    events = factory.tickets.list_events(plane.project.id, ticket_id).items
    assert [event.kind for event in events] == ["created", "updated"]
    # One push ran, for the plane's write, and the push cap ended it.
    assert caplog.text.count("Ticket activity push timed out") == int(mode == "slow-push")


@pytest.mark.asyncio
async def test_intake_forwarded_cap_uses_project_owner(plane: Any) -> None:
    factory = plane.board.factory
    factory.ticket_writes_enabled = True
    plane.board.flag_off.add(MEMBER)
    plane.permissions.revoke(OWNER, plane.source.id)
    plane.permissions.grant(MEMBER, plane.source.id, LEVEL_OWNER)
    plane.board.conversations.set_runner_id(plane.source.id, "source-runner")
    plane.board.conversations.set_labels(
        plane.source.id, {FORWARDED_INPUT_CAP_LABEL: json.dumps({"a" * 32: LEVEL_READ})}
    )
    target = plane.board.project()
    factory.settings.update(
        target.id, actor_user_id=OWNER, changes={"board_readers": [plane.project.id]}
    )
    plane.app.state.factory_forwarded_caps_enabled = lambda: True
    plane.app.state.runner_tunnel_tokens = None
    local_app = FastAPI()
    local_app.state = plane.app.state
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    access = FactoryAccess(auth, plane.board.conversations, plane.permissions)
    local_app.include_router(create_intake_router(access))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=local_app), base_url="http://local"
    ) as client:
        with pytest.raises(OmnigentError) as local:
            await client.post(
                f"/projects/{target.id}/tickets/intake",
                json={"title": "Intake"},
                headers={
                    "X-Forwarded-Email": MEMBER,
                    ORCHESTRATION_SOURCE_HEADER: plane.source.id,
                },
            )
    wire = {
        **plane.wire,
        "project_id": target.id,
        "source_project_id": plane.project.id,
        "actor": {**plane.wire["actor"], "user_id": MEMBER},
    }
    async with httpx.AsyncClient(transport=plane.transport, base_url="http://plane") as client:
        with recorded_statements(plane.board.db_uri) as statements:
            remote = await client.post(
                TICKET_WRITE_PATH + "/intake", json=wire, headers={PLANE_TOKEN_HEADER: TOKEN}
            )
    assert remote.status_code == local.value.http_status == 403
    assert (
        remote.json()["message"]
        == local.value.message
        == "Capped turns cannot file cross-project requests"
    )
    assert sum("FROM projects" in sql for sql in statements) == 2
    assert factory.tickets.list_tickets(target.id).items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["current", "old", "wrapper"])
async def test_guarded_tool_writes_across_plane_versions(plane: Any, mode: str) -> None:
    """Guards against older planes silently discarding a tool's position precondition."""
    factory = plane.board.factory
    opening_id = _opening_item(plane.board.conversations, plane.source.id, MEMBER)
    session_app = FastAPI()
    session_app.state.factory_push = None
    paths = []
    bodies = []

    async def receiver(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        bodies.append(json.loads(request.content))
        if mode == "old" and request.url.path.endswith("-guarded"):
            return httpx.Response(404)
        return await plane.transport.handle_async_request(request)

    async with HttpTicketWrites(token=TOKEN, transport=httpx.MockTransport(receiver)) as writer:

        class WriterWrapper:
            supports_expected_last_position = True

            def __getattr__(self, name: str) -> Any:
                return getattr(writer, name)

        factory.ticket_writes = WriterWrapper() if mode == "wrapper" else writer
        factory.ticket_writes_enabled = True

        async def tool(name: str, **arguments: Any) -> Any:
            return await FactoryTools(factory).call(
                plane.source,
                name,
                arguments,
                {"run_as": OWNER, OPENER_PROOF_ACTOR_KEY: MEMBER},
                request=Request(
                    {
                        "type": "http",
                        "app": session_app,
                        "headers": [(b"x-omnigent-turn-item-id", opening_id.encode())],
                    }
                ),
            )

        created = await tool("ticket_create", title="Guarded")
        assert not created["isError"], created
        ticket = json.loads(created["result"]["output"])
        current = await tool(
            "ticket_update",
            ticket_id=ticket["id"],
            title="Changed",
            priority=2,
            expected_last_position=ticket["last_position"],
        )
        assert not current["isError"], current
        changed = json.loads(current["result"]["output"])
        posted = await tool(
            "ticket_comment",
            ticket_id=ticket["id"],
            text="Current",
            expected_last_position=changed["last_position"],
        )
        assert not posted["isError"], posted
        events = factory.tickets.list_events(plane.project.id, ticket["id"]).items
        for name, fields in (
            ("ticket_update", {"title": "Stale", "priority": 4}),
            ("ticket_comment", {"text": "Stale"}),
        ):
            result = await tool(name, ticket_id=ticket["id"], expected_last_position=0, **fields)
            assert result["isError"], result
        assert factory.tickets.list_events(plane.project.id, ticket["id"]).items == events
        stored = factory.tickets.get_ticket(plane.project.id, ticket["id"])
        assert (stored.title, stored.priority) == ("Changed", 2)
    assert bodies[1]["priority"] == 2
    assert bodies[1]["expected_last_position"] == ticket["last_position"]
    assert bodies[3]["priority"] == 4 and bodies[3]["expected_last_position"] == 0
    assert [path.rsplit("/", 1)[-1] for path in paths] == [
        "create",
        "update-guarded",
        "comment-guarded",
        "update-guarded",
        "comment-guarded",
    ]


@pytest.mark.asyncio
async def test_custom_writer_cannot_drop_position_guard(plane: Any) -> None:
    """Guards against a custom writer that predates position preconditions."""
    from omnigent.planes.api import TicketUpdateRequest

    class OldWriter:
        async def update(self, request: Any) -> Any:
            raise AssertionError("An unsupported writer must not receive a guarded write")

    plane.board.factory.ticket_writes = OldWriter()
    plane.board.factory.ticket_writes_enabled = True

    async def prepare() -> TicketUpdateRequest:
        return TicketUpdateRequest(
            workspace_id=current_workspace_id(),
            project_id=plane.project.id,
            actor=ticket_write_actor(plane.source, OWNER),
            ticket_id="a" * 32,
            expected_last_position=0,
        )

    with pytest.raises(OmnigentError, match="Guarded ticket writes are unavailable"):
        await dispatch_ticket_write(plane.board.factory, prepare)
