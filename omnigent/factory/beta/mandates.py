"""Mandate proposals that an agent may suggest and a person must accept."""

import asyncio
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal, get_args

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.db_models import current_workspace_id
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.proposal_order import proposal_order, replaced_among
from omnigent.factory.beta.routes import BetaCaller, BetaGate
from omnigent.factory.beta.store import PAGE_MAX, BetaCapError, BetaStoreError, Doc
from omnigent.factory.instructions import UNTRUSTED_INPUT_NOTICE, WRAPPER_TAGS, defuse_tags
from omnigent.factory.project_settings import PROJECT_MANDATE_MAX_BYTES, validate_mandate
from omnigent.planes.api import TurnDeliveryRequest
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.server.project_text_refresh import refresh_after_project_text_edit

if TYPE_CHECKING:
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime

_log = logging.getLogger(__name__)

Outcome = Literal["accepted", "edited", "dismissed", "replaced"]

# Optional proposal reads and writes must not fail the primary operation.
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


def proposal_view(doc: Doc) -> dict[str, Any]:
    """A waiting proposal for a person's inbox. ``updated_at`` is when it was proposed, which
    an older server's "replaced" mark didn't move."""
    return {
        "id": doc.key,
        "v": doc.payload.get("v"),
        "text": doc.payload.get("text"),
        "source_session_id": doc.payload.get("source_session_id"),
        "updated_at": doc.payload.get("proposed_at", doc.updated_at),
    }


def _readable_proposals(runtime: "FactoryRuntime", project_id: str) -> list[Doc]:
    cap = DOC_KINDS["mandate_proposal"].cap
    # list_docs reads one extra physical row for its continuation cursor.
    page = runtime.beta.list_docs(project_id, "mandate_proposal", limit=cap)
    if page.next_cursor is not None:
        raise BetaStoreError("Mandate proposal count exceeds its cap")
    return [doc for doc in page.items if _proposal_text(doc) is not None]


def open_proposals_for_agent(
    runtime: "FactoryRuntime", project_id: str, session_id: str
) -> list[dict[str, Any]] | None:
    """Expose waiting proposals without sharing their text or source sessions."""
    if not runtime.may_be_enabled() or not runtime.beta_ready():
        return []
    try:
        if not runtime.beta_open(project_id):
            return []
        docs = _readable_proposals(runtime, project_id)
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not read open mandate proposals", exc_info=True)
        return None
    replaced = replaced_among(docs)
    return [
        {
            "id": doc.key,
            "proposed_at": proposal_view(doc)["updated_at"],
            "yours": doc.payload.get("source_session_id") == session_id,
        }
        for doc in sorted(docs, key=proposal_order, reverse=True)
        if doc.key not in replaced
    ]


def _replaced(runtime: "FactoryRuntime", doc: Doc) -> bool:
    """Whether *doc* is a replaced proposal still stored, because resolving it failed or an
    older server only marked it. It can't be accepted, and reads pending with ``replaced``:
    unmarked, it waits again once the newer one is resolved."""
    if isinstance(doc.payload.get("replaced_by"), str):
        return True
    if not isinstance(doc.payload.get("source_session_id"), str):
        return False
    return doc.key in replaced_among(_readable_proposals(runtime, doc.project_id))


def _resolve_replaced(runtime: "FactoryRuntime", project_id: str, newer: Doc | None) -> int:
    """Resolve every waiting proposal that a newer one from its session replaced, counting
    *newer* among them even once someone accepted or dismissed it. As with an accept or
    dismiss, only the request whose delete removes one records its outcome, so a race leaves
    one. Two proposed at once leave the later one waiting. Best effort: readers leave out one
    still stored, and the next proposal resolves it. Returns how many this removed."""
    removed = 0
    try:
        docs = _readable_proposals(runtime, project_id)
        if newer is not None and all(doc.key != newer.key for doc in docs):
            replaced = replaced_among([*docs, newer])
        else:
            replaced = replaced_among(docs)
        for doc in docs:
            text = _proposal_text(doc)
            if doc.key not in replaced or text is None:
                continue
            if runtime.beta.delete_doc(project_id, "mandate_proposal", doc.key):
                removed += 1
                _record_outcome(runtime, project_id, doc.key, "replaced", text)
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not resolve replaced mandate proposals", exc_info=True)
    return removed


def _record_outcome(
    runtime: "FactoryRuntime", project_id: str, proposal_id: str, outcome: Outcome, text: str
) -> bool:
    """Note how the proposal was resolved, and its text, for its chat card. A refused write
    only costs the card its outcome, so it never fails the accept or dismiss."""
    try:
        return runtime.beta.put_doc(
            project_id,
            "mandate_outcome",
            proposal_id,
            {"v": 1, "outcome": outcome, "text": text},
        )
    except _BEST_EFFORT_ERRORS:
        # The mandate is already saved; a lost record only costs the card its outcome.
        _log.warning("Could not record a mandate proposal's outcome", exc_info=True)
        return False


