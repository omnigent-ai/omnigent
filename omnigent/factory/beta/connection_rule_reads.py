"""Read connection rules with batched, side-effect-free health; save rules and reply settings."""

from __future__ import annotations

import asyncio
import itertools
import logging
import uuid
from dataclasses import replace
from typing import Any, Literal, TypeGuard

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.connection_rules import (
    ConnectionAccountRef,
    ConnectionRule,
    ConnectionRuleStore,
    ConnectionRuleUnreadableError,
    source_scope_key,
)
from omnigent.factory.beta.kinds import CONNECTION_RULE_MAX_BYTES
from omnigent.factory.beta.reply_settings import (
    ALLOW_LEAD_REPLY_DEFAULT,
    ReplySettingsBody,
    read_reply_settings_body,
    reply_view,
    stored_reply_settings,
)
from omnigent.factory.beta.routes import BetaCaller, BetaGate, owner_scope
from omnigent.factory.beta.rule_watcher import ISSUE_OPENED, start_rule_watcher
from omnigent.factory.beta.slack_link import manager_operation_expired, sync_manager
from omnigent.factory.beta.slack_manager import manager_lead_started
from omnigent.factory.beta.store import BetaRevisionConflictError
from omnigent.factory.beta.watcher_health import (
    STARTUP_LABEL_KEYS,
    WatcherHealth,
    watcher_health,
    watcher_session_usable,
)
from omnigent.factory.connectors.types import RuleProvider
from omnigent.factory.managed_tasks import PROVIDERS, WatcherTarget
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.session_messaging import MANAGER_TARGET_LABEL
from omnigent.factory.slack_trigger import ManagerPlacement
from omnigent.factory.ticket_store import parse_id
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.proactive_agent import reject_proactive_agent_id
from omnigent.server.routes._session_create_validation import validate_session_agent
from omnigent.server.routes.scheduled_task_permissions import (
    scheduled_task_owner_id,
    scheduled_tasks_with_grants,
)
from omnigent.server.scheduled.fire import check_continued_session, continued_session_label_keys
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore
from omnigent.util.uuid import InvalidUuidError

_logger = logging.getLogger(__name__)

PAGE_SIZE = 50
#: A rule id is derived from its project and source, so one source holds one rule.
_RULE_ID_NAMESPACE = uuid.UUID("8f3b6a52-0c4e-4d7a-9b1e-5d2c7e9a4f61")


def batch_session_permissions(
    store: PermissionStore | None,
) -> TypeGuard[SqlAlchemyPermissionStore]:
    """Whether batched direct grant rows mean exactly what this store's per-session reads do."""
    return isinstance(store, SqlAlchemyPermissionStore) and all(
        getattr(type(store), name) is getattr(SqlAlchemyPermissionStore, name)
        for name in (
            "list_direct_for_session",
            "list_for_session",
            "list_direct_for_sessions_limited",
            "get",
            "check_access",
        )
    )


def source_label(rule: ConnectionRule) -> str:
    """A display name for the rule's source that never shows account data."""
    label = rule.scope_key
    for key in ("label", "name", "project", "repository", "team", "service"):
        value = rule.source_scope.get(key)
        if isinstance(value, str) and value:
            label = value
            break
    if (
        "@" in label
        or "://" in label
        or label == rule.account_ref.connection_ref
        or label == rule.account_ref.principal_user_id
    ):
        return rule.provider.title()
    return label


def rule_view(
    rule: ConnectionRule, health: WatcherHealth, *, can_manage: bool, factory: FactoryRuntime
) -> dict[str, Any]:
    """Allowlist stored rule fields: the project owner's full view or every other reader's."""
    provider = PROVIDERS[rule.provider]
    # `destination`, `post_ticket_link` and the owner's `destination_project_id` are
    # deprecated fixed values for older clients; remove them in 0.29.0.
    result: dict[str, Any] = {
        "object": "project.connection_rule",
        "id": rule.id,
        "project_id": rule.project_id,
        "provider": rule.provider,
        "source_label": source_label(rule),
        "events": list(rule.events),
        "destination": {"kind": "lead"},
        "desired_state": rule.desired_state,
        "post_ticket_link": False,
        "health": {"state": health.state},
        "can_manage": can_manage,
        **reply_view(provider, rule.extra, factory),
    }
    if can_manage:
        result.update(
            provider_instance=rule.provider_instance,
            source_scope=rule.source_scope,
            filters=rule.filters,
            destination={"kind": "lead", "stage_id": None},
            destination_project_id=rule.project_id,
            revision=rule.revision,
            health={"state": health.state, "action": health.action, "reason": health.reason},
            account_user_id=rule.account_ref.principal_user_id,
        )
    return result


