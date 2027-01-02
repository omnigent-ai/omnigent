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
from omnigent.factory.beta.proposal_order import proposal_order
from omnigent.factory.beta.routes import BetaCaller, BetaGate, require_creator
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
_CURRENT = "work_rules_current"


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
        if not _publish(runtime, project.id, doc):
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
    doc = runtime.beta.get_doc(project_id, "work_rules_proposal", proposal_id)
    payload = _proposal_payload(doc)
    named = None if doc is None or payload is None else _current(runtime, project_id, doc)
    if doc is not None and payload is not None and _waits(named, doc):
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
    if doc is not None and _replaced_by(named, doc) is not None:
        return {"id": proposal_id, "state": "replaced"}
    return None


def _session_key(doc: Doc) -> str | None:
    session_id = doc.payload.get("source_session_id")
    if isinstance(session_id, str) and DOC_KINDS[_CURRENT].key.matches(session_id):
        return session_id
    return None


def _named_order(named: dict[str, Any]) -> tuple[int, str]:
    proposed_ns, proposal_id = named.get("proposed_ns"), named.get("id")
    if named.get("v") == 1 and type(proposed_ns) is int and isinstance(proposal_id, str):
        return proposed_ns, proposal_id
    return -1, ""


def _current(runtime: "FactoryRuntime", project_id: str, doc: Doc) -> dict[str, Any] | None:
    """The proposal *doc*'s session names as current, and whether that still waits."""
    session_id = _session_key(doc)
    found = None if session_id is None else runtime.beta.get_doc(project_id, _CURRENT, session_id)
    return None if found is None else found.payload


def _waits(named: dict[str, Any] | None, doc: Doc) -> bool:
    return (
        named is not None
        and _named_order(named) == proposal_order(doc)
        and named.get("waiting") is True
    )


def _replaced_by(named: dict[str, Any] | None, doc: Doc) -> str | None:
    order = None if named is None else _named_order(named)
    return order[1] if order is not None and order > proposal_order(doc) else None


def _publish(runtime: "FactoryRuntime", project_id: str, doc: Doc) -> bool:
    """Save *doc*, then name it its session's current proposal, which replaces older ones
    in one row. A failed save leaves the current one waiting, and a proposal that can't be
    named is deleted with an error; ``False`` when gated off."""
    if not runtime.beta.put_doc(project_id, "work_rules_proposal", doc.key, doc.payload):
        return False
    try:
        named = _name_current(runtime, project_id, doc)
    except Exception:
        _delete_proposal(runtime, project_id, doc.key)
        raise
    if not named:
        _delete_proposal(runtime, project_id, doc.key)
        raise OmnigentError(
            "A later proposal from this session already exists, so this one wasn't saved",
            code=ErrorCode.CONFLICT,
        )
    return True


def _name_current(runtime: "FactoryRuntime", project_id: str, doc: Doc) -> bool:
    """Name *doc* its session's current proposal unless a later one is, in one locked
    write that also covers a missing or unreadable row."""
    session_id, order = doc.payload["source_session_id"], proposal_order(doc)
    named = {"v": 1, "proposed_ns": order[0], "id": order[1], "waiting": True}
    return runtime.beta.update_doc(
        project_id,
        _CURRENT,
        session_id,
        lambda existing: named if _named_order(existing) < order else None,
        renew=True,
        create=named,
    )


def _set_waiting(runtime: "FactoryRuntime", project_id: str, doc: Doc, waiting: bool) -> bool:
    """Flip whether *doc* waits, under its session's row lock, only while that names it."""
    session_id, order = _session_key(doc), proposal_order(doc)
    return session_id is not None and runtime.beta.update_doc(
        project_id,
        _CURRENT,
        session_id,
        lambda named: {**named, "waiting": waiting},
        matches=lambda named: (
            _named_order(named) == order and named.get("waiting") is (not waiting)
        ),
        renew=True,
    )


