"""Lead work-rule edits and owner acceptance of approval changes."""

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.account_authority import current_account_user
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.routes import BetaCaller, BetaGate
from omnigent.factory.beta.store import PAGE_MAX, BetaStoreError, Doc
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.instructions import UNTRUSTED_INPUT_NOTICE, WRAPPER_TAGS, defuse_tags
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.work_rules import (
    WORK_RULES_MAX_KINDS,
    RoleWorkRules,
    RoleWorkRulesEdit,
    WorkRulesNeedOwner,
    project_work_rules,
    work_rules_fingerprint,
)
from omnigent.server.auth import LEVEL_MANAGE

if TYPE_CHECKING:
    from omnigent.factory.beta.tools import BetaToolCall
    from omnigent.factory.runtime import FactoryRuntime

_log = logging.getLogger(__name__)
_BEST_EFFORT_ERRORS = (BetaStoreError, SQLAlchemyError, EnvelopeCipherUnavailableError)


class SetWorkRules(BaseModel):
    """A complete edit based on the registry the Lead just read."""

    model_config = ConfigDict(extra="forbid")
    base_revision: str = Field(pattern="^[0-9a-f]{64}$")
    work_rules: RoleWorkRules


class _ProposalPayload(BaseModel):
    model_config = ConfigDict(strict=True)
    v: Literal[1]
    rules: RoleWorkRules
    reasons: list[str]
    changes: list[str] = Field(default_factory=list, max_length=40)
    base_revision: str = Field(pattern="^[0-9a-f]{64}$")


def _proposal_payload(doc: Doc | None) -> _ProposalPayload | None:
    if doc is None:
        return None
    try:
        return _ProposalPayload.model_validate(doc.payload)
    except ValidationError:
        return None


def current(runtime: "FactoryRuntime", project_id: str) -> dict[str, Any]:
    project = runtime.project(project_id)
    if project is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    settings = factory_settings(project.config)
    rules = project_work_rules(settings)
    return {
        "revision": work_rules_fingerprint(settings),
        "work_rules": rules.api_document(),
        "work_rules_error": rules.error,
        "kind_slots_available": WORK_RULES_MAX_KINDS - len(rules.kinds),
    }


def record(runtime: "FactoryRuntime", project_id: str, action: str, **detail: Any) -> None:
    """A failed audit append must not fail an already committed change."""
    try:
        runtime.beta.append_events(
            project_id, "work_rules_audit", [{"v": 1, "action": action, **detail}]
        )
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not record a work rules change", exc_info=True)


def get_tool(call: "BetaToolCall") -> str:
    return json.dumps(current(call.runtime, call.project.id))


def set_tool(call: "BetaToolCall") -> str:
    runtime, project = call.runtime, call.project
    if runtime.session_identity(call.conversation.id, project.id) != LEAD_IDENTITY_UUID:
        raise BetaStoreError("Only the project's current Lead can change work rules")
    runtime.require_coordination(call.conversation.id, "Changing work rules")
    if call.level is None or call.level < LEVEL_MANAGE:
        raise OmnigentError(
            "Manager access required to change work rules", code=ErrorCode.FORBIDDEN
        )
    try:
        body = SetWorkRules.model_validate(call.arguments)
    except ValidationError as exc:
        raise BetaStoreError(f"Invalid work rules: {exc}") from exc
    asker = call.actor.get("run_as") if call.actor is not None else current_account_user()

    def check_manager(live_project: Any, session: Any) -> None:
        if (
            live_project.user_id != asker
            and runtime.project_level(live_project, asker, session=session) != LEVEL_MANAGE
        ):
            raise OmnigentError(
                "Manager access required to change work rules", code=ErrorCode.FORBIDDEN
            )

    detail = {
        "user_id": asker,
        "session_id": call.conversation.id,
        "base_revision": body.base_revision,
    }
    try:
        saved = runtime.settings.update(
            project.id,
            actor_user_id=asker,
            actor_level=call.level,
            changes={"work_rules": RoleWorkRulesEdit(body.work_rules)},
            expected_config=f'"{body.base_revision}"',
            authorize=check_manager,
        )
    except WorkRulesNeedOwner as exc:
        proposal_id = uuid4().hex
        payload = {
            "v": 1,
            "rules": body.work_rules.model_dump(mode="json"),
            "base_revision": body.base_revision,
            "reasons": exc.reasons,
            "changes": exc.changes,
            "source_session_id": call.conversation.id,
            "proposed_by_user_id": asker,
            "proposed_at": int(time.time()),
        }
        if not runtime.beta.put_doc(project.id, "work_rules_proposal", proposal_id, payload):
            raise BetaStoreError("Factory is off for this project") from exc
        record(runtime, project.id, "proposed", **detail, proposal_id=proposal_id)
        _replace_proposals(runtime, project.id, proposal_id, call.conversation.id)
        tag = "work_rules_proposal"
        safe = defuse_tags(json.dumps(payload, ensure_ascii=False), (*WRAPPER_TAGS, tag))
        return (
            "Nothing was applied. This change needs the project owner's acceptance.\n"
            f"{UNTRUSTED_INPUT_NOTICE}\n<{tag}>\n{safe}\n</{tag}>\n\n"
            f"Proposal {proposal_id}. Put this card block in your reply:\n"
            f"```factory-work-rules-proposal\n{json.dumps({'id': proposal_id})}\n```"
        )
    if saved is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    settings = factory_settings(saved.config)
    revision = work_rules_fingerprint(settings)
    record(runtime, project.id, "applied", **detail, revision=revision)
    return json.dumps(
        {
            "applied": True,
            "revision": revision,
            "work_rules": project_work_rules(settings).api_document(),
        }
    )


