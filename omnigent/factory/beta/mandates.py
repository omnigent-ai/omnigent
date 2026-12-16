"""Mandate proposals that an agent may suggest and a person must accept."""

import asyncio
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.routes import BetaCaller, BetaGate
from omnigent.factory.beta.store import PAGE_MAX, BetaStoreError, Doc
from omnigent.factory.instructions import UNTRUSTED_INPUT_NOTICE, WRAPPER_TAGS, defuse_tags
from omnigent.factory.project_settings import PROJECT_MANDATE_MAX_BYTES, validate_mandate
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.server.project_text_refresh import refresh_after_project_text_edit

if TYPE_CHECKING:
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime

_log = logging.getLogger(__name__)

Outcome = Literal["accepted", "edited", "dismissed"]

# Failures that only cost a card its outcome or a proposal its "replaced" mark.
_BEST_EFFORT_ERRORS = (BetaStoreError, SQLAlchemyError, EnvelopeCipherUnavailableError)


class ProposalInput(BaseModel):
    """The complete mandate to suggest as a replacement."""

    model_config = ConfigDict(extra="forbid")
    text: str


class EditedAcceptInput(BaseModel):
    """The mandate a person edited a proposal into, to save in its place. No character takes
    less than a byte, so text past the byte limit is refused before anything encodes it."""

    model_config = ConfigDict(extra="forbid")
    text: str = Field(max_length=PROJECT_MANDATE_MAX_BYTES)


def _proposal_text(doc: Doc) -> str | None:
    if doc.payload.get("v") != 1 or not isinstance(doc.payload.get("text"), str):
        return None
    try:
        return validate_mandate(doc.payload["text"])
    except OmnigentError:
        return None


def proposal_view(doc: Doc, *, newer_waiting: bool = False) -> dict[str, Any]:
    """A proposal for a person's inbox. ``replaced`` when its session has proposed since:
    it's marked so, or *newer_waiting*. ``updated_at`` stays when it was proposed, whatever
    marks it gets later."""
    return {
        "id": doc.key,
        "v": doc.payload.get("v"),
        "text": doc.payload.get("text"),
        "source_session_id": doc.payload.get("source_session_id"),
        "updated_at": doc.payload.get("proposed_at", doc.updated_at),
        "replaced": newer_waiting or isinstance(doc.payload.get("replaced_by"), str),
    }


def _order(doc: Doc) -> tuple[int, str]:
    """Where a proposal falls among its session's: when it was proposed, in nanoseconds,
    then its id, so two proposed at the same moment still have one order. One an older
    server made has only the second it was proposed, kept once a mark moves the row's time."""
    proposed_ns, proposed_at = doc.payload.get("proposed_ns"), doc.payload.get("proposed_at")
    if isinstance(proposed_ns, int):
        return proposed_ns, doc.key
    seconds = proposed_at if isinstance(proposed_at, int) else doc.updated_at
    return seconds * 1_000_000_000, doc.key


def _newer_waiting(docs: list[Doc]) -> set[str]:
    """Keys of *docs* with a later proposal from their session among them, so an older one
    reads replaced while a newer waits, even when its mark couldn't be written."""
    latest: dict[str, tuple[int, str]] = {}
    for doc in docs:
        if isinstance(session := doc.payload.get("source_session_id"), str):
            latest[session] = max(latest.get(session, _order(doc)), _order(doc))
    return {
        doc.key
        for doc in docs
        if isinstance(session := doc.payload.get("source_session_id"), str)
        and latest[session] > _order(doc)
    }


def _replaced(runtime: "FactoryRuntime", doc: Doc) -> bool:
    """Whether a newer proposal from *doc*'s session replaced it: marked so, or one waits.
    A replaced proposal can be dismissed, not accepted."""
    if isinstance(doc.payload.get("replaced_by"), str):
        return True
    if not isinstance(doc.payload.get("source_session_id"), str):
        return False
    # The cap is below a page, so this reads every waiting proposal.
    page = runtime.beta.list_docs(doc.project_id, "mandate_proposal", limit=PAGE_MAX)
    readable = [item for item in page.items if _proposal_text(item) is not None]
    return doc.key in _newer_waiting(readable)


