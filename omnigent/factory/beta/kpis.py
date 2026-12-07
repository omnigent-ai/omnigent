"""KPI definitions with append-only revisions and a rebuildable stage move cache."""

import asyncio
import json
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from omnigent.db.account_authority import current_account_user
from omnigent.db.beta_factory_models import BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.kpi_models import SetProjectKpis, parse_revision
from omnigent.factory.beta.routes import BetaCaller, BetaGate, _refusal
from omnigent.factory.beta.store import (
    PAGE_MAX,
    BetaKpiDefinitionsUnreadableError,
    BetaStoreError,
    BetaUnreadableDocumentError,
    BetaValueTooLargeError,
)
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.server.auth import LEVEL_MANAGE

if TYPE_CHECKING:
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime


class KpiSizeError(BetaStoreError):
    """KPI definitions exceed the stored payload limit."""


def _head_key(runtime: "FactoryRuntime", project: str, identity_id: str | None) -> str:
    if identity_id is None:
        return "project"
    if not isinstance(identity_id, str):
        raise BetaStoreError("identity_id must be a string")
    identity = runtime.identities.get_identity(project, identity_id)
    if identity is None:
        raise BetaStoreError("Identity not found")
    return identity.id


def _head_revision(runtime: "FactoryRuntime", project: str, head: str) -> int | None:
    """Return zero for no head and None for a present head this server cannot read."""
    try:
        doc = runtime.beta.get_doc(project, "kpi_head", head, require_readable=True)
    except BetaUnreadableDocumentError:
        return None
    if doc is None:
        return 0
    revision = doc.payload.get("revision")
    if (
        type(doc.payload.get("v")) is not int
        or doc.payload["v"] != 1
        or type(revision) is not int
        or not 1 <= revision < 10**18
    ):
        return None
    return revision


def current(
    runtime: "FactoryRuntime", project: str, *, identity_id: str | None = None
) -> dict[str, Any]:
    """Read current definitions, marking unreadable content at its real revision."""
    head = _head_key(runtime, project, identity_id)
    revision = _head_revision(runtime, project, head)
    if revision is None:
        return {
            "revision": None,
            "kpis": [],
            "readable": False,
            "unreadable_reason": "unsupported_head",
        }
    if revision == 0:
        return {"revision": 0, "kpis": []}
    kind, key = (
        ("kpi_rev", str(revision)) if head == "project" else ("role_kpi_rev", f"{head}:{revision}")
    )
    saved = runtime.beta.get_doc(project, kind, key)
    parsed = parse_revision(saved.payload if saved is not None else None, revision)
    if parsed is None:
        return {"revision": revision, "kpis": [], "readable": False}
    return parsed


