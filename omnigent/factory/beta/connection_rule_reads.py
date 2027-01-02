"""Read connection rules with batched, side-effect-free health; save, change and retire them."""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
from typing import Annotated, Any, TypeGuard

from fastapi import APIRouter, Depends, Query, Request
from pydantic import ConfigDict, Field, StrictBool, StrictInt, StrictStr, model_validator

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.beta.connection_rules import (
    NUMERIC_SOURCE_IDS,
    SOURCE_ID_FIELDS,
    ConnectionAccountRef,
    ConnectionRule,
    ConnectionRuleStore,
    ConnectionRuleUnreadableError,
    connection_owner,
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
from omnigent.factory.beta.routes import BetaCaller, BetaGate, creator_write, owner_scope
from omnigent.factory.beta.rule_watcher import (
    retire_rule,
    rule_id,
    rule_payload,
    rule_target,
    save_rule,
    saved_watcher,
)
from omnigent.factory.beta.slack_link import (
    check_manager_host,
    manager_agent,
    manager_agent_resolver,
    sync_manager,
)
from omnigent.factory.beta.slack_manager import (
    ensure_manager,
    manager_lead_started,
    set_desired_state,
    watcher_configuration,
)
from omnigent.factory.beta.source_access import supported_instance
from omnigent.factory.beta.store import BetaRevisionConflictError
from omnigent.factory.beta.watcher_health import (
    WatcherHealth,
    health_view,
    observed_watcher_health,
    unsupported_watcher,
    watcher_session_label_keys,
)
from omnigent.factory.connectors.types import RuleProvider
from omnigent.factory.managed_tasks import (
    LIVE_RULE_PROVIDERS,
    PROVIDERS,
    ConnectionProvider,
    lead_not_started_reason,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.slack_trigger import ManagerPlacement
from omnigent.factory.team import FactoryTeam, project_team
from omnigent.factory.ticket_store import parse_id
from omnigent.inner._subprocess_lifecycle import await_joined
from omnigent.server.routes.scheduled_task_permissions import scheduled_tasks_with_grants
from omnigent.server.scheduled.fire import check_continued_session
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore
from omnigent.util.uuid import InvalidUuidError

_logger = logging.getLogger(__name__)

PAGE_SIZE = 50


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
    name_field = PROVIDERS[rule.provider].source_name
    value = rule.source_scope.get(name_field) if name_field is not None else None
    label = value if isinstance(value, str) and value else rule.scope_key
    if (
        "@" in label
        or "://" in label
        or label == rule.account_ref.connection_ref
        or label == rule.account_ref.principal_user_id
    ):
        return rule.provider.title()
    return label


def rule_view(
    rule: ConnectionRule,
    health: WatcherHealth,
    *,
    can_manage: bool,
    factory: FactoryRuntime,
    team: FactoryTeam | None,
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
        "health": health_view(health, can_manage=can_manage),
        "can_manage": can_manage,
        **reply_view(provider, rule.extra, factory, team),
    }
    if can_manage:
        result.update(
            provider_instance=rule.provider_instance,
            source_scope=rule.source_scope,
            filters=rule.filters,
            destination={"kind": "lead", "stage_id": None},
            destination_project_id=rule.project_id,
            revision=rule.revision,
            account_user_id=rule.account_ref.principal_user_id,
        )
    return result


def _views(
    request: Request, caller: BetaCaller, rules: list[ConnectionRule], team: FactoryTeam | None
) -> list[dict[str, Any]]:
    """Read each page's observations in a fixed number of batched queries; *team* is the one
    the request read."""
    # An empty page's team is None because it wasn't read, not because the project is personal.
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
    label_keys = watcher_session_label_keys()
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
    lead_started = manager_lead_started(factory, caller.project)
    # The request's team decides who manages rules and whether replies post as the bot.
    can_manage = caller.has_creator_controls(team)
    result = []
    for rule in rules:
        task = tasks.get(rule.manager_task_id) if rule.manager_task_id else None
        payload, target = rule_payload(rule), rule_target(rule)
        built = watcher_configuration(target, payload)
        health = observed_watcher_health(
            PROVIDERS[rule.provider],
            payload,
            task,
            target=target,
            session=sessions.get,
            session_grants=lambda session: (
                (grants.get(session.id, []), None)
                if batched
                else permissions.list_direct_for_session(session.id, limit=2)
                if permissions is not None
                else None
            ),
            # For the SQL store, the exact direct owner grant is the owner access check.
            session_problem=lambda task, session: check_continued_session(
                task,
                session,
                permission_store=None if batched else permissions,
                host_store=None,
                agents_by_id=agents,
                hosts_by_id=hosts,
            ),
            task_has_grants=shared_tasks.__contains__,
            lead_started=lambda: lead_started,
            configuration=built and built[1],
            can_manage=can_manage,
        )
        result.append(rule_view(rule, health, can_manage=can_manage, factory=factory, team=team))
    return result


class RuleBody(ReplySettingsBody):
    """A new rule. The Owner fields come from the caller, so any in the body are ignored."""

    model_config = ConfigDict(extra="ignore")

    allow_lead_reply: StrictBool = ALLOW_LEAD_REPLY_DEFAULT
    ask_ticket_link: StrictBool = False
    request_key: str = Field(min_length=1, max_length=64)
    provider: RuleProvider
    provider_instance: str = Field(min_length=1, max_length=255)
    source_scope: dict[str, StrictStr | StrictInt] = Field(max_length=8)
    #: The Owner's provider account for this source; the watcher verifies its access.
    connection_ref: str = Field(min_length=1, max_length=255)
    events: list[Annotated[str, Field(max_length=64)]] = Field(min_length=1, max_length=8)
    #: Stable ids that narrow every event, such as the author of an opened issue.
    filters: dict[Annotated[StrictStr, Field(max_length=64)], StrictStr] = Field(
        default_factory=dict, max_length=8
    )

    @model_validator(mode="after")
    def _watchable(self) -> RuleBody:
        """Refuse, by name, a filter the provider's rules can't take. The save refuses an event
        they can't watch with its 409, as it always has."""
        provider = PROVIDERS[self.provider]
        refusal = provider.rule_refusal(self.events, self.filters)
        if refusal is not None and provider.rule_refusal(self.events, {}) is None:
            raise ValueError(refusal)
        return self


def _new_rule(caller: BetaCaller, body: RuleBody, now: int) -> ConnectionRule:
    """The rule *body* asks for on one source, keyed by that source's stable id alone, with
    the fields its items' URLs need."""
    provider = PROVIDERS[body.provider]
    id_field = SOURCE_ID_FIELDS[body.provider]
    names = (id_field, provider.source_name, *provider.url_scope_fields)
    scope = {name: body.source_scope[name] for name in names if name in body.source_scope}
    for name, pattern in provider.url_scope_fields.items():
        value = scope.get(name)
        if value is not None and not (isinstance(value, str) and re.fullmatch(pattern, value)):
            raise OmnigentError(
                f"Give the source's {name} as {provider.name} writes it",
                code=ErrorCode.INVALID_INPUT,
            )
    scope_key = source_scope_key(body.provider, scope)
    if (
        scope_key is None
        or (body.provider in NUMERIC_SOURCE_IDS and type(scope[id_field]) is not int)
        or not supported_instance(body.provider, body.provider_instance)
    ):
        raise OmnigentError(
            "Give the source's instance and stable id", code=ErrorCode.INVALID_INPUT
        )
    settings = {"allow_lead_reply": body.allow_lead_reply, "ask_ticket_link": body.ask_ticket_link}
    # The owner disclosure checks the rule's principal against.
    owner = connection_owner(caller.project).id
    if owner is None:
        # An ownerless project on a multi-user server, which the owner gate already refuses.
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    return ConnectionRule(
        id=rule_id(caller.project.id, body.provider_instance, scope_key),
        project_id=caller.project.id,
        provider=body.provider,
        provider_instance=body.provider_instance,
        source_scope=scope,
        scope_key=scope_key,
        account_ref=ConnectionAccountRef(body.connection_ref, owner),
        events=list(dict.fromkeys(body.events)),
        filters=dict(body.filters),
        desired_state="active",
        revision=1,
        created_by=owner,
        created_at=now,
        request_key=body.request_key,
        extra=stored_reply_settings(provider, settings),
    )


async def _placement(
    request: Request,
    caller: BetaCaller,
    payload: dict[str, Any] | None,
    provider: ConnectionProvider,
    team: FactoryTeam | None,
) -> ManagerPlacement:
    """Beside the Lead, as a Slack link's manager runs; refused before anything is written."""
    placement = await check_manager_host(request, caller, payload, team=team)
    if placement is None:
        raise OmnigentError(lead_not_started_reason(provider), code=ErrorCode.CONFLICT)
    if placement.execution_target == "managed_sandbox":
        raise OmnigentError(
            f"A {provider.name} watcher can't run beside a sandbox Lead yet",
            code=ErrorCode.CONFLICT,
        )
    return placement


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
    """Register the rule routes; a rule's watcher changes only through Slack's own steps."""
    reader = Depends(gate.project())
    base = "/v1/projects/{project_id}/connections/rules"

    async def views(
        request: Request, caller: BetaCaller, rules: list[ConnectionRule], team: FactoryTeam | None
    ) -> list[dict[str, Any]]:
        # Health reads the owner's watchers, so a reader's request uses the owner's scope.
        with await owner_scope(request, caller, bool(rules)):
            return await asyncio.to_thread(_views, request, caller, rules, team)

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
        # Read once for the page, and not at all for an empty one.
        team = None
        if page.items:
            team = await asyncio.to_thread(project_team, request.app.state.factory, caller.project)
        return {
            "object": "list",
            "data": await views(request, caller, page.items, team),
            "next_cursor": page.next_cursor,
            # The providers whose rules this server saves and starts.
            "live_providers": list(LIVE_RULE_PROVIDERS),
        }

    @router.get(base + "/{rule_id}")
    async def get_connection_rule(
        request: Request, rule_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """One rule; a rule the list would skip as unreadable is not found here either."""
        rules = ConnectionRuleStore(request.app.state.factory.beta)
        rule = await asyncio.to_thread(_read_rule, rules, caller.project.id, rule_id)
        team = await asyncio.to_thread(project_team, request.app.state.factory, caller.project)
        return (await views(request, caller, [rule], team))[0]

    async def rule_view_after(
        request: Request, caller: BetaCaller, team: FactoryTeam | None, rule_id: str
    ) -> dict[str, Any]:
        rules = ConnectionRuleStore(request.app.state.factory.beta)
        rule = await asyncio.to_thread(_read_rule, rules, caller.project.id, rule_id)
        if rule.manager_task_id:
            await sync_manager(request, rule.manager_task_id)
        return (await views(request, caller, [rule], team))[0]

    @router.post(base)
    async def save_connection_rule(
        request: Request, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Save a rule once per source and start its watcher beside the Lead."""
        return await creator_write(request, caller, save_new_rule)

    async def save_new_rule(
        request: Request, caller: BetaCaller, team: FactoryTeam | None
    ) -> dict[str, Any]:
        body = await read_reply_settings_body(
            request, RuleBody, limit=CONNECTION_RULE_MAX_BYTES, action="Connection rule"
        )
        factory = request.app.state.factory
        rule = _new_rule(caller, body, int(factory.beta.now()))
        provider = PROVIDERS[rule.provider]
        unknown = provider.rule_refusal(rule.events, {})
        if (
            unknown is not None
            or watcher_configuration(rule_target(rule), rule_payload(rule)) is None
        ):
            raise OmnigentError(unknown or unsupported_watcher(provider), code=ErrorCode.CONFLICT)
        placement: ManagerPlacement | None = None
        agent: tuple[str, tuple[str, ...]] | None = None
        # As Slack's link save does, a retry whose watcher's task still exists checks no host.
        if not await asyncio.to_thread(saved_watcher, factory, rule):
            placement = await _placement(request, caller, None, provider, team)
            # The agent check Slack's watcher makes, before the rule or its task is stored.
            agent = await manager_agent(request, caller, placement, provider)

        handler = asyncio.current_task()

        async def save_and_register() -> dict[str, Any]:
            try:
                await factory.slack_manager_executor.run(
                    save_rule,
                    factory,
                    caller.project,
                    rule,
                    agent,
                    placement,
                    team,
                    caller.user_id,
                )
                return await rule_view_after(request, caller, team, rule.id)
            except Exception:
                # The join waits for a cancelled request's save but drops its error.
                if handler is not None and handler.cancelling():
                    _logger.warning(
                        "A rule save failed after its request was cancelled", exc_info=True
                    )
                raise

        # A request cancelled during the save waits for it, so its watcher is still registered.
        return await await_joined(save_and_register())

    @router.post(base + "/{rule_id}/repair")
    async def repair_connection_rule(
        request: Request, rule_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Rebuild the rule's watcher beside the Lead, as a Slack link's Repair does."""
        return await creator_write(request, caller, repair_rule, rule_id)

    async def repair_rule(
        request: Request, caller: BetaCaller, team: FactoryTeam | None, rule_id: str
    ) -> dict[str, Any]:
        factory = request.app.state.factory
        rules = ConnectionRuleStore(factory.beta)
        rule = await asyncio.to_thread(_read_rule, rules, caller.project.id, rule_id)
        provider = PROVIDERS[rule.provider]
        placement = await _placement(request, caller, rule_payload(rule), provider, team)

        async def repair_and_register() -> dict[str, Any]:
            await factory.slack_manager_executor.run(
                ensure_manager,
                factory,
                caller.project,
                rule_target(rule),
                manager_agent_resolver(request, caller, placement, provider),
                placement=placement,
                team=team,
                actor=caller.user_id,
            )
            return await rule_view_after(request, caller, team, rule.id)

        # A request cancelled during the Repair waits for it, so its watcher is still registered.
        return await await_joined(repair_and_register())

    async def change_desired_state(
        request: Request,
        caller: BetaCaller,
        team: FactoryTeam | None,
        rule_id: str,
        desired_state: str,
    ) -> dict[str, Any]:
        factory = request.app.state.factory
        rules = ConnectionRuleStore(factory.beta)
        rule = await asyncio.to_thread(_read_rule, rules, caller.project.id, rule_id)

        async def change_and_register() -> dict[str, Any]:
            await asyncio.to_thread(
                set_desired_state,
                factory,
                rule_target(rule),
                desired_state,
                team=team,
                actor=caller.user_id,
            )
            return await rule_view_after(request, caller, team, rule.id)

        return await await_joined(change_and_register())

    @router.post(base + "/{rule_id}/pause")
    async def pause_connection_rule(
        request: Request, rule_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Pause the rule's watcher, including a replacement being prepared."""
        return await creator_write(request, caller, change_desired_state, rule_id, "paused")

    @router.post(base + "/{rule_id}/resume")
    async def resume_connection_rule(
        request: Request, rule_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Resume a usable current watcher without rebuilding it."""
        return await creator_write(request, caller, change_desired_state, rule_id, "active")

    @router.delete(base + "/{rule_id}")
    async def delete_connection_rule(
        request: Request, rule_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Retire the rule's watcher, then delete the rule."""
        return await creator_write(request, caller, delete_rule, rule_id)

    async def delete_rule(
        request: Request, caller: BetaCaller, team: FactoryTeam | None, rule_id: str
    ) -> dict[str, Any]:
        factory = request.app.state.factory
        rules = ConnectionRuleStore(factory.beta)
        rule = await asyncio.to_thread(_read_rule, rules, caller.project.id, rule_id)

        async def retire_and_unregister() -> None:
            removed = await asyncio.to_thread(
                retire_rule, factory, rule, team=team, actor=caller.user_id
            )
            factory.queue_usage(
                "connection.removed",
                project_id=caller.project.id,
                user_id=caller.user_id,
                author="person",
                props={"provider": rule.provider},
            )
            if removed:
                await sync_manager(request, removed, removed=True)

        # A request cancelled during the Delete waits for it, so its timer is still removed.
        await await_joined(retire_and_unregister())
        return {"object": "connection_rule", "id": rule.id, "deleted": True}

    @router.put(base + "/{rule_id}/reply-settings")
    async def put_connection_rule_reply_settings(
        request: Request, rule_id: str, caller: BetaCaller = reader
    ) -> dict[str, Any]:
        """Replace the rule's reply settings; its watcher keeps running unchanged."""
        return await creator_write(request, caller, save_rule_reply_settings, rule_id)

    async def save_rule_reply_settings(
        request: Request, caller: BetaCaller, team: FactoryTeam | None, rule_id: str
    ) -> dict[str, Any]:
        body = await read_reply_settings_body(request, ReplySettingsBody)
        rules = ConnectionRuleStore(request.app.state.factory.beta)

        def save() -> ConnectionRule:
            rule = _read_rule(rules, caller.project.id, rule_id)
            settings = stored_reply_settings(PROVIDERS[rule.provider], body.model_dump())
            saved = rules.put_reply_settings(rule, settings)
            if saved is None:
                raise _missing()
            return saved

        try:
            rule = await asyncio.to_thread(save)
        except BetaRevisionConflictError:
            # Read the rule again once; a second conflict answers 409.
            rule = await asyncio.to_thread(save)
        return (await views(request, caller, [rule], team))[0]
