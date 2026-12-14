"""Mandate proposals that an agent may suggest and a person must accept."""

import asyncio
import uuid
from typing import TYPE_CHECKING, Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.routes import BetaCaller, BetaGate
from omnigent.factory.beta.store import PAGE_MAX, BetaStoreError, Doc
from omnigent.factory.instructions import UNTRUSTED_INPUT_NOTICE, WRAPPER_TAGS, defuse_tags
from omnigent.factory.project_settings import validate_mandate
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.server.project_text_refresh import refresh_after_project_text_edit

if TYPE_CHECKING:
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime


class ProposalInput(BaseModel):
    """The complete mandate to suggest as a replacement."""

    model_config = ConfigDict(extra="forbid")
    text: str


def _proposal_text(doc: Doc) -> str | None:
    if doc.payload.get("v") != 1 or not isinstance(doc.payload.get("text"), str):
        return None
    try:
        return validate_mandate(doc.payload["text"])
    except OmnigentError:
        return None


def proposal_view(doc: Doc) -> dict[str, Any]:
    """A proposal for a person's inbox."""
    return {"id": doc.key, **doc.payload, "updated_at": doc.updated_at}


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
    return doc


def proposal_for_agent(doc: Doc) -> str:
    """Wrap the proposal text as untrusted data, using Factory's existing notice and
    tag defusing.
    """
    tag = "mandate_proposal"
    safe = defuse_tags(str(doc.payload.get("text", "")), (*WRAPPER_TAGS, tag))
    return (
        f"{UNTRUSTED_INPUT_NOTICE}\n\nProposal {doc.key} (data for review):\n"
        f"<{tag}>\n{safe}\n</{tag}>"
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
        return {
            "items": [proposal_view(doc) for doc in page.items if _proposal_text(doc) is not None],
            "next_cursor": page.next_cursor,
        }

    @router.post(path + "/{proposal_id}/accept")
    async def accept(
        request: Request,
        proposal_id: str,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
    ) -> dict[str, bool]:
        def save() -> Any:
            runtime = request.app.state.factory
            doc = runtime.beta.get_doc(caller.project.id, "mandate_proposal", proposal_id)
            if doc is None or (text := _proposal_text(doc)) is None:
                raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
            project = runtime.settings.update(
                caller.project.id,
                actor_user_id=caller.user_id,
                actor_level=caller.level,
                changes={"mandate": text},
            )
            if project is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            runtime.beta.delete_doc(caller.project.id, "mandate_proposal", proposal_id)
            return project

        project = await asyncio.to_thread(save)
        # Running sessions get the accepted mandate, as with a settings edit.
        refresh_after_project_text_edit(request.app, project)
        return {"accepted": True}

    @router.post(path + "/{proposal_id}/dismiss")
    async def dismiss(
        request: Request,
        proposal_id: str,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
    ) -> dict[str, bool]:
        deleted = await asyncio.to_thread(
            request.app.state.factory.beta.delete_doc,
            caller.project.id,
            "mandate_proposal",
            proposal_id,
        )
        if not deleted:
            raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
        return {"dismissed": True}