def _unavailable(runtime: "FactoryRuntime", project_id: str, doc: Doc) -> OmnigentError:
    if (replacement := _replaced_by(_current(runtime, project_id, doc), doc)) is not None:
        _resolve_replaced(runtime, project_id, doc, replacement)
        return OmnigentError(
            "A newer proposal from the same session replaced this one", code=ErrorCode.CONFLICT
        )
    return OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)


def _outcome(runtime: "FactoryRuntime", project_id: str, proposal_id: str, state: str) -> bool:
    """Record how a proposal was resolved; a replacement never overwrites another outcome."""
    try:
        return runtime.beta.put_doc(
            project_id,
            "work_rules_outcome",
            proposal_id,
            {"v": 1, "state": state},
            insert_only=state == "replaced",
        )
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not record a work rules proposal outcome", exc_info=True)
        return False


def _delete_proposal(runtime: "FactoryRuntime", project_id: str, proposal_id: str) -> bool:
    # Only its session's row decides whether a proposal can be accepted, so one left
    # behind stays inert until it expires.
    try:
        return runtime.beta.delete_doc(project_id, "work_rules_proposal", proposal_id)
    except _BEST_EFFORT_ERRORS:
        _log.warning("Could not delete a resolved work rules proposal", exc_info=True)
        return False


def _readable_proposals(runtime: "FactoryRuntime", project_id: str) -> list[Doc]:
    # The cap is below a page, so this reads every waiting proposal.
    page = runtime.beta.list_docs(project_id, "work_rules_proposal", limit=PAGE_MAX)
    return [doc for doc in page.items if _proposal_payload(doc) is not None]


def _resolve_replaced(
    runtime: "FactoryRuntime", project_id: str, doc: Doc, replacement_id: str
) -> None:
    if _delete_proposal(runtime, project_id, doc.key) and _outcome(
        runtime, project_id, doc.key, "replaced"
    ):
        record(
            runtime,
            project_id,
            "replaced",
            proposal_id=doc.key,
            replacement_id=replacement_id,
            session_id=doc.payload.get("source_session_id"),
        )


def _replace_proposals(runtime: "FactoryRuntime", project_id: str, new_doc: Doc) -> None:
    """Delete the proposals older than the one *new_doc*'s session now names."""
    try:
        named = _current(runtime, project_id, new_doc)
        session_id = new_doc.payload.get("source_session_id")
        for doc in _readable_proposals(runtime, project_id):
            replacement = _replaced_by(named, doc)
            if doc.payload.get("source_session_id") == session_id and replacement is not None:
                _resolve_replaced(runtime, project_id, doc, replacement)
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
        caller: Annotated[BetaCaller, Depends(gate.project())],
    ) -> dict[str, bool]:
        await require_creator(request.app.state.factory, caller)

        def apply() -> None:
            runtime, project_id = request.app.state.factory, caller.project.id
            doc = runtime.beta.get_doc(project_id, "work_rules_proposal", proposal_id)
            payload = _proposal_payload(doc)
            if doc is None or payload is None:
                raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
            # Claiming its session's row serializes acceptance against dismissal and
            # replacement.
            if not _set_waiting(runtime, project_id, doc, False):
                raise _unavailable(runtime, project_id, doc)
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
                    _set_waiting(runtime, project_id, doc, True)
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
            _delete_proposal(runtime, project_id, proposal_id)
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
            runtime, project_id = request.app.state.factory, caller.project.id
            doc = runtime.beta.get_doc(project_id, "work_rules_proposal", proposal_id)
            if doc is None:
                raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
            if not _set_waiting(runtime, project_id, doc, False):
                raise _unavailable(runtime, project_id, doc)
            _outcome(runtime, project_id, proposal_id, "dismissed")
            _delete_proposal(runtime, project_id, proposal_id)
            record(
                runtime,
                project_id,
                "dismissed",
                user_id=caller.user_id,
                proposal_id=proposal_id,
            )

        await asyncio.to_thread(drop)
        return {"dismissed": True}