def proposal_state(
    runtime: "FactoryRuntime", project_id: str, proposal_id: str
) -> dict[str, Any] | None:
    pending = runtime.beta.get_doc(project_id, "work_rules_proposal", proposal_id)
    payload = _proposal_payload(pending)
    if payload is not None:
        return {
            "id": proposal_id,
            "state": "pending",
            "rules": payload.rules.model_dump(mode="json"),
            "reasons": payload.reasons,
            "changes": payload.changes,
            "base_revision": payload.base_revision,
            "stale": payload.base_revision != current(runtime, project_id)["revision"],
        }
    outcome = runtime.beta.get_doc(project_id, "work_rules_outcome", proposal_id)
    if (
        outcome is not None
        and outcome.payload.get("v") == 1
        and outcome.payload.get("state") in ("accepted", "dismissed", "replaced")
    ):
        return {"id": proposal_id, "state": outcome.payload["state"]}
    return None


def _outcome(runtime: "FactoryRuntime", project_id: str, proposal_id: str, state: str) -> None:
    try:
        runtime.beta.put_doc(
            project_id, "work_rules_outcome", proposal_id, {"v": 1, "state": state}
        )
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not record a work rules proposal outcome", exc_info=True)


def _replace_proposals(
    runtime: "FactoryRuntime", project_id: str, proposal_id: str, session_id: str
) -> None:
    """Resolve this session's earlier proposals after its new one has been saved."""
    try:
        page = runtime.beta.list_docs(project_id, "work_rules_proposal", limit=PAGE_MAX)
        for doc in page.items:
            if (
                doc.key != proposal_id
                and doc.payload.get("source_session_id") == session_id
                and _proposal_payload(doc) is not None
                and runtime.beta.delete_doc(project_id, "work_rules_proposal", doc.key)
            ):
                _outcome(runtime, project_id, doc.key, "replaced")
                record(
                    runtime,
                    project_id,
                    "replaced",
                    proposal_id=doc.key,
                    replacement_id=proposal_id,
                    session_id=session_id,
                )
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not resolve replaced work rules proposals", exc_info=True)


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    path = "/v1/projects/{project_id}/factory/work-rules-proposals"

    @router.get(path)
    async def list_proposals(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
        after: str | None = None,
        limit: int = Query(default=50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        page = await asyncio.to_thread(
            request.app.state.factory.beta.list_docs,
            caller.project.id,
            "work_rules_proposal",
            after=after,
            limit=limit,
        )
        return {
            "items": [
                {"id": doc.key, **doc.payload}
                for doc in page.items
                if _proposal_payload(doc) is not None
            ],
            "next_cursor": page.next_cursor,
        }

    @router.get(path + "/{proposal_id}")
    async def get_state(
        request: Request, proposal_id: str, caller: Annotated[BetaCaller, Depends(gate.project())]
    ) -> dict[str, Any]:
        state = await asyncio.to_thread(
            proposal_state, request.app.state.factory, caller.project.id, proposal_id
        )
        if state is None:
            raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
        return state

    @router.post(path + "/{proposal_id}/accept")
    async def accept(
        request: Request,
        proposal_id: str,
        caller: Annotated[
            BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE, owner_only=True))
        ],
    ) -> dict[str, bool]:
        def apply() -> None:
            runtime, project_id = request.app.state.factory, caller.project.id
            doc = runtime.beta.get_doc(project_id, "work_rules_proposal", proposal_id)
            payload = _proposal_payload(doc)
            if payload is None:
                raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
            try:
                saved = runtime.settings.update(
                    project_id,
                    actor_user_id=caller.user_id,
                    actor_level=caller.level,
                    changes={
                        "work_rules": RoleWorkRulesEdit(
                            payload.rules,
                            allow_loosening=True,
                        )
                    },
                    expected_config=f'"{payload.base_revision}"',
                )
            except OmnigentError as exc:
                if (
                    exc.code == ErrorCode.CONFLICT
                    and current(runtime, project_id)["revision"] != payload.base_revision
                ):
                    raise OmnigentError(
                        "The work rules changed after this was proposed. "
                        "Ask the Lead to propose it again.",
                        code=ErrorCode.CONFLICT,
                    ) from exc
                raise
            if saved is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            if runtime.beta.delete_doc(project_id, "work_rules_proposal", proposal_id):
                _outcome(runtime, project_id, proposal_id, "accepted")
            record(
                runtime,
                project_id,
                "accepted",
                user_id=caller.user_id,
                proposal_id=proposal_id,
                base_revision=payload.base_revision,
                revision=work_rules_fingerprint(factory_settings(saved.config)),
            )

        await asyncio.to_thread(apply)
        return {"accepted": True}

    @router.post(path + "/{proposal_id}/dismiss")
    async def dismiss(
        request: Request,
        proposal_id: str,
        caller: Annotated[BetaCaller, Depends(gate.project(min_level=LEVEL_MANAGE))],
    ) -> dict[str, bool]:
        def drop() -> None:
            runtime = request.app.state.factory
            if not runtime.beta.delete_doc(caller.project.id, "work_rules_proposal", proposal_id):
                raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
            _outcome(runtime, caller.project.id, proposal_id, "dismissed")
            record(
                runtime,
                caller.project.id,
                "dismissed",
                user_id=caller.user_id,
                proposal_id=proposal_id,
            )

        await asyncio.to_thread(drop)
        return {"dismissed": True}