async def _notify_outcome(
    request: Request, caller: BetaCaller, doc: Doc | None, outcome: Outcome
) -> None:
    if doc is None or not isinstance(session_id := doc.payload.get("source_session_id"), str):
        return
    phrases = {
        "accepted": "was accepted. project_get shows the current mandate.",
        "edited": "was accepted with edits. project_get shows the current mandate.",
        "dismissed": "was declined.",
    }
    if outcome not in phrases:
        return
    try:
        proposed_at = datetime.fromtimestamp(proposal_view(doc)["updated_at"], UTC)
        text = (
            f"Your mandate proposal {doc.key[:8]}, "
            f"proposed {proposed_at:%Y-%m-%d %H:%MZ}, {phrases[outcome]}"
        )
        delivered = await request.app.state.turn_delivery.deliver(
            session_id,
            TurnDeliveryRequest(
                workspace_id=current_workspace_id(),
                project_id=caller.project.id,
                user_id=caller.user_id,
                stable_id=uuid.uuid5(
                    uuid.NAMESPACE_URL, f"mandate-outcome:{doc.key}:{outcome}"
                ).hex,
                text=text,
                automatic="mandate_outcome",
            ),
        )
        if delivered is not True:
            _log.warning("Could not deliver a mandate proposal's outcome to its session")
    except Exception:  # noqa: BLE001 - A notice must not fail a saved decision.
        _log.warning(
            "Could not deliver a mandate proposal's outcome to its session", exc_info=True
        )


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
    if outcome not in get_args(Outcome) or not isinstance(text, str):
        return None
    return {"id": proposal_id, "state": outcome, "text": text}


def propose(
    runtime: "FactoryRuntime", project_id: str, text: object, *, session_id: str | None = None
) -> Doc:
    """Validate and save one proposal, subject to the project's cap of 50, then resolve any
    waiting proposal a newer one from its session replaced, such as this session's last."""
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
    try:
        saved = runtime.beta.put_doc(project_id, "mandate_proposal", key, payload)
    except BetaCapError:
        # Replaced proposals still stored, which no one can act on, may hold the places.
        if not _resolve_replaced(runtime, project_id, None):
            raise
        saved = runtime.beta.put_doc(project_id, "mandate_proposal", key, payload)
    if not saved:
        raise BetaStoreError("Factory is off for this project")
    doc = runtime.beta.get_doc(project_id, "mandate_proposal", key)
    if doc is None:
        # Saved, then resolved before this read, as when the session's next proposal
        # replaced it: it was still proposed, so its card shows how it ended.
        doc = Doc(
            project_id=project_id,
            kind="mandate_proposal",
            key=key,
            payload=payload,
            updated_at=payload["proposed_at"],
            expires_day=None,
        )
    _resolve_replaced(runtime, project_id, doc)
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
        # One still stored after it was replaced isn't waiting; the next proposal resolves it.
        replaced = replaced_among(items)
        return {
            "items": [proposal_view(doc) for doc in items if doc.key not in replaced],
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
    ) -> tuple[Outcome, Any, Doc | None]:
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
        resolved = None
        if runtime.beta.delete_doc(
            project_id, "mandate_proposal", proposal_id
        ) and _record_outcome(runtime, project_id, proposal_id, outcome, text):
            resolved = doc
        return outcome, project, resolved

    @router.post(path + "/{proposal_id}/accept")
    async def accept(
        request: Request,
        proposal_id: str,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
    ) -> dict[str, bool]:
        outcome, project, doc = await asyncio.to_thread(
            resolve_accept, request, caller, proposal_id, None
        )
        # Running sessions get the accepted mandate, as with a settings edit.
        refresh_after_project_text_edit(request.app, project)
        await _notify_outcome(request, caller, doc, outcome)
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
        outcome, project, doc = await asyncio.to_thread(
            resolve_accept, request, caller, proposal_id, edited
        )
        refresh_after_project_text_edit(request.app, project)
        await _notify_outcome(request, caller, doc, outcome)
        return {"accepted": True, "edited": outcome == "edited"}

    @router.post(path + "/{proposal_id}/dismiss")
    async def dismiss(
        request: Request,
        proposal_id: str,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
    ) -> dict[str, bool]:
        def drop() -> tuple[bool, Doc | None]:
            runtime = request.app.state.factory
            project_id = caller.project.id
            doc = runtime.beta.get_doc(project_id, "mandate_proposal", proposal_id)
            # An uncertain replacement state must not become a decline notice.
            replaced = True
            if doc is not None:
                try:
                    replaced = _replaced(runtime, doc)
                except _BEST_EFFORT_ERRORS:
                    _log.warning(
                        "Could not check whether a mandate proposal was replaced", exc_info=True
                    )
            if not runtime.beta.delete_doc(project_id, "mandate_proposal", proposal_id):
                # An older web still offers Dismiss on one already resolved as replaced, which
                # leaves nothing to do; its outcome stays as it is.
                state = proposal_state(runtime, project_id, proposal_id)
                return state is not None and state["state"] == "replaced", None
            # Only the request whose delete removed it says how it ended.
            text = _proposal_text(doc) if doc is not None else None
            resolved = None
            if text is not None and _record_outcome(
                runtime, project_id, proposal_id, "dismissed", text
            ):
                resolved = None if replaced else doc
            return True, resolved

        dropped, doc = await asyncio.to_thread(drop)
        if not dropped:
            raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
        await _notify_outcome(request, caller, doc, "dismissed")
        return {"dismissed": True}