def save(
    runtime: "FactoryRuntime",
    project: str,
    body: SetProjectKpis,
    *,
    identity_id: str | None = None,
    user_id: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Save validated definitions after the route or tool checked write permission."""
    head = _head_key(runtime, project, identity_id)
    try:
        saved = runtime.beta.append_kpi_revision(
            project,
            head,
            {
                "v": 1,
                "kpis": [kpi.model_dump() for kpi in body.kpis],
                "created_by_user_id": user_id,
                "created_by_session_id": session_id,
            },
            base_revision=body.base_revision,
            replace_unreadable=body.replace_unreadable,
        )
    except BetaValueTooLargeError as exc:
        raise KpiSizeError(
            f"KPI stored payload is at most {BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES:,} bytes; "
            "shorten the definitions before saving"
        ) from exc
    if saved is None:
        raise BetaStoreError("Factory is off for this project")
    return saved


def revisions(
    runtime: "FactoryRuntime",
    project: str,
    *,
    identity_id: str | None = None,
    before: int | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read a bounded page in numeric revision order, newest first.

    Revision keys have variable width, so batch exact primary keys and restore their
    numeric order. Missing or unreadable revisions are skipped within the page.
    """
    if not 1 <= limit <= PAGE_MAX or (before is not None and before < 1):
        raise BetaStoreError("Invalid revision page")
    head = _head_key(runtime, project, identity_id)
    latest = _head_revision(runtime, project, head)
    if latest is None:
        return {"items": [], "next_before": None}
    start = min(latest, before - 1) if before is not None else latest
    end = max(0, start - limit)
    kind = "kpi_rev" if head == "project" else "role_kpi_rev"
    keys = {
        revision: str(revision) if head == "project" else f"{head}:{revision}"
        for revision in range(start, end, -1)
    }
    docs = runtime.beta.get_docs(project, kind, list(keys.values()))
    items = []
    for revision, key in keys.items():
        doc = docs.get(key)
        parsed = parse_revision(doc.payload if doc is not None else None, revision)
        if parsed is not None:
            items.append(parsed)
    return {"items": items, "next_before": end + 1 if end else None}


def rebuild_stage_moves(
    runtime: "FactoryRuntime",
    project: str,
    ticket_id: str,
    *,
    after: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Rebuild one bounded page of a ticket's stage cache from its durable events.

    Pass back next_cursor for the next page, pacing calls to the store's write
    rate. Replaying a page leaves cached moves unchanged and consumes no writes.
    Snapshots retain the meaning of stages that were later edited or removed.
    If the gate closes during a page, refused writes add nothing to written; replay
    that page after reopening it. Updates preserve expiry: stage moves have no TTL.
    """
    if not 1 <= limit <= 20:
        raise BetaStoreError("Stage rebuild pages must contain between 1 and 20 events")
    if not runtime.beta_open(project):
        return {"written": 0, "next_cursor": None}
    incarnation = runtime.tickets.ticket_incarnations(project, [ticket_id]).get(ticket_id)
    page = runtime.tickets.list_events(project, ticket_id, after=after, limit=limit)
    written = 0
    for event in page.items:
        stage = event.payload.get("stage")
        if event.kind not in {"created", "updated"} or not isinstance(stage, dict):
            continue
        key = f"{event.ticket_id}:{event.position}"
        payload = {
            "v": 1,
            "stage": stage,
            "kind": event.kind,
            "created_at": event.created_at,
            "previous_stage": event.payload.get("previous_stage"),
            **(
                {"incarnation": incarnation, "source_event_id": event.id}
                if incarnation is not None
                else {}
            ),
        }
        doc = runtime.beta.get_doc(project, "stage_moves", key)
        if doc is None:
            written += runtime.beta.put_doc(project, "stage_moves", key, payload, insert_only=True)
        elif doc.payload.get("v") == 1 and doc.payload != payload:
            written += runtime.beta.update_doc(
                project,
                "stage_moves",
                key,
                lambda current, expected=payload: (
                    expected if current.get("v") == 1 and current != expected else None
                ),
            )
    return {"written": written, "next_cursor": page.next_cursor}


def get_tool(call: "BetaToolCall") -> str:
    """Read the project's or a role's current definitions."""
    return json.dumps(
        current(call.runtime, call.project.id, identity_id=call.arguments.get("identity_id"))
    )


def set_tool(call: "BetaToolCall") -> str:
    """Only the current Lead acting for the owner may replace either KPI set."""
    runtime, project = call.runtime, call.project
    user_id = call.actor.get("run_as") if call.actor is not None else current_account_user()
    if (
        user_id != project.user_id
        or runtime.session_identity(call.conversation.id, project.id) != LEAD_IDENTITY_UUID
    ):
        raise BetaStoreError("Only the project owner or its current Lead can change KPIs")
    runtime.require_coordination(call.conversation.id, "Changing KPIs")
    arguments = dict(call.arguments)
    identity_id = arguments.pop("identity_id", None)
    if (
        identity_id is not None
        and _head_key(runtime, project.id, identity_id) == LEAD_IDENTITY_UUID
    ):
        raise BetaStoreError("A role cannot set its own KPIs")
    try:
        body = SetProjectKpis.model_validate(arguments)
    except ValidationError as exc:
        raise BetaStoreError("Invalid KPI definitions") from exc
    try:
        return json.dumps(
            save(
                runtime,
                project.id,
                body,
                identity_id=identity_id,
                user_id=user_id,
                session_id=call.conversation.id,
            )
        )
    except KpiSizeError as exc:
        raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """Mount JSON definitions and revisions, with optional role identity ids."""
    path = "/v1/projects/{project_id}/kpis"

    @router.get(path)
    async def read(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        identity_id: str | None = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            current, request.app.state.factory, caller.project.id, identity_id=identity_id
        )

    @router.put(path, response_model=None)
    async def replace(
        request: Request,
        body: SetProjectKpis,
        caller: Annotated[
            BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE, owner_only=True))
        ],
        identity_id: str | None = None,
    ) -> dict[str, Any] | JSONResponse:
        try:
            return await asyncio.to_thread(
                save,
                request.app.state.factory,
                caller.project.id,
                body,
                identity_id=identity_id,
                user_id=caller.user_id,
            )
        except BetaKpiDefinitionsUnreadableError as exc:
            return _refusal(409, "kpi_definitions_unreadable", str(exc))
        except KpiSizeError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

    @router.get(path + "/revisions")
    async def history(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        identity_id: str | None = None,
        before: int | None = Query(default=None, ge=1),
        limit: int = Query(default=50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            revisions,
            request.app.state.factory,
            caller.project.id,
            identity_id=identity_id,
            before=before,
            limit=limit,
        )
