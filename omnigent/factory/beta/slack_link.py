"""Linking a Factory project to Slack channels.

Each link is a ``slack_binding`` document under the project, keyed by its own id, that
names one channel. Each channel is claimed once per workspace by a ``slack_channel``
document that's written and deleted in the same transaction as its link. Deleting the
project removes its links; the retention sweep then releases their claims, and until it
does another project can take the channel over, since its holder is gone. Each change
is then added to the project's ``slack_audit`` stream, which, like every beta event
stream, can lose an entry.

Project readers see sanitized link metadata. On a personal project only the owner can
change links or read their audit, because linked channels reach agents using the owner's
credentials. On a verified team's project, where only the team's bot posts, its Managers
can too.
Once the Lead starts, linking or repairing provisions a private scheduled
manager; delivery is validated separately.
"""

# No ``from __future__ import annotations``: FastAPI reads the dependency annotations.
import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
from typing import Any, cast

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from omnigent.db.envelope import EnvelopeCipherUnavailableError
from omnigent.entities import Agent, Project, ScheduledTask
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.beta.connection_rules import connection_owner
from omnigent.factory.beta.reply_settings import (
    TEAM_POSTS_AS_BOT,
    SlackReplySettingsBody,
    read_reply_settings_body,
    reply_view,
    stored_reply_settings,
)
from omnigent.factory.beta.routes import (
    BetaCaller,
    BetaGate,
    owner_scope,
    require_creator_controls,
)
from omnigent.factory.beta.slack_recovery import RECOVERY_FIELD, recovery_notice
from omnigent.factory.beta.store import (
    CLAIM_HOLDER_KEY,
    DAY_RANGE_MAX,
    PAGE_MAX,
    WORKSPACE_SCOPE,
    BetaCapError,
    BetaClaimTakenError,
    BetaStoreError,
    Event,
    Page,
    SqlAlchemyBetaFactoryStore,
    day_of,
    held_claim,
)
from omnigent.factory.beta.watcher_health import manager_operation_expired
from omnigent.factory.managed_tasks import (
    SLACK,
    ConnectionProvider,
    WatcherTarget,
    connection_label,
    target_provider,
)
from omnigent.factory.mentions import person_display_name
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.sharing_policy import require_factory_sharing_allowed
from omnigent.factory.slack_manager_routing import MANAGER_SETUP_REPLAY_HEADER
from omnigent.factory.slack_trigger import ManagerPlacement
from omnigent.factory.team import FactoryTeam, require_factory_team
from omnigent.factory.ticket_store import parse_id
from omnigent.server.auth import LEVEL_READ
from omnigent.server.routes.scheduled_task_permissions import (
    owns_scheduled_task,
    scheduled_task_owner_id,
)

_logger = logging.getLogger(__name__)

BINDING_KIND, CLAIM_KIND = SLACK.kind, "slack_channel"
AUDIT_STREAM = cast(str, SLACK.audit_stream)  # Slack keeps an audit stream.
#: Keep lookup work independent of the link quota, so raising that quota cannot
#: make a lookup read more pages.
LINK_LOOKUP_LIMIT = 100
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
        or payload.get("created_manager_task_id") != task_id
        or payload.get("desired_state", "active") != "active"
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


class _WatcherSelectionError(OmnigentError):
    """Owner-visible setup advice safe to retain in the private binding."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.INVALID_INPUT)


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
    binding_id: str, payload: dict[str, Any], factory: FactoryRuntime, team: FactoryTeam | None
) -> dict[str, Any]:
    result = {
        "object": "project.slack_link",
        "id": binding_id,
        "channel_id": payload.get("channel_id"),
        "team_id": payload.get("team_id"),
        "channel_name": payload.get("channel_name"),
        "linked_by": payload.get("linked_by"),
        "linked_at": payload.get("linked_at"),
        # Whose account the link's watcher runs as, which its health is checked against.
        "account_ref": payload.get("account_ref"),
        "desired_state": payload.get("desired_state", "active"),
        "manager_operation_pending": payload.get("manager_operation") is not None,
        "created_manager_task_id": payload.get("created_manager_task_id"),
        **(
            {"manager_task_id": payload["manager_task_id"]}
            if payload.get("manager_task_id")
            else {}
        ),
        **reply_view(SLACK, payload, factory, team),
    }
    pending = payload.get("manager_pending_retirement")
    if isinstance(pending, dict) and isinstance(pending.get("task_id"), str):
        result["retiring_manager_task_id"] = pending["task_id"]
    notice = recovery_notice(payload.get(RECOVERY_FIELD))
    if notice is not None:
        result["manager_recovery"] = notice
    diagnosis = payload.get("manager_selection_reason")
    if (
        isinstance(diagnosis, dict)
        and diagnosis.get("manager_task_id") == payload.get("manager_task_id")
        and diagnosis.get("created_manager_task_id") == payload.get("created_manager_task_id")
        and isinstance(diagnosis.get("reason"), str)
    ):
        result.update(manager_state="needs_repair", manager_reason=diagnosis["reason"])
    return result


def list_links(
    factory: FactoryRuntime,
    project_id: str,
    *,
    team: FactoryTeam | None,
    after: str | None = None,
    limit: int = 50,
) -> Page[dict[str, Any]]:
    """One page of the project's links, in id order, viewed for its *team*."""
    page = _link_page(factory, project_id, team=team, after=after, limit=limit)
    return Page([view for view, _ in page.items], page.next_cursor)


