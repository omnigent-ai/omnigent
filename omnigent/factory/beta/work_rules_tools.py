"""Lead work-rule edits and owner acceptance of approval changes."""

import asyncio
import json
import logging
import time
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.account_authority import current_account_user
from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.proposal_order import proposal_order, replaced_among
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
_NEWEST = "work_rules_newest"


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


def current(project: Project) -> dict[str, Any]:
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
    return json.dumps(current(call.project))


def set_tool(call: "BetaToolCall") -> str:
    runtime, project = call.runtime, call.project
    lead = runtime.session_identity(
        call.conversation.id, project.id, conversation=call.conversation
    )
    if lead != LEAD_IDENTITY_UUID:
        raise BetaStoreError("Only the project's current Lead can change work rules")
    runtime.require_coordination(
        call.conversation.id, "Changing work rules", conversation=call.conversation
    )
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
        proposed_ns = time.time_ns()
        payload = {
            "v": 1,
            "rules": body.work_rules.model_dump(mode="json"),
            "base_revision": body.base_revision,
            "reasons": exc.reasons,
            "changes": exc.changes,
            "source_session_id": call.conversation.id,
            "proposed_by_user_id": asker,
            "proposed_at": proposed_ns // 1_000_000_000,
            "proposed_ns": proposed_ns,
        }
        doc = Doc(
            project_id=project.id,
            kind="work_rules_proposal",
            key=proposal_id,
            payload=payload,
            updated_at=payload["proposed_at"],
            expires_day=None,
        )
        # Marked first, so older proposals stay replaced even if their cleanup fails.
        _mark_newest(runtime, project.id, doc)
        if not runtime.beta.put_doc(project.id, "work_rules_proposal", proposal_id, payload):
            raise BetaStoreError("Factory is off for this project") from exc
        record(runtime, project.id, "proposed", **detail, proposal_id=proposal_id)
        _replace_proposals(runtime, project.id, doc)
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
    runtime: "FactoryRuntime", project: Project, proposal_id: str
) -> dict[str, Any] | None:
    project_id = project.id
    pending = runtime.beta.get_doc(project_id, "work_rules_proposal", proposal_id)
    payload = _proposal_payload(pending)
    if pending is not None and payload is not None:
        if _marked_newer(runtime, project_id, pending) is not None:
            return {"id": proposal_id, "state": "replaced"}
        return {
            "id": proposal_id,
            "state": "pending",
            "rules": payload.rules.model_dump(mode="json"),
            "reasons": payload.reasons,
            "changes": payload.changes,
            "base_revision": payload.base_revision,
            "stale": payload.base_revision != current(project)["revision"],
        }
    outcome = runtime.beta.get_doc(project_id, "work_rules_outcome", proposal_id)
    if (
        outcome is not None
        and outcome.payload.get("v") == 1
        and outcome.payload.get("state") in ("accepted", "dismissed", "replaced")
    ):
        return {"id": proposal_id, "state": outcome.payload["state"]}
    return None


def _marked_order(payload: dict[str, Any]) -> tuple[int, str]:
    proposed_ns, proposal_id = payload.get("proposed_ns"), payload.get("id")
    if payload.get("v") == 1 and type(proposed_ns) is int and isinstance(proposal_id, str):
        return proposed_ns, proposal_id
    return -1, ""


def _mark_newest(runtime: "FactoryRuntime", project_id: str, doc: Doc) -> None:
    """Record *doc* as its session's newest proposal; the mark never moves back."""
    session_id = doc.payload["source_session_id"]
    order = proposal_order(doc)
    mark = {"v": 1, "proposed_ns": order[0], "id": order[1]}
    if runtime.beta.put_doc(project_id, _NEWEST, session_id, mark, insert_only=True):
        return
    if runtime.beta.update_doc(
        project_id,
        _NEWEST,
        session_id,
        lambda current: mark if _marked_order(current) < order else None,
    ):
        return
    if runtime.beta.get_doc(project_id, _NEWEST, session_id) is None:
        # Expired since the insert, or unreadable.
        runtime.beta.put_doc(project_id, _NEWEST, session_id, mark)


def _marked_newer(runtime: "FactoryRuntime", project_id: str, doc: Doc) -> str | None:
    """The id of a newer proposal from *doc*'s session, as its newest mark records."""
    session_id = doc.payload.get("source_session_id")
    if not isinstance(session_id, str) or not DOC_KINDS[_NEWEST].key.matches(session_id):
        return None
    mark = runtime.beta.get_doc(project_id, _NEWEST, session_id)
    order = None if mark is None else _marked_order(mark.payload)
    return order[1] if order is not None and order > proposal_order(doc) else None