def _mark_replaced(runtime: "FactoryRuntime", newer: Doc) -> None:
    """Mark the proposing session's pending proposals that come before *newer* replaced by
    it, in their own documents, so the mark lasts as long as they do. Only predecessors, so
    two proposals made at once leave exactly one current. Best effort: readers also compare
    a session's waiting proposals, so a lost mark matters only once the newer one is resolved,
    and then leaves the older one actionable, as any waiting proposal is."""
    session = newer.payload.get("source_session_id")
    if not isinstance(session, str):
        return
    newer_order = _order(newer)
    try:
        page = runtime.beta.list_docs(newer.project_id, "mandate_proposal", limit=PAGE_MAX)
        for doc in page.items:
            # Each update spends a write, so only the ones still unmarked: usually the last.
            if (
                doc.key == newer.key
                or doc.payload.get("source_session_id") != session
                or "replaced_by" in doc.payload
                or _order(doc) >= newer_order
            ):
                continue

            def mark(
                current: dict[str, Any], updated_at: int = doc.updated_at
            ) -> dict[str, Any] | None:
                if "replaced_by" in current:
                    return None
                # Keep when it was proposed: the update moves the row's own time.
                return {
                    **current,
                    "replaced_by": newer.key,
                    "proposed_at": current.get("proposed_at", updated_at),
                }

            runtime.beta.update_doc(newer.project_id, "mandate_proposal", doc.key, mark)
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not mark replaced mandate proposals", exc_info=True)


def _record_outcome(
    runtime: "FactoryRuntime", project_id: str, proposal_id: str, outcome: Outcome, text: str
) -> None:
    """Note how the proposal was resolved, and its text, for its chat card. A refused write
    only costs the card its outcome, so it never fails the accept or dismiss."""
    try:
        runtime.beta.put_doc(
            project_id,
            "mandate_outcome",
            proposal_id,
            {"v": 1, "outcome": outcome, "text": text},
        )
    except _BEST_EFFORT_ERRORS:
        # The mandate is already saved; a lost record only costs the card its outcome.
        _log.warning("Could not record a mandate proposal's outcome", exc_info=True)


def proposal_state(
    runtime: "FactoryRuntime", project_id: str, proposal_id: str
) -> dict[str, Any] | None:
    """The proposal's text and ``pending`` or how it was resolved; ``None`` when it's
    unknown here, from another project or past its outcome's TTL."""
    pending = runtime.beta.get_doc(project_id, "mandate_proposal", proposal_id)
    if pending is not None and (text := _proposal_text(pending)) is not None:
        replaced = _replaced(runtime, pending)
        return {"id": proposal_id, "state": "pending", "text": text, "replaced": replaced}
    resolved = runtime.beta.get_doc(project_id, "mandate_outcome", proposal_id)
    if resolved is None or resolved.payload.get("v") != 1:
        return None
    outcome, text = resolved.payload.get("outcome"), resolved.payload.get("text")
    if outcome not in ("accepted", "edited", "dismissed") or not isinstance(text, str):
        return None
    return {"id": proposal_id, "state": outcome, "text": text}


def propose(
    runtime: "FactoryRuntime", project_id: str, text: object, *, session_id: str | None = None
) -> Doc:
    """Validate and save one proposal, subject to the project's cap of 50."""
    try:
        text = validate_mandate(text)
    except OmnigentError as exc:
        raise BetaStoreError(str(exc)) from exc
    key = uuid.uuid4().hex
    proposed_ns = time.time_ns()
    payload = {
        "v": 1,
        "text": text,
        "source_session_id": session_id,
        "proposed_at": proposed_ns // 1_000_000_000,
        "proposed_ns": proposed_ns,
    }
    if not runtime.beta.put_doc(project_id, "mandate_proposal", key, payload):
        raise BetaStoreError("Factory is off for this project")
    doc = runtime.beta.get_doc(project_id, "mandate_proposal", key)
    if doc is None:
        raise BetaStoreError("The proposal is no longer available")
    if session_id is not None:
        _mark_replaced(runtime, doc)
    return doc


#: The chat renders this fenced block as the proposal's card. Its format is pinned with
#: the web client's in ``web/src/lib/factoryFences.ts``.
MANDATE_PROPOSAL_FENCE = "factory-mandate-proposal"


def mandate_proposal_fence(proposal_id: str) -> str:
    """The fenced block that shows proposal *proposal_id* as a card in the chat."""
    return f"```{MANDATE_PROPOSAL_FENCE}\n{json.dumps({'id': proposal_id})}\n```"


def proposal_for_agent(doc: Doc) -> str:
    """Wrap the proposal text as untrusted data, using Factory's existing notice and
    tag defusing.
    """
    tag = "mandate_proposal"
    safe = defuse_tags(str(doc.payload.get("text", "")), (*WRAPPER_TAGS, tag))
    return (
        f"{UNTRUSTED_INPUT_NOTICE}\n\nProposal {doc.key} (data for review):\n"
        f"<{tag}>\n{safe}\n</{tag}>\n\n"
        "To let the person review it in this chat, put this block in your reply:\n"
        f"{mandate_proposal_fence(doc.key)}"
    )