def _link_page(
    factory: FactoryRuntime,
    project_id: str,
    *,
    team: FactoryTeam | None,
    after: str | None,
    limit: int,
) -> Page[tuple[dict[str, Any], dict[str, Any]]]:
    """One page of the project's links in id order, each as its view and stored payload."""
    page = factory.beta.list_docs(project_id, BINDING_KIND, after=after, limit=limit)
    return Page(
        [
            (_link_json(doc.key, doc.payload, factory, team), doc.payload)
            for doc in page.items
            if doc.payload["v"] == 1
        ],
        page.next_cursor,
    )


def require_bot_in_channel(factory: FactoryRuntime, project: Project, channel_id: str) -> None:
    """Refuse a team project's new link until the deployment's bot, its only sender, is in
    the channel. The hook may block, so call this in a worker thread."""
    hook = factory.slack_bot_in_channel
    if hook is None:
        raise OmnigentError(
            "Slack channel checks aren't available on this server", code=ErrorCode.CONFLICT
        )
    try:
        present = hook(project, channel_id)
    except Exception:
        _logger.warning("Couldn't check Slack channel %s", channel_id, exc_info=True)
        present = None
    if present is None:
        raise OmnigentError(
            "Couldn't check the Slack channel; try again", code=ErrorCode.STORAGE_UNAVAILABLE
        )
    if not present:
        raise OmnigentError("Invite @omni to the channel, then link it", code=ErrorCode.CONFLICT)


def require_new_link_allowed(
    state: Any, owner_id: str | None, *, team: FactoryTeam | None, actor: str | None
) -> None:
    """A verified *team*'s new links need no sharing pilot; any other needs its owner's.

    :raises OmnigentError: ``FORBIDDEN`` when the owner is not in the pilot.
    """
    if team is None:
        require_factory_sharing_allowed(state, owner_id, actor=actor)


def new_link_allowed(state: Any, owner_id: str | None, *, team: FactoryTeam | None) -> bool:
    """Whether :func:`require_new_link_allowed` lets a new link through."""
    try:
        require_new_link_allowed(state, owner_id, team=team, actor=None)
    except OmnigentError:
        return False
    return True


def _link_for(
    factory: FactoryRuntime, project_id: str, channel_id: str, *, team: FactoryTeam | None
) -> dict[str, Any] | None:
    """Return a matching link or refuse a different channel before setup."""
    page = list_links(factory, project_id, team=team, limit=LINK_LOOKUP_LIMIT)
    if page.next_cursor is not None:
        raise OmnigentError(
            "This project has more Slack links than a channel lookup can read",
            code=ErrorCode.CONFLICT,
        )
    for link in page.items:
        if link["channel_id"] == channel_id:
            return link
    if page.items:
        linked = page.items[0]
        name = linked["channel_name"]
        channel = f"#{name} ({linked['channel_id']})" if name else linked["channel_id"]
        raise OmnigentError(
            f"This project is already linked to Slack channel {channel}. Unlink it first.",
            code=ErrorCode.CONFLICT,
        )
    return None


def record(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    action: str,
    *,
    stream: str = AUDIT_STREAM,
    **detail: Any,
) -> None:
    """Add a link change to the project's audit stream, after the change has committed.

    Like every beta event, it can be lost: a refused or failed append is logged, and
    the change it records still stands.
    """
    if action == "manager_reference_cleared":
        detail.setdefault(
            "reason",
            "This link no longer owns the automation; only this reference was removed.",
        )
    try:
        store.append_events(project_id, stream, [{"v": 1, "action": action, **detail}])
    except (BetaStoreError, SQLAlchemyError, EnvelopeCipherUnavailableError) as error:
        _logger.warning(
            "Couldn't record a Slack link change in the audit stream (%s)", type(error).__name__
        )


