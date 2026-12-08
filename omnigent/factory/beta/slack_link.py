"""Linking a Factory project to Slack channels.

Each link is a ``slack_binding`` document under the project, keyed by its own id, that
names one channel. Each channel is claimed once per workspace by a ``slack_channel``
document that's written and deleted in the same transaction as its link. Deleting the
project removes its links; the retention sweep then releases their claims, and until it
does another project can take the channel over, since its holder is gone. Each change
is then added to the project's ``slack_audit`` stream, which, like every beta event
stream, can lose an entry.

Only the project's owner can see, add or remove its links, or read their audit,
because messages in a linked channel reach agents that run with the owner's
credentials. Once the Lead starts, linking or repairing provisions a private scheduled
manager; delivery is validated separately.
"""

# No ``from __future__ import annotations``: FastAPI reads the dependency annotations.
import asyncio
import logging
import re
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.entities import ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.routes import BetaCaller, BetaGate
from omnigent.factory.beta.store import (
    CLAIM_HOLDER_KEY,
    DAY_RANGE_MAX,
    PAGE_MAX,
    WORKSPACE_SCOPE,
    BetaClaimTakenError,
    BetaStoreError,
    Event,
    Page,
    SqlAlchemyBetaFactoryStore,
    day_of,
)
from omnigent.factory.slack_trigger import ManagerPlacement
from omnigent.factory.ticket_store import parse_id
from omnigent.server.routes.scheduled_task_permissions import (
    owns_scheduled_task,
    scheduled_task_owner_id,
)

_logger = logging.getLogger(__name__)

BINDING_KIND, CLAIM_KIND, AUDIT_STREAM = "slack_binding", "slack_channel", "slack_audit"
#: Keep lookup work independent of the link quota, so raising that quota cannot
#: make a lookup read more pages.
LINK_LOOKUP_LIMIT = 100
MANAGER_OPERATION_TIMEOUT_SECONDS = 10 * 60
MANAGER_AGENT_PAGE_SIZE = 100
MANAGER_AGENT_MAX_PAGES = 10
#: A Slack channel id: ``C…`` for a public channel, ``G…`` for an older private one.
CHANNEL_ID = re.compile(r"[CG][A-Z0-9]{2,30}")
#: A Slack workspace (team) id, ``T…``, or ``E…`` for an Enterprise Grid org.
TEAM_ID = re.compile(r"[TE][A-Z0-9]{2,30}")


class SlackLinkBody(BaseModel):
    """The Slack channel to link the project to."""

    model_config = ConfigDict(extra="forbid")

    channel_id: str = Field(max_length=32, description="The channel's id, e.g. C0123ABCD.")
    team_id: str | None = Field(
        default=None, max_length=32, description="The Slack workspace's id, e.g. T0123ABCD."
    )
    channel_name: str | None = Field(default=None, max_length=80)


class SlackManagerBody(BaseModel):
    """An existing owner-private continuing automation to associate."""

    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=32, max_length=32)


def claimed_binding(
    store: SqlAlchemyBetaFactoryStore, project_id: str, binding_id: str, task_id: str
) -> dict[str, Any] | None:
    """After core gates, read at most two primary keys to validate the association."""
    binding = store.get_doc_after_gate(project_id, BINDING_KIND, binding_id)
    if binding is None or binding.payload.get("v") != 1:
        return None
    payload = binding.payload
    channel = payload.get("channel_id")
    if (
        payload.get("manager_operation") is not None
        or payload.get("manager_task_id") != task_id
        or not isinstance(channel, str)
    ):
        return None
    if not CHANNEL_ID.fullmatch(channel):
        return None
    claim = store.get_doc_after_gate(WORKSPACE_SCOPE, CLAIM_KIND, channel)
    if claim is None or claim.payload != {
        "v": 1,
        "project_id": project_id,
        CLAIM_HOLDER_KEY: binding_id,
    }:
        return None
    return payload


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _cleaned(body: SlackLinkBody) -> tuple[str, str | None, str | None]:
    """The body's channel id, team id and channel name, as stored.

    :raises OmnigentError: ``INVALID_INPUT`` for an id that isn't a Slack id.
    """
    channel_id = body.channel_id.strip().upper()
    if not CHANNEL_ID.fullmatch(channel_id):
        raise _invalid("Give a Slack channel id like C0123ABCD")
    team_id = (body.team_id or "").strip().upper() or None
    if team_id is not None and not TEAM_ID.fullmatch(team_id):
        raise _invalid("A Slack workspace id looks like T0123ABCD; or leave it out")
    return channel_id, team_id, (body.channel_name or "").strip().lstrip("#") or None