def _views(
    request: Request, caller: BetaCaller, rules: list[ConnectionRule]
) -> list[dict[str, Any]]:
    """Read each page's observations in a fixed number of batched queries."""
    if not rules:
        return []
    factory = request.app.state.factory
    tasks_store: ScheduledTaskStore | None = factory.slack_manager_tasks()
    task_ids = list(dict.fromkeys(rule.manager_task_id for rule in rules if rule.manager_task_id))
    tasks = tasks_store.get_many(task_ids) if tasks_store is not None and task_ids else {}
    session_ids = list(
        dict.fromkeys(task.session_id for task in tasks.values() if task.session_id)
    )
    conversations = factory.conversation_store
    label_keys = (*continued_session_label_keys(), MANAGER_TARGET_LABEL, *STARTUP_LABEL_KEYS)
    sessions: dict[str, Conversation] = {}
    if conversations is not None:
        # Sessions times label keys stay within the 500-key limit of one statement.
        for chunk in itertools.batched(session_ids, 500 // len(label_keys)):
            sessions.update(conversations.get_conversations(list(chunk), label_keys=label_keys))
    permissions = factory.slack_manager_permissions
    shared_tasks = scheduled_tasks_with_grants(permissions, list(tasks))
    batched = batch_session_permissions(permissions)
    # Two direct grants are enough to tell a sole owner grant from a shared session.
    grants = (
        permissions.list_direct_for_sessions_limited(list(sessions), limit=2)
        if sessions and batched
        else {}
    )
    agent_ids = list(dict.fromkeys(task.agent_id for task in tasks.values() if task.agent_id))
    agents = (
        factory.agent_store.get_many(agent_ids)
        if factory.agent_store is not None and agent_ids
        else {}
    )
    host_store = getattr(request.app.state, "host_store", None)
    host_ids = {session.host_id for session in sessions.values() if session.host_id}
    hosts = host_store.get_hosts(host_ids) if host_store is not None and host_ids else {}
    configured = caller.project.config.get("agent_id")
    # None would skip the agent check; "" matches no agent when none is configured.
    project_agent = (parse_id(configured) if isinstance(configured, str) else None) or ""
    lead_started = manager_lead_started(factory, caller.project)
    # Only the project's owner manages rules; a Manager has the owner's level but not this view.
    can_manage = caller.is_owner
    result = []
    for rule in rules:
        task = tasks.get(rule.manager_task_id) if rule.manager_task_id else None
        session = sessions.get(task.session_id) if task is not None and task.session_id else None
        usable = False
        if task is not None and session is not None:
            # Defaults bind this rule's task and session; each callable runs within the call.
            usable = watcher_session_usable(
                task,
                session,
                target=f"{rule.project_id}:{rule.id}",
                grants=lambda session=session: (
                    (grants.get(session.id, []), None)
                    if batched
                    else permissions.list_direct_for_session(session.id, limit=2)
                    if permissions is not None
                    else None
                ),
                # For the SQL store, the exact direct owner grant is the owner access check.
                problem=lambda task=task, session=session: check_continued_session(
                    task,
                    session,
                    permission_store=None if batched else permissions,
                    host_store=None,
                    agents_by_id=agents,
                    hosts_by_id=hosts,
                ),
            )
        health = watcher_health(
            PROVIDERS[rule.provider],
            # Shallow: an unknown key may nest deeper than asdict can recurse.
            {**rule.extra, **vars(rule), "account_ref": vars(rule.account_ref)},
            task,
            session,
            target=WatcherTarget(rule.project_id, rule.id, "connection_rule"),
            lead_started=lambda: lead_started,
            task_has_grants=task is not None and task.id in shared_tasks,
            session_usable=usable,
            expected_agent=project_agent,
            can_manage=can_manage,
        )
        operation = rule.manager_operation
        if operation is not None and health.state == "needs_repair":
            # A recent start is still in progress, or its same-key retry may finish it.
            if not manager_operation_expired(operation, factory.beta.now()):
                health = WatcherHealth("starting")
        result.append(rule_view(rule, health, can_manage=can_manage, factory=factory))
    return result


#: A GitHub owner and repository name, as the watcher's prompt and first lines carry it.
_GITHUB_REPOSITORY = r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$"


class GitHubSourceScope(BaseModel):
    """A repository by GitHub's stable numeric id, and its name for the watcher to read."""

    model_config = ConfigDict(extra="forbid")

    repository_id: StrictInt = Field(gt=0)
    repository: str = Field(pattern=_GITHUB_REPOSITORY)


class RuleBody(ReplySettingsBody):
    """A new rule. The Owner fields come from the caller, so any in the body are ignored."""

    model_config = ConfigDict(extra="ignore")

    allow_lead_reply: StrictBool = ALLOW_LEAD_REPLY_DEFAULT
    ask_ticket_link: StrictBool = False
    request_key: str = Field(min_length=1, max_length=64)
    provider: Literal["github"]
    provider_instance: Literal["github.com"]
    source_scope: GitHubSourceScope
    #: The Owner's GitHub account for this source; the watcher verifies its access.
    connection_ref: str = Field(min_length=1, max_length=255)
    events: list[Literal["issue_opened"]] = Field(min_length=1, max_length=1)
    filters: dict[str, str] = Field(default_factory=dict, max_length=0)


def _new_rule(caller: BetaCaller, body: RuleBody, now: int) -> ConnectionRule:
    """The rule *body* asks for, keyed by its source's stable id."""
    source_scope = body.source_scope.model_dump()
    scope_key = source_scope_key(body.provider, source_scope)
    if scope_key is None:
        raise OmnigentError("The source needs its stable id", code=ErrorCode.INVALID_INPUT)
    settings = {"allow_lead_reply": body.allow_lead_reply, "ask_ticket_link": body.ask_ticket_link}
    # A single-user server's caller is the local user, as its watchers' owner reads.
    owner = caller.user_id or RESERVED_USER_LOCAL
    source = f"{caller.project.id}/{body.provider_instance}/{scope_key}"
    return ConnectionRule(
        id=uuid.uuid5(_RULE_ID_NAMESPACE, source).hex,
        project_id=caller.project.id,
        provider=body.provider,
        provider_instance=body.provider_instance,
        source_scope=source_scope,
        scope_key=scope_key,
        account_ref=ConnectionAccountRef(body.connection_ref, owner),
        events=[ISSUE_OPENED],
        filters={},
        desired_state="active",
        revision=1,
        created_by=owner,
        created_at=now,
        request_key=body.request_key,
        extra=stored_reply_settings(PROVIDERS[body.provider], settings),
    )


async def _watcher_placement(factory: FactoryRuntime, caller: BetaCaller) -> ManagerPlacement:
    """Beside the Lead's host, as a Slack link's manager is; refused before anything is saved."""
    check = factory.slack_manager_check_host
    if check is None:
        raise OmnigentError("Watcher preparation is unavailable", code=ErrorCode.CONFLICT)
    owner = scheduled_task_owner_id(caller.user_id)
    placement = await check(owner, None, caller.project.id, "connected_host")
    if placement is None:
        raise OmnigentError("Start the Lead, then add the connection", code=ErrorCode.CONFLICT)
    if placement.execution_target == "managed_sandbox":
        raise OmnigentError(
            "A GitHub watcher can't run beside a sandbox Lead yet", code=ErrorCode.CONFLICT
        )
    return placement


def _save_rule(
    factory: FactoryRuntime,
    project: Project,
    rule: ConnectionRule,
    agent_id: str,
    placement: ManagerPlacement,
) -> ConnectionRule:
    """Insert *rule* once per source and start its watcher; a retry gets the stored ones."""
    rules = ConnectionRuleStore(factory.beta)
    try:
        if not rules.put(rule, expected_revision=None):
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    except BetaRevisionConflictError:
        stored = rules.get(rule.project_id, rule.id)
        if stored is None:
            raise OmnigentError(
                "The connection rule changed; retry", code=ErrorCode.CONFLICT
            ) from None
        # The same source under another request key is a second rule, paused or not.
        if stored.request_key != rule.request_key:
            raise OmnigentError(
                "This project already has a rule for that repository", code=ErrorCode.CONFLICT
            ) from None
        rule = stored
    return start_rule_watcher(factory, project, rule, agent_id, placement)


def _missing() -> OmnigentError:
    return OmnigentError("Connection rule not found", code=ErrorCode.NOT_FOUND)


def _read_rule(rules: ConnectionRuleStore, project_id: str, rule_id: str) -> ConnectionRule:
    """The project's rule; a bad id, or a rule the list would skip as unreadable, isn't found."""
    parsed_rule_id = parse_id(rule_id)
    try:
        rule = rules.get(project_id, parsed_rule_id) if parsed_rule_id is not None else None
    except (ConnectionRuleUnreadableError, InvalidUuidError):
        raise _missing() from None
    if rule is None:
        raise _missing()
    return rule


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """Register the rule routes; only saving a new rule starts a watcher."""
    reader = Depends(gate.project())
    owner = Depends(gate.project(owner_only=True))
    base = "/v1/projects/{project_id}/connections/rules"

    async def views(
        request: Request, caller: BetaCaller, rules: list[ConnectionRule]
    ) -> list[dict[str, Any]]:
        # Health reads the owner's watchers, so a reader's request uses the owner's scope.
        with await owner_scope(request, caller, bool(rules)):
            return await asyncio.to_thread(_views, request, caller, rules)

    @router.get(base)
    async def list_connection_rules(
        request: Request,
        caller: BetaCaller = reader,
        provider: RuleProvider | None = None,
        after: str | None = Query(None, max_length=64),
        limit: int = Query(PAGE_SIZE, ge=1, le=PAGE_SIZE),
    ) -> dict[str, Any]:
        """One page of the project's rules in id order, optionally for one provider."""
        page = await asyncio.to_thread(
            ConnectionRuleStore(request.app.state.factory.beta).list_by_project,
            caller.project.id,
            provider=provider,
            after=after,
            limit=limit,
        )
        return {
            "object": "list",
            "data": await views(request, caller, page.items),
            "next_cursor": page.next_cursor,
        }

    @router.get(base + "/{rule_id}")
    async def get_connection_rule(
        request: Request, rule_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """One rule; a rule the list would skip as unreadable is not found here either."""
        rules = ConnectionRuleStore(request.app.state.factory.beta)
        rule = await asyncio.to_thread(_read_rule, rules, caller.project.id, rule_id)
        return (await views(request, caller, [rule]))[0]

    @router.post(base)
    async def save_connection_rule(request: Request, caller: BetaCaller = owner) -> dict[str, Any]:
        """Save a GitHub rule once per repository and start its watcher beside the Lead."""
        body = await read_reply_settings_body(
            request, RuleBody, limit=CONNECTION_RULE_MAX_BYTES, action="Connection rule"
        )
        factory = request.app.state.factory
        rule = _new_rule(caller, body, int(factory.beta.now()))
        configured = caller.project.config.get("agent_id")
        agent_id = parse_id(configured) if isinstance(configured, str) else None
        if agent_id is None:
            raise OmnigentError(
                "Choose the project's agent before adding a connection",
                code=ErrorCode.CONFLICT,
            )
        # Refuse an agent Slack's watcher would refuse, before the rule or its task is stored.
        reject_proactive_agent_id(agent_id)
        agent = await validate_session_agent(
            user_id=caller.user_id,
            agent_id=agent_id,
            agent_store=request.app.state.agent_store,
            permission_store=request.app.state.permission_store,
            conversation_store=factory.conversation_store,
        )
        if agent.name in getattr(request.app.state, "suppressed_agent_names", ()):
            raise OmnigentError(
                "The project agent is disabled. Choose an enabled project agent.",
                code=ErrorCode.CONFLICT,
            )
        placement = await _watcher_placement(factory, caller)

        async def save_and_register() -> ConnectionRule:
            saved = await factory.slack_manager_executor.run(
                _save_rule, factory, caller.project, rule, agent_id, placement
            )
            if saved.manager_task_id is not None:
                # A legacy scheduler loads tasks only at startup; register it as Slack's routes do.
                await sync_manager(request, saved.manager_task_id)
            return saved

        # A request cancelled during the save waits for it, so its watcher is still registered.
        work = asyncio.ensure_future(save_and_register())
        try:
            saved = await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.wait([work])
            if not work.cancelled() and (error := work.exception()) is not None:
                # No request is left to report the failure.
                _logger.warning(
                    "A rule save failed after its request was cancelled", exc_info=error
                )
            raise
        return (await views(request, caller, [saved]))[0]

    @router.put(base + "/{rule_id}/reply-settings")
    async def put_connection_rule_reply_settings(
        request: Request, rule_id: str, caller: BetaCaller = owner
    ) -> dict[str, Any]:
        """Replace the rule's reply settings; its watcher keeps running unchanged."""
        body = await read_reply_settings_body(request, ReplySettingsBody)
        rules = ConnectionRuleStore(request.app.state.factory.beta)

        def save() -> ConnectionRule:
            rule = _read_rule(rules, caller.project.id, rule_id)
            settings = stored_reply_settings(PROVIDERS[rule.provider], body.model_dump())
            saved = replace(rule, revision=rule.revision + 1, extra={**rule.extra, **settings})
            if not rules.put(saved, expected_revision=rule.revision):
                raise _missing()
            return saved

        try:
            rule = await asyncio.to_thread(save)
        except BetaRevisionConflictError:
            # Read the rule again once; a second conflict answers 409.
            rule = await asyncio.to_thread(save)
        return (await views(request, caller, [rule]))[0]