def _replacement(runtime: "FactoryRuntime", project_id: str, doc: Doc) -> str | None:
    """The id of a newer proposal from *doc*'s session that replaced it, if any."""
    if (marked := _marked_newer(runtime, project_id, doc)) is not None:
        return marked
    # A proposal from an older server has no mark; its replacement may still wait.
    docs = _readable_proposals(runtime, project_id)
    if all(item.key != doc.key for item in docs):
        docs.append(doc)
    if doc.key not in replaced_among(docs):
        return None
    session_id = doc.payload.get("source_session_id")
    return max(
        (item for item in docs if item.payload.get("source_session_id") == session_id),
        key=proposal_order,
    ).key


def _outcome(runtime: "FactoryRuntime", project_id: str, proposal_id: str, state: str) -> None:
    try:
        runtime.beta.put_doc(
            project_id, "work_rules_outcome", proposal_id, {"v": 1, "state": state}
        )
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not record a work rules proposal outcome", exc_info=True)


def _readable_proposals(runtime: "FactoryRuntime", project_id: str) -> list[Doc]:
    # The cap is below a page, so this reads every waiting proposal.
    page = runtime.beta.list_docs(project_id, "work_rules_proposal", limit=PAGE_MAX)
    return [doc for doc in page.items if _proposal_payload(doc) is not None]


def _resolve_replaced(
    runtime: "FactoryRuntime", project_id: str, doc: Doc, replacement_id: str
) -> None:
    if runtime.beta.delete_doc(project_id, "work_rules_proposal", doc.key):
        _outcome(runtime, project_id, doc.key, "replaced")
        record(
            runtime,
            project_id,
            "replaced",
            proposal_id=doc.key,
            replacement_id=replacement_id,
            session_id=doc.payload.get("source_session_id"),
        )


def _replace_proposals(runtime: "FactoryRuntime", project_id: str, new_doc: Doc) -> None:
    """Resolve only proposals older than the newest from this session."""
    try:
        docs = _readable_proposals(runtime, project_id)
        if all(doc.key != new_doc.key for doc in docs):
            docs.append(new_doc)
        replaced = replaced_among(docs)
        same_session = [
            doc
            for doc in docs
            if doc.payload.get("source_session_id") == new_doc.payload.get("source_session_id")
        ]
        newest = max(same_session, key=proposal_order)
        for doc in same_session:
            if doc.key in replaced:
                _resolve_replaced(runtime, project_id, doc, newest.key)
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not resolve replaced work rules proposals", exc_info=True)


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    path = "/v1/projects/{project_id}/factory/work-rules-proposals"

    @router.get(path + "/{proposal_id}")
    async def get_state(
        request: Request, proposal_id: str, caller: Annotated[BetaCaller, Depends(gate.project())]
    ) -> dict[str, Any]:
        state = await asyncio.to_thread(
            proposal_state, request.app.state.factory, caller.project, proposal_id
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
            if doc is None or payload is None:
                raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
            if (replacement := _replacement(runtime, project_id, doc)) is not None:
                _resolve_replaced(runtime, project_id, doc, replacement)
                raise OmnigentError(
                    "A newer proposal from the same session replaced this one",
                    code=ErrorCode.CONFLICT,
                )
            # Claiming serializes acceptance against dismissal and replacement.
            if not runtime.beta.delete_doc(project_id, "work_rules_proposal", proposal_id):
                raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
            try:
                saved = runtime.settings.update(
                    project_id,
                    actor_user_id=caller.user_id,
                    actor_level=caller.level,
                    changes={"work_rules": RoleWorkRulesEdit(payload.rules, allow_loosening=True)},
                    expected_config=f'"{payload.base_revision}"',
                )
                if saved is None:
                    raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            except Exception as exc:
                try:
                    runtime.beta.put_doc(
                        project_id, "work_rules_proposal", proposal_id, doc.payload
                    )
                except _BEST_EFFORT_ERRORS:
                    _log.warning(
                        "Could not restore a work rules proposal after a failed accept",
                        exc_info=True,
                    )
                if isinstance(exc, OmnigentError) and exc.code == ErrorCode.CONFLICT:
                    fresh = runtime.project(project_id)
                    if fresh is not None and current(fresh)["revision"] != payload.base_revision:
                        raise OmnigentError(
                            "The work rules changed after this was proposed. "
                            "Ask the Lead to propose it again.",
                            code=ErrorCode.CONFLICT,
                        ) from exc
                raise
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