def _link_json(
    binding_id: str, payload: dict[str, Any], *, now: float | None = None
) -> dict[str, Any]:
    result = {
        "object": "project.slack_link",
        "id": binding_id,
        "channel_id": payload.get("channel_id"),
        "team_id": payload.get("team_id"),
        "channel_name": payload.get("channel_name"),
        "linked_by": payload.get("linked_by"),
        "linked_at": payload.get("linked_at"),
        **(
            {"manager_task_id": payload["manager_task_id"]}
            if payload.get("manager_task_id")
            else {}
        ),
    }
    if now is not None and payload.get("manager_operation") is not None:
        result["manager_state"] = "needs_repair"
        result["manager_reason"] = (
            "A previous repair did not finish; click Repair. Polling is held."
            if manager_operation_expired(payload["manager_operation"], now)
            else "Repair is in progress; polling is held."
        )
    elif payload.get("manager_repair_conflict"):
        result["manager_reason"] = (
            "Review the retained automation, then Repair and Resume from Automations."
        )
    return result


def list_links(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    *,
    after: str | None = None,
    limit: int = 50,
) -> Page[dict[str, Any]]:
    """One page of the project's links, in id order."""
    page = store.list_docs(project_id, BINDING_KIND, after=after, limit=limit)
    return Page(
        [
            _link_json(doc.key, doc.payload, now=store.now())
            for doc in page.items
            if doc.payload["v"] == 1
        ],
        page.next_cursor,
    )


def _link_for(
    store: SqlAlchemyBetaFactoryStore, project_id: str, channel_id: str
) -> dict[str, Any] | None:
    """Find the project's link to *channel_id* within one fixed-size page."""
    page = list_links(store, project_id, limit=LINK_LOOKUP_LIMIT)
    if page.next_cursor is not None:
        raise OmnigentError(
            "This project has more Slack links than a channel lookup can read",
            code=ErrorCode.CONFLICT,
        )
    return next((found for found in page.items if found["channel_id"] == channel_id), None)


def record(store: SqlAlchemyBetaFactoryStore, project_id: str, action: str, **detail: Any) -> None:
    """Add a link change to the project's audit stream, after the change has committed.

    Like every beta event, it can be lost: a refused or failed append is logged, and
    the change it records still stands.
    """
    if action == "manager_reference_cleared":
        detail.setdefault(
            "reason",
            "The automation now targets another Slack link; only this reference was removed.",
        )
    try:
        store.append_events(project_id, AUDIT_STREAM, [{"v": 1, "action": action, **detail}])
    except (BetaStoreError, SQLAlchemyError, EnvelopeCipherUnavailableError) as error:
        _logger.warning(
            "Couldn't record a Slack link change in the audit stream (%s)", type(error).__name__
        )


def link(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    channel_id: str,
    *,
    team_id: str | None,
    channel_name: str | None,
    actor: str | None,
) -> dict[str, Any]:
    """Link the project to *channel_id*, claiming the channel; an existing link to it is
    returned as it is.

    :raises OmnigentError: ``CONFLICT`` when another project holds the channel, or
        ``NOT_FOUND`` when Factory turned off for the project meanwhile.
    """
    existing = _link_for(store, project_id, channel_id)
    if existing is not None:
        return existing
    binding_id = uuid.uuid4().hex
    payload = {
        "v": 1,
        "channel_id": channel_id,
        "team_id": team_id,
        "channel_name": channel_name,
        "linked_by": actor,
        "linked_at": int(time.time()),
    }
    try:
        claimed = store.put_with_claim(
            project_id, BINDING_KIND, binding_id, payload, claim_kind=CLAIM_KIND
        )
    except BetaClaimTakenError:
        # The holder may be a link to the same channel that this project made just now.
        existing = _link_for(store, project_id, channel_id)
        if existing is not None:
            return existing
        raise OmnigentError(
            "That Slack channel is linked to another project. A channel belongs to one "
            "project, so unlink it there first.",
            code=ErrorCode.CONFLICT,
        ) from None
    if claimed is None:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    record(
        store,
        project_id,
        "linked",
        actor=actor,
        binding_id=binding_id,
        channel_id=channel_id,
        took_over=claimed.took_over,
    )
    return _link_json(binding_id, payload)


def manager_operation_expired(operation: Any, now: float) -> bool:
    return (
        isinstance(operation, dict)
        and type(operation.get("started_at")) is int
        and operation["started_at"] <= int(now) - MANAGER_OPERATION_TIMEOUT_SECONDS
    )