def propose_tool(call: "BetaToolCall") -> str:
    """Suggest a mandate. This needs Editor access.

    There is deliberately no tool that accepts a mandate."""
    doc = propose(
        call.runtime,
        call.project.id,
        call.arguments.get("text"),
        session_id=call.conversation.id,
    )
    return proposal_for_agent(doc)


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """Mount the person's proposal inbox and its actions."""
    path = "/v1/projects/{project_id}/factory/mandate-proposals"

    @router.post(path)
    async def create(
        request: Request,
        body: ProposalInput,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_EDIT))],
    ) -> dict[str, Any]:
        doc = await asyncio.to_thread(
            propose, request.app.state.factory, caller.project.id, body.text
        )
        return proposal_view(doc)

    @router.get(path)
    async def list_proposals(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        after: str | None = None,
        limit: int = Query(default=50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        page = await asyncio.to_thread(
            request.app.state.factory.beta.list_docs,
            caller.project.id,
            "mandate_proposal",
            after=after,
            limit=limit,
        )
        items = [doc for doc in page.items if _proposal_text(doc) is not None]
        newer_waiting = _newer_waiting(items)
        return {
            "items": [proposal_view(doc, newer_waiting=doc.key in newer_waiting) for doc in items],
            "next_cursor": page.next_cursor,
        }

    @router.get(path + "/{proposal_id}")
    async def get_state(
        request: Request,
        proposal_id: str,
        caller: Annotated[BetaCaller, Depends(gate.project())],
    ) -> dict[str, Any]:
        state = await asyncio.to_thread(
            proposal_state, request.app.state.factory, caller.project.id, proposal_id
        )
        if state is None:
            raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
        return state

    def resolve_accept(
        request: Request, caller: BetaCaller, proposal_id: str, edited: str | None
    ) -> tuple[Outcome, Any]:
        """Make the proposal, or *edited* text in its place, the mandate. One its session
        has replaced is refused, so only the newest can be accepted.

        The mandate is saved first and the proposal deleted after, so a failed save leaves
        the proposal exactly as it was. Only the request whose delete removes it records
        the outcome. Nothing serializes an accept with a concurrent dismiss of the same
        proposal.
        """
        runtime = request.app.state.factory
        project_id = caller.project.id
        doc = runtime.beta.get_doc(project_id, "mandate_proposal", proposal_id)
        if doc is None or (text := _proposal_text(doc)) is None:
            raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
        if _replaced(runtime, doc):
            raise OmnigentError(
                "A newer proposal from the same session replaced this one",
                code=ErrorCode.CONFLICT,
            )
        mandate = text if edited is None else edited
        project = runtime.settings.update(
            project_id,
            actor_user_id=caller.user_id,
            actor_level=caller.level,
            changes={"mandate": mandate},
        )
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        outcome: Outcome = "accepted" if mandate == text else "edited"
        if runtime.beta.delete_doc(project_id, "mandate_proposal", proposal_id):
            _record_outcome(runtime, project_id, proposal_id, outcome, text)
        return outcome, project

    @router.post(path + "/{proposal_id}/accept")
    async def accept(
        request: Request,
        proposal_id: str,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
    ) -> dict[str, bool]:
        _, project = await asyncio.to_thread(resolve_accept, request, caller, proposal_id, None)
        # Running sessions get the accepted mandate, as with a settings edit.
        refresh_after_project_text_edit(request.app, project)
        return {"accepted": True}

    # Its own route, so a server without it refuses an edit instead of accepting the
    # proposal as written.
    @router.post(path + "/{proposal_id}/accept-edited")
    async def accept_edited(
        request: Request,
        proposal_id: str,
        body: EditedAcceptInput,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
    ) -> dict[str, bool]:
        edited = validate_mandate(body.text)
        outcome, project = await asyncio.to_thread(
            resolve_accept, request, caller, proposal_id, edited
        )
        refresh_after_project_text_edit(request.app, project)
        return {"accepted": True, "edited": outcome == "edited"}

    @router.post(path + "/{proposal_id}/dismiss")
    async def dismiss(
        request: Request,
        proposal_id: str,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
    ) -> dict[str, bool]:
        def drop() -> bool:
            runtime = request.app.state.factory
            project_id = caller.project.id
            doc = runtime.beta.get_doc(project_id, "mandate_proposal", proposal_id)
            if not runtime.beta.delete_doc(project_id, "mandate_proposal", proposal_id):
                return False
            # Only the request whose delete removed it says how it ended.
            text = _proposal_text(doc) if doc is not None else None
            if text is not None:
                _record_outcome(runtime, project_id, proposal_id, "dismissed", text)
            return True

        if not await asyncio.to_thread(drop):
            raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
        return {"dismissed": True}