def _claim_conflict_message(
    factory: FactoryRuntime, holder_project_id: str | None, actor: str | None
) -> tuple[str, dict[str, Any] | None]:
    """Name the holding project and its owner only to a caller who can open it.

    Anyone else gets the generic message, since the link route doesn't check that the
    caller can see the channel, so naming its holder would reveal who linked it.
    """
    fallback = (
        "That Slack channel is linked to another project. A channel belongs to one "
        "project, so unlink it there first."
    )
    if holder_project_id is None:
        return fallback, None
    holder = factory.project(holder_project_id, refresh_gate=False)
    if holder is None:
        return fallback, None
    # Without sign-in the owner and the caller are both unnamed, and still the same person.
    if holder.user_id == actor:
        return (
            f"That Slack channel is linked to your project {holder.name}. "
            "Open its Slack settings and unlink it there first."
        ), None
    if not holder.user_id:
        return fallback, None
    level = (
        factory.access_provider.level(holder, actor)
        if factory.enabled_for(holder.user_id)
        else None
    )
    if level is None or level < LEVEL_READ:
        return fallback, None
    owner_name = person_display_name(holder.user_id)
    # The client links the project's name from these details; the text reads fine without.
    return (
        f"That Slack channel is linked to {holder.name}, owned by {owner_name}. "
        f"Ask {owner_name} to unlink it first."
    ), {"holder_project": {"id": holder.id, "name": holder.name}}


def _claim_link(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    channel_id: str,
    *,
    team_id: str | None,
    channel_name: str | None,
    owner: str | None,
    actor: str | None,
    factory: FactoryRuntime,
    team: FactoryTeam | None,
) -> dict[str, Any]:
    """Link the project to *channel_id*, claiming the channel; an existing link to it is
    returned as it is. Its watcher runs as *owner*, and *actor* is who linked it.

    :raises OmnigentError: ``CONFLICT`` when another project holds the channel, or
        ``NOT_FOUND`` when Factory turned off for the project meanwhile.
    """
    binding_id = uuid.uuid4().hex
    payload = {
        "v": 1,
        "channel_id": channel_id,
        "team_id": team_id,
        "channel_name": channel_name,
        "linked_by": actor,
        "linked_at": int(time.time()),
        "desired_state": "active",
        "account_ref": {"principal_user_id": owner},
    }
    try:
        claimed = store.put_with_claim(
            project_id, BINDING_KIND, binding_id, payload, claim_kind=CLAIM_KIND
        )
    except (BetaClaimTakenError, BetaCapError) as error:
        if isinstance(error, BetaCapError) and error.limit != BINDING_KIND:
            raise
        # A concurrent Link can win either the channel claim or the project binding cap.
        existing = _link_for(factory, project_id, channel_id, team=team)
        if existing is not None:
            return existing
        if isinstance(error, BetaCapError):
            # The winning link was removed before we could read it.
            raise OmnigentError("The Slack link changed; retry", code=ErrorCode.CONFLICT) from None
        message, details = _claim_conflict_message(factory, error.holder_project_id, actor)
        raise OmnigentError(message, code=ErrorCode.CONFLICT, details=details) from None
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
    factory.queue_usage(
        "connection.added",
        project_id=project_id,
        user_id=actor,
        author="person",
        props={"provider": SLACK.source},
    )
    return _link_json(binding_id, payload, factory, team)