@contextmanager
def manager_operation(
    store: SqlAlchemyBetaFactoryStore, project_id: str, binding_id: str, *, deleting: bool = False
) -> Iterator[dict[str, Any]]:
    """Serialize manager changes across servers, recovering abandoned work after ten minutes."""
    started_at = int(store.now())
    marker = {"token": uuid.uuid4().hex, "started_at": started_at}
    doc = store.get_doc(project_id, BINDING_KIND, binding_id)
    if doc is None:
        raise OmnigentError("This project has no such Slack link", code=ErrorCode.NOT_FOUND)
    if doc.payload.get("v") != 1:
        raise OmnigentError("The Slack link version is not supported", code=ErrorCode.CONFLICT)
    previous = doc.payload.get("manager_operation")
    if previous is not None and not (
        isinstance(previous, dict)
        and type(previous.get("started_at")) is int
        and previous["started_at"] <= started_at - MANAGER_OPERATION_TIMEOUT_SECONDS
    ):
        raise OmnigentError("The Slack link is being changed; retry", code=ErrorCode.CONFLICT)
    acquire = store.cleanup_claim_metadata if deleting else store.update_claim_metadata
    if not acquire(
        project_id,
        BINDING_KIND,
        binding_id,
        {"manager_operation": marker},
        claim_kind=CLAIM_KIND,
        expected_metadata={"manager_operation": previous},
    ):
        raise OmnigentError("The Slack link is being changed; retry", code=ErrorCode.CONFLICT)
    try:
        current = store.get_doc(project_id, BINDING_KIND, binding_id)
        if current is None:
            raise OmnigentError("This project has no such Slack link", code=ErrorCode.NOT_FOUND)
        if current.payload.get("manager_operation") != marker:
            raise OmnigentError("The Slack link changed; retry", code=ErrorCode.CONFLICT)
        yield current.payload
    finally:
        # Expiry permits takeover; it never releases polling on its own.
        if not manager_operation_expired(marker, store.now()):
            try:
                store.cleanup_claim_metadata(
                    project_id,
                    BINDING_KIND,
                    binding_id,
                    {"manager_operation": None},
                    claim_kind=CLAIM_KIND,
                    expected_metadata={"manager_operation": marker},
                )
            except (BetaStoreError, SQLAlchemyError, EnvelopeCipherUnavailableError) as error:
                # Cleanup must not replace the operation's result or its original error.
                _logger.warning(
                    "Could not release the Slack manager operation (%s)", type(error).__name__
                )


def unlink(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    binding_id: str,
    *,
    actor: str | None,
    expected_metadata: dict[str, Any] | None = None,
) -> bool:
    """Remove a link and free its channel, guarding an expected manager operation."""
    from omnigent.factory.beta.store import BetaRevisionConflictError

    try:
        removed = store.delete_with_claim(
            project_id,
            BINDING_KIND,
            binding_id,
            claim_kind=CLAIM_KIND,
            expected_metadata=expected_metadata,
        )
    except BetaRevisionConflictError as error:
        raise OmnigentError("The Slack link changed; retry", code=ErrorCode.CONFLICT) from error
    if removed is None:
        return False
    channel_id = removed.get("channel_id")
    record(
        store, project_id, "unlinked", actor=actor, binding_id=binding_id, channel_id=channel_id
    )
    return True


