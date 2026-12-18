"""Audited approval actions using the shared policy and bounded ticket-state store."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from pydantic import ValidationError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import lock_account, require_active_account
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.access import FactoryCaller
from omnigent.factory.approval_policy import (
    APPROVAL_SIGNER_LINEAGE_MAX_JSON_BYTES,
    APPROVAL_STATE_MAX_BYTES,
    ApprovalGrant,
    DeliverableRevision,
    SignerFacts,
    TicketApprovalFacts,
    evaluate_approvals,
    material_ticket_fingerprint,
    require_approval_capacity,
)
from omnigent.factory.approval_state import (
    ApprovalState,
    StoredApprovalGrant,
    encode_approval_state,
    load_approval_state,
)
from omnigent.factory.project_settings import factory_enabled, factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.ticket_store import Ticket, TicketChange, TicketEvent
from omnigent.factory.work_rules import ApprovalWorkRules, project_work_rules
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.stores.project_store import FACTORY_APPROVAL_HISTORY_KEY


def _conflict(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.CONFLICT)


def _rules(project: Project) -> ApprovalWorkRules:
    settings = factory_settings(project.config)
    if project.config.get(FACTORY_APPROVAL_HISTORY_KEY) is not True:
        raise _conflict(
            "Approval history is unavailable; ask the owner to review and save the policy"
        )
    rules = project_work_rules(settings)
    if not isinstance(rules, ApprovalWorkRules):
        raise _conflict("Approval policy is unavailable; ask the owner to repair it")
    if min(rules.semantic_revision, rules.authority_generation) < 1:
        raise _conflict("Approval policy generations are unavailable")
    if not re.fullmatch(r"[0-9a-f]{32}", rules.policy_lineage):
        raise _conflict("Approval policy history is unavailable; ask the owner to repair it")
    return rules


def _snapshot(caller: FactoryCaller, ticket: Ticket, event: TicketEvent | None) -> str:
    value = {
        "project": caller.project.id,
        "policy": factory_settings(caller.project.config),
        "owner": caller.project.user_id,
        "ticket": ticket.id,
        "position": ticket.next_event_position,
        "state_event": event.id if event else None,
        "caller": caller.principal_id,
        "session": caller.source_session_id,
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _view_signers(
    factory: FactoryRuntime, caller: FactoryCaller, state: ApprovalState, session: Session
) -> dict[str, SignerFacts]:
    ids = sorted(
        {grant.signer_id for grant in state.grants}
        | ({caller.principal_id} if caller.principal_id else set())
    )
    return factory.approval_signer_facts(caller.project, ids, session=session)


def _view(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket: Ticket,
    state: ApprovalState,
    event: TicketEvent | None,
    session: Session,
    *,
    signers: Mapping[str, SignerFacts] | None = None,
) -> dict[str, Any]:
    rules = _rules(caller.project)
    if signers is None:
        signers = _view_signers(factory, caller, state, session)
    actor = signers.get(caller.principal_id or "", SignerFacts(None, True, None, False))
    actor = replace(actor, is_human=caller.source_session_id is None)
    labels = {item["key"]: item.get("value", "") for item in ticket.labels}
    result = evaluate_approvals(
        rules.approvals,
        rules.requirements,
        policy_revision=rules.semantic_revision,
        authority_generation=rules.authority_generation,
        policy_lineage=rules.policy_lineage,
        configured_kinds=frozenset(kind.id for kind in rules.kinds),
        ticket=TicketApprovalFacts(
            project_owner=caller.project.user_id,
            requested_by=ticket.requested_by,
            kind=labels.get("kind"),
            risk=labels.get("risk"),
            context_generation=state.context_generation,
            lineage=state.lineage,
        ),
        targets=tuple(DeliverableRevision(**target.model_dump()) for target in state.targets),
        grants=tuple(
            ApprovalGrant(**grant.model_dump(exclude={"origin_position"}))
            for grant in state.grants
        ),
        signers=signers,
        caller=actor,
    )
    if not result["satisfied"]:
        try:
            require_approval_capacity(
                rules.approvals,
                rules.requirements,
                owner_id=caller.project.user_id,
                targets=[target.model_dump() for target in state.targets],
                state=state.model_dump(),
                policy_revision=rules.semantic_revision,
                authority_generation=rules.authority_generation,
            )
        except OmnigentError as exc:
            for requirement in result["requirements"]:
                if requirement["status"] != "satisfied":
                    requirement.update(eligible=False, action=None, unavailable_reason=exc.message)
    return {
        **result,
        "snapshot": _snapshot(caller, ticket, event),
        "last_position": ticket.next_event_position - 1,
        "pending": result["requirements"],
        "stored_commits": [],
        "targets": [target.model_dump() for target in state.targets],
        "grants": [
            grant.model_dump(
                include={
                    "id",
                    "approval_id",
                    "signer_id",
                    "given_at",
                    "target_id",
                    "revoked",
                    "origin_position",
                }
            )
            for grant in state.grants
        ],
        "policy_state": "explicit_empty" if not rules.requirements else "configured",
        "can_withdraw_grants": caller.source_session_id is None and caller.is_owner,
        "can_register_target": caller.source_session_id is None
        and caller.is_owner
        and any(definition.scope == "deliverable_revision" for definition in rules.approvals),
    }


def approval_state_change(
    state: ApprovalState, *, operation: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Validate the full payload before the store atomically appends its envelope."""
    payload = {"state": state.model_dump(mode="json"), "operation": operation}
    try:
        encode_approval_state(payload, max_bytes=APPROVAL_STATE_MAX_BYTES)
    except ValueError as exc:
        raise OmnigentError(
            "Approval state exceeds its byte limit; reduce the payload before saving",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    return "approval_state", payload


def _current_grants(state: ApprovalState, rules: ApprovalWorkRules) -> list[StoredApprovalGrant]:
    active_ids = {definition.id for definition in rules.approvals}
    targets = {item.id: item for item in state.targets}
    # Obsolete generations cannot revive; immutable events retain their evidence.
    return [
        item
        for item in state.grants
        if item.approval_id in active_ids
        and not item.revoked
        and item.policy_lineage == rules.policy_lineage
        and item.policy_revision == rules.semantic_revision
        and item.authority_generation == rules.authority_generation
        and item.context_generation == state.context_generation
        and (
            item.target_id is None
            or (
                item.target_id in targets
                and item.target_generation == targets[item.target_id].generation
                and item.target_revision == targets[item.target_id].revision
            )
        )
    ]


def material_approval_change(
    ticket: Ticket, change: TicketChange, event: TicketEvent | None
) -> TicketChange:
    """Attach context maintenance to the same transaction as a material edit."""
    before = material_ticket_fingerprint(ticket)
    try:
        state = load_approval_state(event, fingerprint=before)
    except (ValueError, KeyError) as exc:
        raise _conflict("The stored approval state is unreadable") from exc
    stored_state = state
    state = state.material_changed(before)
    updates = {
        field: getattr(change, field)
        for field in ("title", "description", "owner_id", "labels")
        if getattr(change, field) is not None
    }
    after = material_ticket_fingerprint(replace(ticket, **updates))
    state = state.material_changed(after)
    if state is stored_state:
        return change
    event_change = approval_state_change(state, operation={"action": "material_change"})
    return replace(change, events=(*change.events, event_change))


def ticket_approval_action(
    factory: FactoryRuntime,
    caller: FactoryCaller,
    ticket_id: str,
    *,
    action: str | None = None,
    snapshot: str | None = None,
    key: str | None = None,
    target_id: str | None = None,
    grant_id: str | None = None,
    target_name: str | None = None,
    revision: str | None = None,
) -> dict[str, Any]:
    from omnigent.factory import tickets

    required_level = LEVEL_READ if action in (None, "revoke") else LEVEL_EDIT
    tickets.require_level(caller, required_level)
    if action and caller.source_session_id is not None:
        raise OmnigentError(
            "Only a person can give or withdraw approvals", code=ErrorCode.FORBIDDEN
        )
    if action is None:

        def read(
            session: Session, project: Project, ticket: Ticket, event: TicketEvent | None
        ) -> dict[str, Any]:
            if not factory.enabled_for(project.user_id) or not factory_enabled(project.config):
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)

            def authorize(
                membership: SignerFacts | None = None, *, lead_exists: bool | None = None
            ) -> FactoryCaller:
                if not factory.project_active(project, lead_exists=lead_exists):
                    raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
                level = (
                    membership.level
                    if membership is not None and membership.membership_checked
                    else factory.project_level(project, caller.principal_id, session=session)
                )
                current = replace(caller, project=project, level=min(level or 0, caller.level))
                tickets.require_level(current, LEVEL_READ)
                return current

            try:
                fingerprint = material_ticket_fingerprint(ticket)
                state = load_approval_state(event, fingerprint=fingerprint).material_changed(
                    fingerprint
                )
            except (ValueError, KeyError) as exc:
                authorize()
                raise _conflict("The stored approval state is unreadable") from exc
            signers = _view_signers(factory, replace(caller, project=project), state, session)
            lead_exists = next(
                (
                    fact.lead_exists
                    for fact in signers.values()
                    if fact.membership_checked and fact.lead_exists is not None
                ),
                None,
            )
            current = authorize(signers.get(caller.principal_id or ""), lead_exists=lead_exists)
            return _view(factory, current, ticket, state, event, session, signers=signers)

        result = factory.tickets.read_approval_context(caller.project.id, ticket_id, read=read)
        if result is None:
            raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
        return result
    preliminary = factory.tickets.list_events_of_kind(
        caller.project.id, ticket_id, "approval_state", limit=1
    ).items
    old_event = preliminary[0] if preliminary else None
    try:
        old_state = load_approval_state(old_event, fingerprint="0" * 64)
    except (ValueError, KeyError) as exc:
        raise _conflict("The stored approval state is unreadable") from exc
    signer_ids = {grant.signer_id for grant in old_state.grants}
    account_ids = sorted(signer_ids | ({caller.principal_id} if caller.principal_id else set()))
    current = caller

    def before_lock(session: Session) -> None:
        for account_id in account_ids:
            lock_account(session, account_id)
        require_active_account(session, caller.principal_id)

    def edit(
        session: Session,
        project: Project,
        ticket: Ticket,
        event: TicketEvent | None,
        _ask: TicketEvent | None,
    ) -> TicketChange:
        nonlocal current
        if not factory.project_active(project):
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        level = factory.project_level(project, caller.principal_id, session=session)
        current = replace(caller, project=project, level=min(level or 0, caller.level))
        tickets.require_level(current, required_level)
        rules = _rules(project)
        try:
            fingerprint = material_ticket_fingerprint(ticket)
            stored_state = load_approval_state(event, fingerprint=fingerprint)
            state = stored_state.material_changed(fingerprint)
        except (ValueError, KeyError) as exc:
            raise _conflict("The stored approval state is unreadable") from exc
        if {grant.signer_id for grant in state.grants} - signer_ids:
            raise _conflict("Approval signers changed; reload before continuing")
        view = _view(factory, current, ticket, state, event, session)
        if snapshot != view["snapshot"]:
            raise _conflict("The ticket or approval policy changed; reload before continuing")
        operation_grant_id = grant_id
        if action == "approve":
            require_approval_capacity(
                rules.approvals,
                rules.requirements,
                owner_id=project.user_id,
                targets=[target.model_dump() for target in state.targets],
                state=state.model_dump(),
                policy_revision=rules.semantic_revision,
                authority_generation=rules.authority_generation,
            )
            if key is None:
                raise OmnigentError("Choose an approval type", code=ErrorCode.INVALID_INPUT)
            requirement = next(
                (
                    item
                    for item in view["requirements"]
                    if item["key"] == key and item["target_id"] == target_id
                ),
                None,
            )
            if requirement is None:
                raise OmnigentError(
                    "This approval is not required for this target", code=ErrorCode.INVALID_INPUT
                )
            if not requirement["eligible"]:
                raise OmnigentError(
                    requirement["unavailable_reason"] or "Approval is unavailable",
                    code=ErrorCode.FORBIDDEN,
                )
            if requirement["status"] == "satisfied":
                raise _conflict("This requirement is already approved")
            principal_id = current.principal_id
            if principal_id is None:
                raise OmnigentError("A verified person is required", code=ErrorCode.FORBIDDEN)
            facts = factory.approval_signer_facts(project, [principal_id], session=session)[
                principal_id
            ]
            if not facts.available or not facts.principal_id or not facts.identity_lineage:
                raise OmnigentError("Signer identity is unavailable", code=ErrorCode.FORBIDDEN)
            try:
                lineage_bytes = len(
                    json.dumps(facts.identity_lineage, ensure_ascii=False).encode("utf-8")
                )
            except UnicodeError:
                lineage_bytes = APPROVAL_SIGNER_LINEAGE_MAX_JSON_BYTES + 1
            if lineage_bytes > APPROVAL_SIGNER_LINEAGE_MAX_JSON_BYTES:
                raise OmnigentError(
                    "Signer registration evidence exceeds its supported byte budget",
                    code=ErrorCode.FORBIDDEN,
                )
            target = next((item for item in state.targets if item.id == target_id), None)
            grant = StoredApprovalGrant(
                id=uuid.uuid4().hex,
                approval_id=key,
                signer_id=facts.principal_id,
                policy_lineage=rules.policy_lineage,
                source_session_id=None,
                origin_position=ticket.next_event_position,
                signer_lineage=facts.identity_lineage,
                given_at=int(time.time()),
                policy_revision=rules.semantic_revision,
                authority_generation=rules.authority_generation,
                context_generation=state.context_generation,
                lineage=state.lineage,
                target_id=target.id if target else None,
                target_revision=target.revision if target else None,
                target_generation=target.generation if target else None,
            )
            operation_grant_id = grant.id
            grants = [
                item.model_dump()
                for item in _current_grants(state, rules)
                if (item.approval_id, item.target_id) != (key, target_id)
            ] + [grant.model_dump()]
            state = ApprovalState.model_validate(
                {**state.model_dump(), "version": state.version + 1, "grants": grants}
            )
        elif action == "revoke":
            grant = next((item for item in state.grants if item.id == grant_id), None)
            if grant is None or grant.revoked:
                raise _conflict("This grant no longer exists or was already withdrawn")
            if current.principal_id != grant.signer_id and not current.is_owner:
                raise OmnigentError(
                    "Only the giver or project owner may withdraw this grant",
                    code=ErrorCode.FORBIDDEN,
                )
            state = ApprovalState.model_validate(
                {
                    **state.model_dump(),
                    "version": state.version + 1,
                    "grants": [
                        {**item.model_dump(), "revoked": True}
                        if item.id == grant_id
                        else item.model_dump()
                        for item in state.grants
                    ],
                }
            )
        elif action == "register_target":
            if not current.is_owner:
                raise OmnigentError(
                    "Only the project owner may register deliverable revisions",
                    code=ErrorCode.FORBIDDEN,
                )
            if len(state.targets) >= 8 and not any(
                target.id == target_id for target in state.targets
            ):
                raise OmnigentError(
                    "At most eight deliverables may be registered; "
                    "use an existing deliverable ID to register its next revision",
                    code=ErrorCode.INVALID_INPUT,
                )
            changed_state = state.register_target(
                target_id or "", target_name or "", revision or ""
            )
            if changed_state is not state:
                require_approval_capacity(
                    rules.approvals,
                    rules.requirements,
                    owner_id=project.user_id,
                    targets=[target.model_dump() for target in changed_state.targets],
                    state=changed_state.model_dump(),
                    policy_revision=rules.semantic_revision,
                    authority_generation=rules.authority_generation,
                )
            if changed_state is state and state is stored_state:
                response.update(view)
                return TicketChange()
            state = changed_state
        else:
            raise OmnigentError("Unknown approval action", code=ErrorCode.INVALID_INPUT)
        operation = {
            "action": action,
            "key": key,
            "target_id": target_id,
            "grant_id": operation_grant_id,
            "actor": current.principal_id,
        }
        try:
            change = approval_state_change(state, operation=operation)
        except OmnigentError as exc:
            if action != "register_target" or exc.code != ErrorCode.INVALID_INPUT:
                raise
            state = ApprovalState.model_validate(
                {
                    **state.model_dump(),
                    "grants": [item.model_dump() for item in _current_grants(state, rules)],
                }
            )
            change = approval_state_change(state, operation=operation)
        response.update(_view(factory, current, ticket, state, event, session))
        return TicketChange(events=(change,), latest_update=f"Approval action: {action}")

    response: dict[str, Any] = {}
    try:
        with tickets._store_errors():
            result = factory.tickets.edit_ticket(
                caller.project.id,
                ticket_id,
                actor=caller.actor,
                lock_project=True,
                before_lock=before_lock,
                edit_approval=edit,
            )
    except ValidationError as exc:
        raise OmnigentError(
            "Approval state exceeds its limits or contains invalid data; "
            "reduce the payload and retry",
            code=ErrorCode.INVALID_INPUT,
        ) from exc
    if result is None:
        raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
    if not result[1]:
        return response
    factory.ticket_events_written(result[0], result[1])
    written_state = next(
        (event for event in reversed(result[1]) if event.kind == "approval_state"), None
    )
    response.update(
        snapshot=_snapshot(current, result[0], written_state),
        last_position=result[0].next_event_position - 1,
    )
    return response
