"""Mandate proposals that an agent may suggest and a person must accept."""

import asyncio
import hashlib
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

#: How long a person resolving a proposal holds it. A claim left behind by a crash or a
#: failed release lapses after this, so the proposal can be resolved again.
CLAIM_SECONDS = 60

# Writes that only cost a card its outcome or a proposal its "replaced" mark when refused.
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


def _session_key(session_id: str) -> str:
    """A proposing session's key, so the store never holds the session's id."""
    return hashlib.sha256(session_id.encode()).hexdigest()[:32]


def proposal_view(doc: Doc, *, replaced: bool = False) -> dict[str, Any]:
    """A proposal for a person's inbox; *replaced* when its session has proposed since."""
    return {
        "id": doc.key,
        "text": doc.payload.get("text"),
        "source_session_id": doc.payload.get("source_session_id"),
        "updated_at": doc.updated_at,
        "replaced": replaced,
    }


def replaced_ids(runtime: "FactoryRuntime", project_id: str, docs: list[Doc]) -> set[str]:
    """Which of *docs* their own session has since replaced with a newer proposal, read in
    one query whatever happened to the newer one."""
    sessions = {
        doc.key: _session_key(session)
        for doc in docs
        if isinstance(session := doc.payload.get("source_session_id"), str)
    }
    if not sessions:
        return set()
    latest = runtime.beta.get_docs(project_id, "mandate_latest", sorted(set(sessions.values())))
    return {
        key
        for key, session in sessions.items()
        if session in latest and latest[session].payload.get("id") not in (None, key)
    }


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


def _claim(runtime: "FactoryRuntime", project_id: str, proposal_id: str) -> None:
    """Hold the proposal for this request, so only one accept or dismiss resolves it.

    The proposal itself is left untouched until the resolution succeeds, so a failed one
    changes nothing about it. A lapsed claim may be taken over.

    :raises OmnigentError: ``CONFLICT`` while another request holds it.
    """
    now = time.time()
    claim = {"v": 1, "until": now + CLAIM_SECONDS}
    if runtime.beta.put_doc(project_id, "mandate_claim", proposal_id, claim, insert_only=True):
        return

    def take_over(current: dict[str, Any]) -> dict[str, Any] | None:
        until = current.get("until")
        return claim if isinstance(until, (int, float)) and until < now else None

    if not runtime.beta.update_doc(project_id, "mandate_claim", proposal_id, take_over):
        raise OmnigentError(
            "Someone is resolving this proposal right now", code=ErrorCode.CONFLICT
        )


def _release(runtime: "FactoryRuntime", project_id: str, proposal_id: str) -> None:
    """Let go of a claim; one that can't be removed lapses after :data:`CLAIM_SECONDS`."""
    try:
        runtime.beta.delete_doc(project_id, "mandate_claim", proposal_id)
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not release a mandate proposal's claim", exc_info=True)


def proposal_state(
    runtime: "FactoryRuntime", project_id: str, proposal_id: str
) -> dict[str, Any] | None:
    """The proposal's text and ``pending`` or how it was resolved; ``None`` when it's
    unknown here, from another project or past its outcome's TTL."""
    pending = runtime.beta.get_doc(project_id, "mandate_proposal", proposal_id)
    if pending is not None and (text := _proposal_text(pending)) is not None:
        replaced = proposal_id in replaced_ids(runtime, project_id, [pending])
        return {"id": proposal_id, "state": "pending", "text": text, "replaced": replaced}
    resolved = runtime.beta.get_doc(project_id, "mandate_outcome", proposal_id)
    if resolved is None:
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
    payload = {"v": 1, "text": text, "source_session_id": session_id}
    if not runtime.beta.put_doc(project_id, "mandate_proposal", key, payload):
        raise BetaStoreError("Factory is off for this project")
    doc = runtime.beta.get_doc(project_id, "mandate_proposal", key)
    if doc is None:
        raise BetaStoreError("The proposal is no longer available")
    if session_id is not None:
        # Marks the session's earlier proposals replaced; a lost write only loses that mark.
        try:
            runtime.beta.put_doc(
                project_id, "mandate_latest", _session_key(session_id), {"v": 1, "id": key}
            )
        except _BEST_EFFORT_ERRORS:
            _log.warning("Could not record a session's latest mandate proposal", exc_info=True)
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
        docs = [doc for doc in page.items if _proposal_text(doc) is not None]
        replaced = await asyncio.to_thread(
            replaced_ids, request.app.state.factory, caller.project.id, docs
        )
        return {
            "items": [proposal_view(doc, replaced=doc.key in replaced) for doc in docs],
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
        """Make the proposal, or *edited* text in its place, the mandate.

        Under its claim, the proposal is deleted only once the mandate is saved. A failed
        save leaves it exactly as it was, and a concurrent resolution gets CONFLICT or
        NOT_FOUND rather than recording an outcome that didn't happen.
        """
        runtime = request.app.state.factory
        project_id = caller.project.id
        _claim(runtime, project_id, proposal_id)
        try:
            doc = runtime.beta.get_doc(project_id, "mandate_proposal", proposal_id)
            if doc is None or (text := _proposal_text(doc)) is None:
                raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
            mandate = text if edited is None else edited
            project = runtime.settings.update(
                project_id,
                actor_user_id=caller.user_id,
                actor_level=caller.level,
                changes={"mandate": mandate},
            )
            if project is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            runtime.beta.delete_doc(project_id, "mandate_proposal", proposal_id)
            outcome: Outcome = "accepted" if mandate == text else "edited"
            _record_outcome(runtime, project_id, proposal_id, outcome, text)
            return outcome, project
        finally:
            _release(runtime, project_id, proposal_id)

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
            _claim(runtime, project_id, proposal_id)
            try:
                doc = runtime.beta.get_doc(project_id, "mandate_proposal", proposal_id)
                if not runtime.beta.delete_doc(project_id, "mandate_proposal", proposal_id):
                    return False
                text = _proposal_text(doc) if doc is not None else None
                if text is not None:
                    _record_outcome(runtime, project_id, proposal_id, "dismissed", text)
                return True
            finally:
                _release(runtime, project_id, proposal_id)

        if not await asyncio.to_thread(drop):
            raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
        return {"dismissed": True}