def _audit_json(event: Event) -> dict[str, Any]:
    payload = event.payload
    return {
        "id": event.id,
        "action": payload.get("action"),
        "actor": payload.get("actor"),
        "binding_id": payload.get("binding_id"),
        "channel_id": payload.get("channel_id"),
        "took_over": payload.get("took_over") is True,
        **({"code": payload["code"]} if "code" in payload else {}),
        **({"reason": payload["reason"]} if "reason" in payload else {}),
        **(
            {"original_task_id": payload["original_task_id"]}
            if "original_task_id" in payload
            else {}
        ),
        **(
            {"manager_task_id": payload["manager_task_id"]} if "manager_task_id" in payload else {}
        ),
        "created_at": event.created_at,
    }


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """The owner's link routes, under ``/v1/projects/{project_id}/slack``."""
    owner = Depends(gate.project(owner_only=True))
    base = "/v1/projects/{project_id}/slack"

    def beta(request: Request) -> SqlAlchemyBetaFactoryStore:
        return request.app.state.factory.beta

    async def sync_manager(request: Request, task_id: str, *, removed: bool = False) -> None:
        """Keep legacy timers in sync; durable dispatch reads the saved row itself."""
        state = request.app.state
        scheduler = getattr(state, "scheduled_task_scheduler", None)
        if scheduler is None or getattr(state, "scheduled_task_dispatch_enabled", False):
            return
        if removed:
            scheduler.remove(task_id)
        else:
            task = await asyncio.to_thread(state.scheduled_task_store.get, task_id)
            if task is not None:
                scheduler.update(task)

    def retire_committed(
        factory: Any,
        project_id: str,
        binding_id: str,
        payload: dict[str, Any],
        *,
        actor: str | None,
        snapshot: ScheduledTask | None,
    ) -> str:
        from omnigent.factory.beta.slack_manager import (
            _ManagerRetirementConflict,
            _pause_repair_snapshot,
            cleanup_pending_manager,
        )

        try:
            action = cleanup_pending_manager(
                factory,
                project_id,
                binding_id,
                payload,
                actor=actor,
                strict=False,
                expected_snapshot=snapshot,
            )
            assert action is not None
            if action == "manager_removal_failed" and snapshot is not None:
                _pause_repair_snapshot(factory.slack_manager_tasks(), snapshot)
            return action
        except _ManagerRetirementConflict:
            _logger.warning("Retained an owner-edited Slack manager after binding commit")
            return "manager_removal_failed"

    async def check_manager_host(
        request: Request, caller: BetaCaller, binding: dict[str, Any] | None
    ) -> ManagerPlacement | None:
        factory = request.app.state.factory
        check = factory.slack_manager_check_host
        if check is None:
            raise OmnigentError(
                "Slack manager preparation is unavailable", code=ErrorCode.CONFLICT
            )
        task_id = binding.get("manager_task_id") if binding else None
        tasks = factory.slack_manager_tasks()
        task = await asyncio.to_thread(tasks.get, task_id) if task_id and tasks else None
        if task is not None and not owns_scheduled_task(
            task, scheduled_task_owner_id(caller.project.user_id), include_deleted=True
        ):
            raise OmnigentError("The Slack manager changed; retry", code=ErrorCode.CONFLICT)
        host_id = task.host_id if task is not None else None
        placement = await check(
            scheduled_task_owner_id(caller.user_id),
            host_id,
            caller.project.id,
            task.execution_target if task is not None else "connected_host",
        )

        def unchanged(current: Any) -> None:
            from omnigent.factory.beta.slack_manager import _require_snapshot

            if current is None or task is None:
                if current is not task:
                    raise OmnigentError(
                        "The Slack manager changed; retry", code=ErrorCode.CONFLICT
                    )
                return
            if current.id != task.id:
                raise OmnigentError("The Slack manager changed; retry", code=ErrorCode.CONFLICT)
            _require_snapshot(current, task, task.state)

        return replace(placement, guard=unchanged) if placement is not None else None

    async def manager_agent(
        request: Request, caller: BetaCaller, preferred: str | None = None
    ) -> str:
        from omnigent.server.bundles import agent_for_user
        from omnigent.server.proactive_agent import reject_proactive_agent_id
        from omnigent.server.routes._session_create_validation import validate_session_agent

        state = request.app.state
        if state.factory.slack_manager_tasks() is None:
            raise OmnigentError("Automations are unavailable", code=ErrorCode.CONFLICT)
        agents = state.agent_store
        if preferred is not None:
            try:
                reject_proactive_agent_id(preferred)
                agent = await validate_session_agent(
                    user_id=caller.user_id,
                    agent_id=preferred,
                    agent_store=agents,
                    permission_store=state.permission_store,
                    conversation_store=state.factory.conversation_store,
                )
            except OmnigentError as error:
                if error.code not in (
                    ErrorCode.NOT_FOUND,
                    ErrorCode.FORBIDDEN,
                    ErrorCode.INVALID_INPUT,
                ):
                    raise
            else:
                bound = await asyncio.to_thread(
                    agent_for_user, agents, state.factory.artifact_store, agent, caller.user_id
                )
                return bound.id
        curation = state.picker_curation
        agent = (
            await asyncio.to_thread(agents.get_by_name, curation.default_agent_name)
            if curation.default_agent_name
            else None
        )
        if agent is None and curation.default_agent_name:
            raise _invalid("The configured default agent is unavailable; choose another default")
        if agent is None:
            # Bound each indexed page and the total discovery work; a default skips the walk.
            after = None
            for _ in range(MANAGER_AGENT_MAX_PAGES):
                page = await asyncio.to_thread(
                    agents.list, limit=MANAGER_AGENT_PAGE_SIZE, after=after, order="asc"
                )
                agent = next(
                    (
                        item
                        for item in page.data
                        if item.session_id is None
                        and item.project_id is None
                        and (item.kind == "server" or item.created_by == caller.user_id)
                        and item.name not in getattr(state, "suppressed_agent_names", ())
                        and (
                            not curation.restrict_to_agent_names
                            or item.name in curation.restrict_to_agent_names
                        )
                    ),
                    None,
                )
                if agent is not None or not page.has_more:
                    break
                after = page.last_id
        if agent is None:
            raise _invalid("Choose a default agent before linking Slack")
        reject_proactive_agent_id(agent.id)
        await validate_session_agent(
            user_id=caller.user_id,
            agent_id=agent.id,
            agent_store=agents,
            permission_store=state.permission_store,
            conversation_store=state.factory.conversation_store,
        )
        bound = await asyncio.to_thread(
            agent_for_user, agents, state.factory.artifact_store, agent, caller.user_id
        )
        return bound.id

    @router.get(base + "/links")
    async def get_slack_links(
        request: Request,
        caller: BetaCaller = owner,
        after: str | None = Query(None, max_length=64),
        limit: int = Query(50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        """One page of the Slack channels the project is linked to, in link id order."""
        page = await asyncio.to_thread(
            list_links, beta(request), caller.project.id, after=after, limit=limit
        )
        from omnigent.factory.beta.slack_manager import manager_state

        reason = None
        lead_started = False
        if page.items:
            try:
                placement = await check_manager_host(request, caller, None)
                lead_started = placement is not None
                if placement is None:
                    reason = "Start the Lead, then use Repair to set up its Slack manager"
            except OmnigentError as error:
                lead_started = True
                reason = error.message
        for found in page.items:
            found["manager_state"] = await asyncio.to_thread(
                manager_state,
                request.app.state.factory,
                caller.project,
                found,
                lead_started=lead_started,
            )
            if found["manager_state"] in ("needs_repair", "lead_not_started"):
                found["manager_reason"] = (
                    found.get("manager_reason")
                    or reason
                    or "Use Repair to restore this Slack manager"
                )
        return {"object": "list", "data": page.items, "next_cursor": page.next_cursor}

    @router.post(base + "/links")
    async def link_slack_channel(
        request: Request, body: SlackLinkBody, caller: BetaCaller = owner
    ) -> dict[str, Any]:
        """Link the project to a Slack channel. A channel another project holds is refused
        with 409, unless that project is gone."""
        channel_id, team_id, channel_name = _cleaned(body)
        default_name = request.app.state.picker_curation.default_agent_name
        if (
            default_name
            and await asyncio.to_thread(request.app.state.agent_store.get_by_name, default_name)
            is None
        ):
            raise _invalid("The configured default agent is unavailable; choose another default")
        from omnigent.factory.beta.slack_manager import ensure_manager, manager_state

        found = await asyncio.to_thread(
            link,
            beta(request),
            caller.project.id,
            channel_id,
            team_id=team_id,
            channel_name=channel_name,
            actor=caller.user_id,
        )
        # Saving the authorized link does not depend on manager placement or a new client.
        try:
            tasks = request.app.state.factory.slack_manager_tasks()
            saved_task = (
                await asyncio.to_thread(tasks.get, found["manager_task_id"])
                if tasks is not None and found.get("manager_task_id")
                else None
            )
            if saved_task is None:
                placement = await check_manager_host(request, caller, found)
                if placement is None:
                    found["manager_state"] = "lead_not_started"
                    found["manager_reason"] = (
                        "Start the Lead, then use Repair to set up its Slack manager"
                    )
                    return found
                agent_id = await manager_agent(request, caller)
                found = await request.app.state.factory.slack_manager_executor.run(
                    ensure_manager,
                    request.app.state.factory,
                    caller.project,
                    found["id"],
                    agent_id,
                    placement=placement,
                )
            if found.get("manager_task_id"):
                await sync_manager(request, found["manager_task_id"])
            found["manager_state"] = await asyncio.to_thread(
                manager_state, request.app.state.factory, caller.project, found
            )
            return found
        except OmnigentError as error:
            reason = error.message
        except Exception as error:  # noqa: BLE001 - Preserve the committed link.
            _logger.warning("Slack manager setup deferred (%s)", type(error).__name__)
            reason = "Slack manager setup is temporarily unavailable; use Repair to try again"
        found["manager_state"] = "needs_repair"
        found["manager_reason"] = reason
        return found

    @router.delete(base + "/links/{binding_id}")
    async def unlink_slack_channel(
        request: Request, binding_id: str, caller: BetaCaller = owner
    ) -> dict[str, Any]:
        """Remove a link, so any project can link its channel."""
        from omnigent.factory.beta.slack_manager import (
            _require_owner,
            cleanup_pending_manager,
            retire_manager,
        )

        key = parse_id(binding_id)
        store = beta(request)
        if key is None:
            raise OmnigentError("This project has no such Slack link", code=ErrorCode.NOT_FOUND)

        def remove() -> str | None:
            if store.get_doc(caller.project.id, BINDING_KIND, key) is None:
                # Damaged rows have no trustworthy task fields. The fire guard stops orphans.
                if unlink(store, caller.project.id, key, actor=caller.user_id):
                    return None
                raise OmnigentError(
                    "This project has no such Slack link", code=ErrorCode.NOT_FOUND
                )
            with manager_operation(store, caller.project.id, key, deleting=True) as payload:
                task_id = payload.get("manager_task_id")
                tasks = request.app.state.factory.slack_manager_tasks()
                if task_id and tasks is None:
                    raise OmnigentError("Automations are unavailable", code=ErrorCode.CONFLICT)
                previous = tasks.get(task_id) if task_id else None
                if previous is not None:
                    _require_owner(previous, caller.user_id)

                def require_current_binding() -> None:
                    current = store.get_doc(caller.project.id, BINDING_KIND, key)
                    if (
                        current is None
                        or current.payload.get("manager_task_id") != task_id
                        or current.payload.get("manager_operation")
                        != payload.get("manager_operation")
                        or manager_operation_expired(payload.get("manager_operation"), store.now())
                    ):
                        raise OmnigentError(
                            "The Slack link changed; retry", code=ErrorCode.CONFLICT
                        )

                require_current_binding()
                cleanup_pending_manager(
                    request.app.state.factory,
                    caller.project.id,
                    key,
                    payload,
                    actor=caller.user_id,
                )
                retired = "manager_removed"
                if task_id:
                    # Keep the claim and polling hold until retirement succeeds, so failures retry.
                    retired = retire_manager(
                        tasks,
                        caller.project.id,
                        payload,
                        actor=caller.user_id,
                        permissions=request.app.state.factory.slack_manager_permissions,
                        snapshot=previous,
                        target=(caller.project.id, key),
                    )
                    record(
                        store,
                        caller.project.id,
                        retired,
                        actor=caller.user_id,
                        binding_id=key,
                        manager_task_id=task_id,
                    )
                    if retired == "manager_removal_failed":
                        raise OmnigentError(
                            "Could not remove the Slack manager; retry Unlink",
                            code=ErrorCode.CONFLICT,
                        )
                # Slow retirement can outlive the hold; never release a newer association.
                require_current_binding()
                if not unlink(
                    store,
                    caller.project.id,
                    key,
                    actor=caller.user_id,
                    expected_metadata={
                        "manager_task_id": task_id,
                        "manager_operation": payload.get("manager_operation"),
                    },
                ):
                    raise OmnigentError(
                        "This project has no such Slack link", code=ErrorCode.NOT_FOUND
                    )
                return None if retired == "manager_reference_cleared" else task_id

        removed_task = await asyncio.to_thread(remove)
        if removed_task:
            await sync_manager(request, removed_task, removed=True)
        return {"object": "project.slack_link", "id": key, "deleted": True}

    @router.post(base + "/links/{binding_id}/repair")
    async def repair_slack_manager(
        request: Request, binding_id: str, caller: BetaCaller = owner
    ) -> dict[str, Any]:
        """Repair a link's private manager without changing its channel."""
        from omnigent.factory.beta.slack_manager import ensure_manager, manager_state

        key = parse_id(binding_id)
        if key is None:
            raise _invalid("Give a binding id")
        previous = await asyncio.to_thread(
            beta(request).get_doc, caller.project.id, BINDING_KIND, key
        )
        # Never interpret fields of a binding version this release does not understand.
        binding = (
            _link_json(key, previous.payload)
            if previous is not None and previous.payload.get("v") == 1
            else None
        )
        placement = await check_manager_host(request, caller, binding)
        if placement is None:
            if binding is None:
                raise OmnigentError(
                    "This project has no such Slack link", code=ErrorCode.NOT_FOUND
                )
            binding["manager_state"] = "lead_not_started"
            binding["manager_reason"] = (
                "Start the Lead, then use Repair to set up its Slack manager"
            )
            return binding
        loop = asyncio.get_running_loop()

        async def repair_agent(previous: ScheduledTask | None) -> tuple[str, tuple[str, ...]]:
            chosen = await manager_agent(request, caller, previous.agent_id if previous else None)
            services = previous.mcp_services if previous is not None else ()
            if previous is not None and chosen != previous.agent_id and services:
                from omnigent.server.session_mcp_selection import mcp_selection_for

                state = request.app.state
                agent = await asyncio.to_thread(state.agent_store.get, chosen)
                spec = None
                if state.factory.agent_cache is not None:
                    try:
                        loaded = await asyncio.to_thread(
                            state.factory.agent_cache.load,
                            agent.id,
                            agent.bundle_location,
                            expand_env=agent.operator_authored,
                        )
                        spec = loaded.spec
                    except (KeyError, AttributeError, ValueError, ImportError, OSError):
                        # Match ordinary task edits when the new bundle cannot be loaded yet.
                        pass
                selection = mcp_selection_for(None)
                valid = []
                for service in services:
                    try:
                        accepted = await asyncio.to_thread(
                            selection.validate,
                            request,
                            [service],
                            spec=spec,
                            user_id=caller.user_id,
                        )
                    except OmnigentError as error:
                        if error.code not in (
                            ErrorCode.INVALID_INPUT,
                            ErrorCode.FORBIDDEN,
                            ErrorCode.NOT_FOUND,
                            ErrorCode.CONFLICT,
                        ):
                            raise
                    else:
                        valid.extend(accepted)
                services = tuple(valid)
            return chosen, services

        def resolve_agent(previous: ScheduledTask | None) -> tuple[str, tuple[str, ...]]:
            return asyncio.run_coroutine_threadsafe(repair_agent(previous), loop).result()

        found = await request.app.state.factory.slack_manager_executor.run(
            ensure_manager,
            request.app.state.factory,
            caller.project,
            key,
            resolve_agent,
            placement=placement,
        )
        await sync_manager(request, found["manager_task_id"])
        found["manager_state"] = await asyncio.to_thread(
            manager_state, request.app.state.factory, caller.project, found
        )
        return found

    @router.put(base + "/links/{binding_id}/manager")
    async def associate_slack_manager(
        request: Request, binding_id: str, body: SlackManagerBody, caller: BetaCaller = owner
    ) -> dict[str, Any]:
        """Associate a private manager. Losing this field stops forwarding until re-associated."""
        from omnigent.factory.beta.slack_forwarding import (
            MANAGER_TARGET_LABEL,
            factory_target,
            project_router,
        )
        from omnigent.server.routes.scheduled_task_permissions import has_scheduled_task_grants
        from omnigent.server.session_orchestration import require_owned_session
        from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY

        key = parse_id(binding_id)
        task_id = parse_id(body.task_id)
        if key is None or task_id is None:
            raise _invalid("Give a binding id and task id")

        stopped_tasks: list[str] = []

        def associate() -> dict[str, Any]:
            state = request.app.state
            tasks = getattr(state, "scheduled_task_store", None)
            task = tasks.get(task_id) if tasks is not None else None
            permissions = state.permission_store
            if (
                tasks is None
                or task is None
                or not owns_scheduled_task(task, scheduled_task_owner_id(caller.project.user_id))
                or task.session_mode != "continue"
                or task.kind != "automation"
                or task.state == "deleted"
                or task.project_id is not None
                or factory_target(task.prompt) != (caller.project.id, key)
                or has_scheduled_task_grants(permissions, task.id)
                or not task.session_id
                or not caller.user_id
            ):
                raise _invalid("Choose an owner-private continuing task with this Factory target")
            if task.execution_target == "managed_sandbox":
                raise OmnigentError(
                    "The Slack manager can't run in a managed sandbox yet", code=ErrorCode.CONFLICT
                )
            source = require_owned_session(
                task.session_id,
                caller.user_id,
                state.factory.conversation_store,
                permissions,
                private=True,
            )
            if (
                source.project_id is not None
                or source.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY) != task.id
            ):
                raise _invalid("Choose the task's owner-private manager session")
            destination = project_router(state.factory, caller.project)
            if destination is None or destination.active_session_id is None:
                raise _invalid("Start the Lead before associating this Slack manager")
            from omnigent.factory.beta.slack_manager import (
                PENDING_MANAGER_RETIREMENT,
                _require_owner,
                cleanup_pending_manager,
                pending_manager_retirement,
            )

            store = beta(request)
            previous = store.get_doc(caller.project.id, BINDING_KIND, key)
            if previous is None:
                raise OmnigentError(
                    "This project has no such Slack link", code=ErrorCode.NOT_FOUND
                )
            pending = previous.payload.get(PENDING_MANAGER_RETIREMENT)
            adopted_pending = (
                isinstance(pending, dict)
                and pending.get("v") == 1
                and pending.get("task_id") == task.id
            )
            if pending is not None and not adopted_pending:
                cleanup_pending_manager(
                    state.factory, caller.project.id, key, previous.payload, actor=caller.user_id
                )
                pending = previous.payload.get(PENDING_MANAGER_RETIREMENT)
            displaced = previous.payload.get("created_manager_task_id")
            old_task = None
            if displaced and displaced != task.id:
                old_task = tasks.get(displaced)
                if old_task is not None:
                    _require_owner(old_task, caller.user_id)
            retirement = (
                pending_manager_retirement(displaced, old_task)
                if displaced and displaced != task.id
                else None
            )
            accepted = {
                **previous.payload,
                "manager_task_id": task.id,
                "created_manager_task_id": task.id if displaced == task.id else None,
                PENDING_MANAGER_RETIREMENT: retirement,
            }
            committed = False
            try:
                # Mark the source before enabling delivery; the binding remains authoritative.
                state.factory.conversation_store.set_labels(
                    source.id, {MANAGER_TARGET_LABEL: f"{caller.project.id}:{key}"}
                )
                store = beta(request)
                if not store.update_claim_metadata(
                    caller.project.id,
                    BINDING_KIND,
                    key,
                    {
                        "manager_task_id": accepted["manager_task_id"],
                        "created_manager_task_id": accepted["created_manager_task_id"],
                        PENDING_MANAGER_RETIREMENT: retirement,
                    },
                    claim_kind=CLAIM_KIND,
                    expected_metadata={
                        "manager_task_id": previous.payload.get("manager_task_id"),
                        "created_manager_task_id": displaced,
                        "manager_operation": previous.payload.get("manager_operation"),
                        PENDING_MANAGER_RETIREMENT: pending,
                    },
                ):
                    raise OmnigentError(
                        "This project has no such Slack link", code=ErrorCode.NOT_FOUND
                    )
                committed = True
                if task.state == "paused":

                    def unchanged(current: Any) -> None:
                        if (
                            current.user_id != task.user_id
                            or factory_target(current.prompt) != (caller.project.id, key)
                            or current.session_id != task.session_id
                            or current.state != "paused"
                        ):
                            raise OmnigentError(
                                "The channel is linked; check its automation in Automations.",
                                code=ErrorCode.CONFLICT,
                            )

                    tasks.update(task.id, state="active", guard=unchanged)
            except Exception:
                raise
            finally:
                if committed and displaced and displaced != task.id:
                    retired = retire_committed(
                        state.factory,
                        caller.project.id,
                        key,
                        accepted,
                        actor=caller.user_id,
                        snapshot=old_task,
                    )
                    if retired != "manager_reference_cleared":
                        stopped_tasks.append(displaced)
            record(
                store,
                caller.project.id,
                "manager_associated",
                actor=caller.user_id,
                binding_id=key,
                manager_task_id=task.id,
            )
            found = store.get_doc(caller.project.id, BINDING_KIND, key)
            if found is None:
                raise OmnigentError(
                    "This project has no such Slack link", code=ErrorCode.NOT_FOUND
                )
            return _link_json(key, found.payload)

        def associate_locked() -> dict[str, Any]:
            with manager_operation(beta(request), caller.project.id, key):
                return associate()

        found = await asyncio.to_thread(associate_locked)
        for stopped_task in stopped_tasks:
            await sync_manager(request, stopped_task, removed=True)
        await sync_manager(request, task_id)
        return found

    @router.get(base + "/audit")
    async def get_slack_link_audit(
        request: Request,
        caller: BetaCaller = owner,
        days: int = Query(30, ge=1, le=DAY_RANGE_MAX),
        after: str | None = Query(None, max_length=64),
        limit: int = Query(50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        """The project's link changes over the last *days* days, oldest first."""
        today = day_of(time.time())
        page = await asyncio.to_thread(
            beta(request).read_events,
            caller.project.id,
            AUDIT_STREAM,
            first_day=today - days + 1,
            last_day=today,
            after=after,
            limit=limit,
        )
        events = [_audit_json(event) for event in page.items if event.payload["v"] == 1]
        return {"object": "list", "data": events, "next_cursor": page.next_cursor}