@contextmanager
def manager_operation(
    store: SqlAlchemyBetaFactoryStore, target: WatcherTarget, *, deleting: bool = False
) -> Iterator[dict[str, Any]]:
    """Serialize a watcher's changes across servers; abandoned work is recovered in ten minutes."""
    label = connection_label(target_provider(target))
    key = (target.project_id, target.kind, target.connection_id)
    claim = held_claim(target.kind)
    started_at = int(store.now())
    marker = {"token": uuid.uuid4().hex, "started_at": started_at}
    doc = store.get_doc(*key)
    if doc is None:
        raise OmnigentError(f"This project has no such {label}", code=ErrorCode.NOT_FOUND)
    if doc.payload.get("v") != 1:
        raise OmnigentError(f"The {label} version is not supported", code=ErrorCode.CONFLICT)
    previous = doc.payload.get("manager_operation")
    if previous is not None and not manager_operation_expired(previous, started_at):
        raise OmnigentError(f"The {label} is being changed; retry", code=ErrorCode.CONFLICT)
    acquire = store.cleanup_claim_metadata if deleting else store.update_claim_metadata
    if not acquire(
        *key,
        {"manager_operation": marker},
        claim_kind=claim,
        expected_metadata={"manager_operation": previous},
    ):
        raise OmnigentError(f"The {label} is being changed; retry", code=ErrorCode.CONFLICT)
    release: dict[str, Any] = {"manager_operation": None}
    try:
        current = store.get_doc(*key)
        if current is None:
            raise OmnigentError(f"This project has no such {label}", code=ErrorCode.NOT_FOUND)
        if current.payload.get("manager_operation") != marker:
            raise OmnigentError(f"The {label} changed; retry", code=ErrorCode.CONFLICT)
        try:
            yield current.payload
        except _WatcherSelectionError as error:
            release["manager_selection_reason"] = {
                "manager_task_id": current.payload.get("manager_task_id"),
                "created_manager_task_id": current.payload.get("created_manager_task_id"),
                "reason": error.message,
            }
            raise
        if current.payload.get("manager_selection_reason"):
            release["manager_selection_reason"] = None
    finally:
        # Expiry permits takeover; it never releases polling on its own.
        if not manager_operation_expired(marker, store.now()):
            try:
                store.cleanup_claim_metadata(
                    *key,
                    release,
                    claim_kind=claim,
                    expected_metadata={"manager_operation": marker},
                )
            except (BetaStoreError, SQLAlchemyError, EnvelopeCipherUnavailableError) as error:
                # Cleanup must not replace the operation's result or its original error.
                _logger.warning(
                    "Could not release the %s's operation (%s)", label, type(error).__name__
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


async def check_manager_host(
    request: Request,
    caller: BetaCaller,
    binding: dict[str, Any] | None,
    *,
    team: FactoryTeam | None,
) -> ManagerPlacement | None:
    factory = request.app.state.factory
    check = factory.slack_manager_check_host
    if check is None:
        raise OmnigentError("Watcher preparation is unavailable", code=ErrorCode.CONFLICT)
    task_id = binding.get("manager_task_id") if binding else None
    tasks = factory.slack_manager_tasks()
    task = await asyncio.to_thread(tasks.get, task_id) if task_id and tasks else None
    owner = scheduled_task_owner_id(connection_owner(caller.project).id)
    if task is not None and not owns_scheduled_task(
        task, connection_owner(caller.project, team), include_deleted=True
    ):
        raise OmnigentError("The watcher changed; retry", code=ErrorCode.CONFLICT)
    host_id = task.host_id if task is not None else None
    placement = await check(
        owner,
        host_id,
        caller.project.id,
        task.execution_target if task is not None else "connected_host",
        team=team,
    )

    def unchanged(current: Any) -> None:
        from omnigent.factory.beta.slack_manager import _require_repair_snapshot

        if current is None or task is None:
            if current is not task:
                raise OmnigentError("The watcher changed; retry", code=ErrorCode.CONFLICT)
            return
        if current.id != task.id:
            raise OmnigentError("The watcher changed; retry", code=ErrorCode.CONFLICT)
        _require_repair_snapshot(current, task)

    if placement is None:
        return None
    owner_team = team.owner_team if team is not None else None
    return replace(placement, guard=unchanged, owner_team=owner_team)


def project_agent_id(caller: BetaCaller) -> str | None:
    configured = caller.project.config.get("agent_id")
    return parse_id(configured) if isinstance(configured, str) else None


async def fallback_agent(
    request: Request, caller: BetaCaller, placement: ManagerPlacement | None
) -> Agent | None:
    from omnigent.factory.agent_selection import resolve_fallback_agent

    state = request.app.state
    curation = state.picker_curation

    def usable(candidate: Agent) -> bool:
        return (
            candidate.session_id is None
            and candidate.project_id is None
            and (candidate.kind == "server" or candidate.created_by == caller.project.user_id)
        )

    selected, _ = await asyncio.to_thread(
        resolve_fallback_agent,
        default_agent_name=curation.default_agent_name,
        lookup=state.agent_store.get_by_name,
        usable=usable,
        configured_harnesses=placement.configured_harnesses if placement else None,
        agent_cache=state.factory.agent_cache,
        require_ready=placement is not None,
        suppressed_agent_names=getattr(state, "suppressed_agent_names", ()),
        restrict_to_agent_names=curation.restrict_to_agent_names,
    )
    return selected


async def manager_agent(
    request: Request,
    caller: BetaCaller,
    placement: ManagerPlacement,
    provider: ConnectionProvider,
    previous: ScheduledTask | None = None,
) -> tuple[str, tuple[str, ...]]:
    """The watcher's agent and the MCP services it may load: its provider's, then any the
    previous watcher kept."""
    from omnigent.harness_availability import harness_launch_availability
    from omnigent.server.bundles import agent_for_user
    from omnigent.server.launch_resolver import resolve_launch_harness
    from omnigent.server.proactive_agent import reject_proactive_agent_id
    from omnigent.server.routes._session_create_validation import validate_session_agent
    from omnigent.server.schemas import MAX_MCP_REGISTRY_SERVICES
    from omnigent.server.session_mcp_selection import mcp_selection_for, task_sandbox

    state = request.app.state
    if state.factory.slack_manager_tasks() is None:
        raise OmnigentError("Automations are unavailable", code=ErrorCode.CONFLICT)
    agents = state.agent_store
    # The watcher runs as the project's owner, so its agent is the owner's choice to use,
    # whichever Manager asked.
    owner = caller.project.user_id

    async def validate(agent_id: str) -> Agent:
        reject_proactive_agent_id(agent_id)
        return await validate_session_agent(
            user_id=owner,
            agent_id=agent_id,
            agent_store=agents,
            permission_store=state.permission_store,
            conversation_store=state.factory.conversation_store,
        )

    async def choose_agent() -> Agent:
        configured = project_agent_id(caller)
        if configured:
            try:
                candidate = await validate(configured)
            except OmnigentError as error:
                if error.code not in (
                    ErrorCode.NOT_FOUND,
                    ErrorCode.FORBIDDEN,
                    ErrorCode.INVALID_INPUT,
                ):
                    raise
            else:
                if candidate.name in getattr(state, "suppressed_agent_names", ()):
                    raise _WatcherSelectionError(
                        "The project agent is disabled. Choose an enabled project agent, "
                        "then use Repair."
                    )
                return candidate

        selected = await fallback_agent(request, caller, placement)
        if selected is None:
            raise _WatcherSelectionError(
                "No eligible watcher agent has a ready harness on the host. "
                "Configure a compatible harness or choose another host, then use Repair."
            )
        return await validate(selected.id)

    agent = await choose_agent()
    bound = await asyncio.to_thread(
        agent_for_user, agents, state.factory.artifact_store, agent, owner
    )
    sandbox = task_sandbox(state.sandbox_config, placement.execution_target)
    selection = mcp_selection_for(sandbox)
    stored = previous.mcp_services if previous is not None else ()
    try:
        spec = await asyncio.to_thread(
            state.factory.agent_cache.load_spec,
            bound.id,
            bound.bundle_location,
            expand_env=bound.operator_authored,
        )
    except (KeyError, AttributeError, ValueError, ImportError, OSError) as error:
        raise _WatcherSelectionError(
            "The watcher cannot load the selected agent. Restore its bundle or choose "
            "a compatible project agent, then use Repair."
        ) from error
    harness = resolve_launch_harness(bound, None, spec)
    ready, _ = harness_launch_availability(harness, placement.configured_harnesses)
    if ready is not True:
        from omnigent.harness_plugins import valid_harnesses

        requirement = (
            f"the {harness} harness"
            if harness in valid_harnesses()
            else "the selected agent's harness"
        )
        raise _WatcherSelectionError(
            f"The watcher host has not reported {requirement} ready. "
            "Configure the harness or choose a compatible project agent, "
            "then use Repair."
        )

    def available_services() -> tuple[str, ...]:
        if placement.owner_team is not None:
            # A team's watcher uses no person's own services, so none is checked.
            return ()
        allowed: list[str] = []
        unavailable = (ErrorCode.FORBIDDEN, ErrorCode.CONFLICT, ErrorCode.INVALID_INPUT)
        check = partial(selection.validate, request, spec=spec, user_id=caller.project.user_id)
        for service in dict.fromkeys((*provider.mcp_services, *stored)):
            if len(allowed) == MAX_MCP_REGISTRY_SERVICES:
                break
            try:
                allowed.extend(check([service]))
            except OmnigentError as error:
                if error.code not in unavailable:
                    raise
        return tuple(allowed)

    return bound.id, await asyncio.to_thread(available_services)


def manager_agent_resolver(
    request: Request, caller: BetaCaller, placement: ManagerPlacement, provider: ConnectionProvider
) -> Callable[[ScheduledTask | None], tuple[str, tuple[str, ...]]]:
    loop = asyncio.get_running_loop()

    def resolve(previous: ScheduledTask | None) -> tuple[str, tuple[str, ...]]:
        return asyncio.run_coroutine_threadsafe(
            manager_agent(request, caller, placement, provider, previous), loop
        ).result()

    return resolve


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """Slack link routes; a personal project's owner, or a verified team's Managers, change
    its links."""
    reader = Depends(gate.project())
    base = "/v1/projects/{project_id}/slack"

    def beta(request: Request) -> SqlAlchemyBetaFactoryStore:
        return request.app.state.factory.beta

    async def creator_write(
        request: Request,
        caller: BetaCaller,
        action: Callable[..., Awaitable[dict[str, Any]]],
        *args: Any,
    ) -> dict[str, Any]:
        """Run *action*, a change only the creator's controls allow, with the team read once.
        A Manager's change acts on watchers that run as the owner, so all of it runs in the
        owner's account scope."""
        team = await asyncio.to_thread(
            require_factory_team, request.app.state.factory, caller.project
        )
        require_creator_controls(caller, team)
        with await owner_scope(request, caller, True):
            return await action(request, caller, team, *args)

    async def add_manager_states(
        request: Request,
        caller: BetaCaller,
        links: Sequence[tuple[dict[str, Any], dict[str, Any] | None]],
        *,
        team: FactoryTeam | None,
    ) -> None:
        """Add each link view's manager state, and why it needs action, the same for every
        route. A view's stored payload, when given, is judged without reading it again."""
        from omnigent.factory.beta.slack_manager import manager_lead_started, manager_state

        # Shared health checks use the live owner's generation, never the reader's.
        with await owner_scope(request, caller, bool(links)):
            reason = None
            lead_started: bool | None = None
            if links:
                if caller.has_creator_controls(team):
                    try:
                        placement = await check_manager_host(request, caller, None, team=team)
                        lead_started = placement is not None
                        if placement is None:
                            reason = "Start the Lead, then use Repair to set up its Slack manager"
                    except OmnigentError as error:
                        lead_started = True
                        reason = error.message
                else:
                    lead_started = await asyncio.to_thread(
                        manager_lead_started, request.app.state.factory, caller.project
                    )
            for found, payload in links:
                found["manager_state"] = await asyncio.to_thread(
                    manager_state,
                    request.app.state.factory,
                    caller.project,
                    found,
                    payload=payload,
                    lead_started=lead_started,
                )
                if found["manager_state"] in ("needs_repair", "lead_not_started"):
                    found["manager_reason"] = (
                        found.get("manager_reason")
                        or reason
                        or "Use Repair to restore this Slack manager"
                    )

    @router.get(base + "/links")
    async def get_slack_links(
        request: Request,
        caller: BetaCaller = reader,
        after: str | None = Query(None, max_length=64),
        limit: int = Query(50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        """One page of the Slack channels the project is linked to, in link id order."""
        factory = request.app.state.factory
        team = await asyncio.to_thread(require_factory_team, factory, caller.project)
        page = await asyncio.to_thread(
            _link_page, factory, caller.project.id, team=team, after=after, limit=limit
        )
        await add_manager_states(request, caller, page.items, team=team)
        data = [view for view, _ in page.items]
        if not caller.has_creator_controls(team):
            data = [
                {
                    "object": "project.slack_link",
                    "id": found["id"],
                    "channel_id": found["channel_id"],
                    "team_id": found["team_id"],
                    "channel_name": found["channel_name"],
                    "linked_at": found["linked_at"],
                    "desired_state": found["desired_state"],
                    "manager_state": found["manager_state"],
                    "allow_lead_reply": found["allow_lead_reply"],
                    "ask_ticket_link": found["ask_ticket_link"],
                    "post_as_bot": found["post_as_bot"],
                    "post_as_bot_available": found["post_as_bot_available"],
                }
                for found in data
            ]
        return {"object": "list", "data": data, "next_cursor": page.next_cursor}

    @router.post(base + "/links")
    async def link_slack_channel(
        request: Request, body: SlackLinkBody, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Link the project to one Slack channel. A different link on the project or a
        channel held by another live project returns 409. Clients that resend routing
        refusals get 400 ``wrong_replica`` when the Lead's host is on another replica."""
        return await creator_write(request, caller, link_channel, body)

    async def link_channel(
        request: Request, caller: BetaCaller, team: FactoryTeam | None, body: SlackLinkBody
    ) -> dict[str, Any]:
        factory = request.app.state.factory
        channel_id, team_id, channel_name = _cleaned(body)
        from omnigent.factory.beta.slack_manager import ensure_manager, manager_state

        default_name = request.app.state.picker_curation.default_agent_name
        if (
            default_name
            and not project_agent_id(caller)
            and await asyncio.to_thread(request.app.state.agent_store.get_by_name, default_name)
            is None
            and await fallback_agent(request, caller, None) is None
        ):
            raise _invalid("The configured default agent is unavailable; choose another default")

        store = beta(request)
        existing = await asyncio.to_thread(
            _link_for, request.app.state.factory, caller.project.id, channel_id, team=team
        )
        if existing is None:
            # Only a new link is refused; a retry for a channel already linked returns it.
            await asyncio.to_thread(
                require_new_link_allowed,
                request.app.state,
                caller.project.user_id,
                team=team,
                actor=caller.user_id,
            )
            if team is not None:
                await asyncio.to_thread(
                    require_bot_in_channel, factory, caller.project, channel_id
                )
        placement = None
        placement_error = None
        saved_task = None
        try:
            tasks = request.app.state.factory.slack_manager_tasks()
            if tasks is not None and existing and existing.get("manager_task_id"):
                saved_task = await asyncio.to_thread(tasks.get, existing["manager_task_id"])
            if saved_task is None:
                placement = await check_manager_host(request, caller, existing, team=team)
        except Exception as error:
            if (
                isinstance(error, WrongReplicaError)
                and request.headers.get(MANAGER_SETUP_REPLAY_HEADER) == "1"
            ):
                # The routed retry must precede the channel claim so it cannot undo an Unlink.
                raise
            placement_error = error

        found = existing or await asyncio.to_thread(
            _claim_link,
            store,
            caller.project.id,
            channel_id,
            team_id=team_id,
            channel_name=channel_name,
            owner=connection_owner(caller.project).id,
            actor=caller.user_id,
            factory=request.app.state.factory,
            team=team,
        )
        try:
            if placement_error is not None:
                raise placement_error
            if saved_task is None and (existing is not None or not found.get("manager_task_id")):
                if placement is None:
                    found["manager_state"] = "lead_not_started"
                    found["manager_reason"] = (
                        "Start the Lead, then use Repair to set up its Slack manager"
                    )
                    return found
                started = await request.app.state.factory.slack_manager_executor.run(
                    ensure_manager,
                    request.app.state.factory,
                    caller.project,
                    WatcherTarget(caller.project.id, found["id"], BINDING_KIND),
                    manager_agent_resolver(request, caller, placement, SLACK),
                    placement=placement,
                    actor=caller.user_id,
                )
                found = _link_json(found["id"], started, request.app.state.factory, team)
            if found.get("manager_task_id"):
                await sync_manager(request, found["manager_task_id"])
            current = await asyncio.to_thread(
                beta(request).get_doc, caller.project.id, BINDING_KIND, found["id"]
            )
            if current is not None:
                found = _link_json(found["id"], current.payload, request.app.state.factory, team)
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
        request: Request, binding_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Remove a link, so any project can link its channel."""
        return await creator_write(request, caller, unlink_channel, binding_id)

    async def unlink_channel(
        request: Request, caller: BetaCaller, _team: FactoryTeam | None, binding_id: str
    ) -> dict[str, Any]:
        from omnigent.factory.beta.slack_forwarding import drop_queued_forwards
        from omnigent.factory.beta.slack_manager import retire_and_delete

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
            return retire_and_delete(
                request.app.state.factory,
                WatcherTarget(caller.project.id, key, BINDING_KIND),
                lambda expected: unlink(
                    store, caller.project.id, key, actor=caller.user_id, expected_metadata=expected
                ),
                actor=caller.user_id,
                retry="Unlink",
            )

        removed_task = await asyncio.to_thread(remove)
        request.app.state.factory.queue_usage(
            "connection.removed",
            project_id=caller.project.id,
            user_id=caller.user_id,
            author="person",
            props={"provider": SLACK.source},
        )
        if removed_task:
            await sync_manager(request, removed_task, removed=True)
        try:
            # Forwards the link left queued for the Lead don't run once it's gone.
            await drop_queued_forwards(request.app, caller.project, key)
        except Exception:
            # The link stays removed; forwards still queued will run.
            _logger.exception("Could not drop the queued forwards of Slack link %s", key)
        return {"object": "project.slack_link", "id": key, "deleted": True}

    @router.post(base + "/links/{binding_id}/repair")
    async def repair_slack_manager(
        request: Request, binding_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Repair a link's private manager without changing its channel."""
        return await creator_write(request, caller, repair_link, binding_id)

    async def repair_link(
        request: Request, caller: BetaCaller, team: FactoryTeam | None, binding_id: str
    ) -> dict[str, Any]:
        from omnigent.factory.beta.slack_manager import (
            ensure_manager,
            manager_state,
            repair_sandbox_manager,
        )

        key = parse_id(binding_id)
        if key is None:
            raise _invalid("Give a binding id")
        previous = await asyncio.to_thread(
            beta(request).get_doc, caller.project.id, BINDING_KIND, key
        )
        # Never interpret fields of a binding version this release does not understand.
        binding = (
            _link_json(key, previous.payload, request.app.state.factory, team)
            if previous is not None and previous.payload.get("v") == 1
            else None
        )
        placement = await check_manager_host(request, caller, binding, team=team)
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

        def interrupt(session_id: str) -> None:
            handler = getattr(request.app.state, "session_interrupt", None)
            if handler is None:
                raise OmnigentError("Interrupt isn't available", code=ErrorCode.RUNNER_UNAVAILABLE)
            # Bounded: Repair checks the session's status afterwards instead of waiting.
            future = asyncio.run_coroutine_threadsafe(handler(request, session_id), loop)
            try:
                future.result(10)
            except TimeoutError:
                future.cancel()
                raise

        # A sandbox Lead's manager is deleted before its replacement starts.
        sandbox = placement.execution_target == "managed_sandbox"
        handler = getattr(request.app.state, "session_interrupt", None)
        tasks = request.app.state.factory.slack_manager_tasks()
        watcher_id = binding.get("manager_task_id") if binding else None
        watcher = await asyncio.to_thread(tasks.get, watcher_id) if watcher_id and tasks else None
        if sandbox and handler is not None and watcher is not None and watcher.session_id:
            # Before any write: Repair runs where the watcher's runner is, to stop its check.
            try:
                await handler(request, watcher.session_id, route_only=True)
            except WrongReplicaError:
                raise
            except OmnigentError:
                pass  # no runner to route to; Repair goes on here
        started = await request.app.state.factory.slack_manager_executor.run(
            partial(repair_sandbox_manager, interrupt=interrupt) if sandbox else ensure_manager,
            request.app.state.factory,
            caller.project,
            WatcherTarget(caller.project.id, key, BINDING_KIND),
            manager_agent_resolver(request, caller, placement, SLACK),
            placement=placement,
            actor=caller.user_id,
        )
        residual = started.get("manager_residual")
        found = _link_json(key, started, request.app.state.factory, team)
        await sync_manager(request, found["manager_task_id"])
        current = await asyncio.to_thread(
            beta(request).get_doc, caller.project.id, BINDING_KIND, key
        )
        if current is not None:
            found = _link_json(key, current.payload, request.app.state.factory, team)
        if residual is not None:
            found["manager_residual"] = residual
        found["manager_state"] = await asyncio.to_thread(
            manager_state, request.app.state.factory, caller.project, found
        )
        return found

    async def change_desired_state(
        request: Request,
        caller: BetaCaller,
        team: FactoryTeam | None,
        binding_id: str,
        desired_state: str,
    ) -> dict[str, Any]:
        from omnigent.factory.beta.slack_manager import manager_state, set_desired_state

        key = parse_id(binding_id)
        if key is None:
            raise _invalid("Give a binding id")
        factory = request.app.state.factory
        target = WatcherTarget(caller.project.id, key, BINDING_KIND)
        changed = await asyncio.to_thread(
            set_desired_state, factory, target, desired_state, actor=caller.user_id
        )
        found = _link_json(key, changed, factory, team)
        if found.get("manager_task_id"):
            await sync_manager(request, found["manager_task_id"])
        found["manager_state"] = await asyncio.to_thread(
            manager_state, request.app.state.factory, caller.project, found
        )
        return found

    @router.post(base + "/links/{binding_id}/pause")
    async def pause_slack_manager(
        request: Request, binding_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Pause this link's watcher, including a replacement being prepared."""
        return await creator_write(request, caller, change_desired_state, binding_id, "paused")

    @router.post(base + "/links/{binding_id}/resume")
    async def resume_slack_manager(
        request: Request, binding_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Resume a usable current watcher without rebuilding it."""
        return await creator_write(request, caller, change_desired_state, binding_id, "active")

    @router.put(base + "/links/{binding_id}/reply-settings")
    async def put_slack_reply_settings(
        request: Request, binding_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Replace this link's reply settings; its watcher keeps running unchanged."""
        return await creator_write(request, caller, save_reply_settings, binding_id)

    async def save_reply_settings(
        request: Request, caller: BetaCaller, team: FactoryTeam | None, binding_id: str
    ) -> dict[str, Any]:
        store, factory = beta(request), request.app.state.factory
        body = await read_reply_settings_body(request, SlackReplySettingsBody)
        key = parse_id(binding_id)
        if key is None:
            raise _invalid("Give a binding id")
        if team is not None and not body.post_as_bot:
            raise _invalid(TEAM_POSTS_AS_BOT)

        def save() -> dict[str, Any] | None:
            # The change applies under the link's row lock, so the last save wins without a retry.
            settings = stored_reply_settings(SLACK, body.model_dump(), team=team)
            if not store.update_claim_metadata(
                caller.project.id, BINDING_KIND, key, settings, claim_kind=CLAIM_KIND
            ):
                return None
            current = store.get_doc(caller.project.id, BINDING_KIND, key)
            if current is None:
                return None
            return _link_json(key, current.payload, factory, team)

        found = await asyncio.to_thread(save)
        if found is None:
            raise OmnigentError("This project has no such Slack link", code=ErrorCode.NOT_FOUND)
        await add_manager_states(request, caller, [(found, None)], team=team)
        return found

    @router.get(base + "/audit")
    async def get_slack_link_audit(
        request: Request,
        caller: BetaCaller = reader,
        days: int = Query(30, ge=1, le=DAY_RANGE_MAX),
        after: str | None = Query(None, max_length=64),
        limit: int = Query(50, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        """The project's link changes over the last *days* days, oldest first."""
        factory = request.app.state.factory
        team = await asyncio.to_thread(require_factory_team, factory, caller.project)
        require_creator_controls(caller, team)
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
