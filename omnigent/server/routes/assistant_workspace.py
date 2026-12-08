"""Otto's workspace routes: projects, Needs you, flags, snoozes and notifications.

Person routes (``/v1/assistant/notifications``, ``/v1/assistant/needs-you/{id}/snooze|dismiss``,
``/v1/assistant/rules`` and ``/v1/assistant/suggestions/{id}/snooze|dismiss``) refuse
agent calls. Agent routes live under ``/v1/assistant/agent/`` and serve the tools Otto calls. Each
checks that the caller is the owner's Otto session and reads only what the owner can read.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request

from omnigent.db.utils import now_epoch
from omnigent.server.assistant_metrics import (
    FLAG_OUTCOME_EVENTS,
    FLAG_RAISED,
    NEEDS_YOU_SNOOZED,
    assistant_metrics,
    item_key,
    item_kind,
    notification_change,
    record_assistant_event,
    record_assistant_event_async,
)
from omnigent.server.assistant_needs_you import (
    add_flag,
    dismiss_item,
    owner_needs_you,
    remove_flag,
    resolve_flag_target,
    snooze_item,
    undismiss_item,
)
from omnigent.server.assistant_project_reads import (
    PAGE_DEFAULT,
    PAGE_MAX,
    fenced_read,
    overview,
    project_view,
    resolve_project,
)
from omnigent.server.assistant_rules import (
    add_rule,
    delete_rule,
    edit_rule,
    rules_view,
    set_suggestion_state,
)
from omnigent.server.assistant_sessions import set_assistant_label
from omnigent.server.assistant_settings import (
    NOTIFICATIONS_KEY,
    PERMISSION_MODE_KEY,
    assistant_permission_mode,
    flag_id,
    flags_of,
    merge_notifications,
    notifications_settings,
    parse_suggestion_id,
    validate_flag_body,
    validate_item_id,
    validate_notifications,
    validate_permission_mode,
    validate_rule_body,
    validate_rule_edit,
    validate_rule_id,
    validate_snooze,
    validate_unflag,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.needs_you import NEEDS_YOU_LIMIT_DEFAULT, NEEDS_YOU_LIMIT_MAX
from omnigent.server.routes._assistant_authority import (
    agent_assistant,
    assistant_feature_gate,
    person_owner,
)
from omnigent.stores import ConversationStore, PermissionStore, ProjectStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.file_store import FileStore
from omnigent.stores.project_ticket_store import ProjectTicketStore
from omnigent.telemetry.surface import resolve_client_surface

_PROJECT_REFERENCE_MAX_CHARS = 200
_CURSOR_MAX_CHARS = 200
_ID_MAX_CHARS = 200


def create_assistant_workspace_router(
    *,
    conversations: ConversationStore,
    permissions: PermissionStore | None,
    profiles: AssistantProfileStore,
    project_store: ProjectStore,
    ticket_store: ProjectTicketStore,
    file_store: FileStore,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """Build Otto's workspace routes (mounted under ``/v1``).

    :param conversations: Sessions the reads and flag targets are checked against.
    :param permissions: Session permissions; ``None`` when sign-in is off.
    :param profiles: The per-person settings: notifications, flags and snoozes.
    :param project_store: The projects a person owns or is shared on.
    :param ticket_store: The feature board's tickets.
    :param file_store: Files kept on the feature board.
    :param auth_provider: Auth provider; ``None`` when auth is off.
    """
    router = APIRouter(dependencies=[Depends(assistant_feature_gate)])

    def factory_of(request: Request) -> Any:
        return getattr(request.app.state, "factory", None)

    async def set_notifications(
        request: Request, owner: str, body: Any, *, surface: str
    ) -> dict[str, Any]:
        changes = validate_notifications(body)
        if not changes:
            return notifications_settings(await asyncio.to_thread(profiles.get_settings, owner))
        before: dict[str, Any] = {}

        def change(settings: dict[str, Any]) -> dict[str, Any]:
            before.update(notifications_settings(settings))
            return {**settings, NOTIFICATIONS_KEY: merge_notifications(settings, changes)}

        stored = await asyncio.to_thread(profiles.update_settings, owner, change)
        after = notifications_settings(stored)
        recorded = notification_change(before, after)
        if recorded is not None:
            name, props = recorded
            await record_assistant_event_async(
                request.app, name, owner, surface=surface, props=props
            )
        return after

    @router.get("/assistant/notifications")
    async def read_notifications(request: Request) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        settings = await asyncio.to_thread(profiles.get_settings, owner)
        return notifications_settings(settings)

    @router.patch("/assistant/notifications")
    async def patch_notifications(
        request: Request, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        return await set_notifications(
            request, owner, body, surface=resolve_client_surface(request.headers)
        )

    @router.get("/assistant/permission-mode")
    async def read_permission_mode(request: Request) -> dict[str, str]:
        """The permission mode the person picked for Otto's own session."""
        _, owner = person_owner(request, auth_provider)
        settings = await asyncio.to_thread(profiles.get_settings, owner)
        return {"mode": assistant_permission_mode(settings)}

    @router.patch("/assistant/permission-mode")
    async def patch_permission_mode(
        request: Request, body: Annotated[Any, Body()]
    ) -> dict[str, str]:
        """Pick how Otto's own session asks. Only the person may; Otto and other agents can't.

        ``auto`` lets Otto's routine changes, such as creating an automation, go ahead as in a
        session the person started in a mode that doesn't ask. Its sub-agents and the sessions
        it starts keep asking.
        """
        _, owner = person_owner(request, auth_provider)
        mode = validate_permission_mode(body)

        def change(settings: dict[str, Any]) -> dict[str, Any]:
            return {**settings, PERMISSION_MODE_KEY: mode}

        await asyncio.to_thread(profiles.update_settings, owner, change)
        profile = await asyncio.to_thread(profiles.get, owner)
        if profile is not None and profile.session_id is not None:
            await asyncio.to_thread(
                lambda: set_assistant_label(
                    conversations, profile.session_id, owner, permission_mode=mode
                )
            )
        return {"mode": mode}

    @router.post("/assistant/needs-you/{item_id:path}/snooze")
    async def snooze(
        request: Request, item_id: str, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        item = validate_item_id(item_id)
        now = now_epoch()
        until, choice = validate_snooze(body, now=now)
        snoozed = await asyncio.to_thread(
            snooze_item, profiles, owner, item, until=until, choice=choice, now=now
        )
        await record_assistant_event_async(
            request.app,
            NEEDS_YOU_SNOOZED,
            owner,
            surface=resolve_client_surface(request.headers),
            subject_id=item_key(item),
            props={"kind": item_kind(item), "choice": choice},
        )
        return snoozed

    @router.post("/assistant/needs-you/{item_id:path}/dismiss")
    async def dismiss(request: Request, item_id: str) -> dict[str, Any]:
        """Hide a Needs-you item for good, until its ticket or session asks something new."""
        _, owner = person_owner(request, auth_provider)
        item = validate_item_id(item_id)
        return await asyncio.to_thread(dismiss_item, profiles, owner, item, now=now_epoch())

    @router.delete("/assistant/needs-you/{item_id:path}/dismiss")
    async def undismiss(request: Request, item_id: str) -> dict[str, Any]:
        """Bring a dismissed Needs-you item back."""
        _, owner = person_owner(request, auth_provider)
        item = validate_item_id(item_id)
        return await asyncio.to_thread(undismiss_item, profiles, owner, item)

    @router.post("/assistant/suggestions/{suggestion:path}/snooze")
    async def snooze_suggestion(
        request: Request, suggestion: str, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        parse_suggestion_id(suggestion)
        now = now_epoch()
        until, _choice = validate_snooze(body, now=now)
        return await asyncio.to_thread(
            set_suggestion_state,
            profiles,
            owner,
            suggestion,
            state="snoozed",
            until=until,
            now=now,
        )

    @router.post("/assistant/suggestions/{suggestion:path}/dismiss")
    async def dismiss_suggestion(request: Request, suggestion: str) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        parse_suggestion_id(suggestion)
        return await asyncio.to_thread(
            set_suggestion_state,
            profiles,
            owner,
            suggestion,
            state="dismissed",
            until=None,
            now=now_epoch(),
        )

    @router.get("/assistant/rules")
    async def read_rules(request: Request) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        settings = await asyncio.to_thread(profiles.get_settings, owner)
        return rules_view(settings, now_epoch())

    @router.post("/assistant/rules")
    async def create_rule(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        fields = validate_rule_body(body)
        return await asyncio.to_thread(add_rule, profiles, owner, fields, now=now_epoch())

    @router.patch("/assistant/rules/{rule_id}")
    async def change_rule(
        request: Request, rule_id: str, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        rule = validate_rule_id(rule_id)
        text = validate_rule_edit(body)
        return await asyncio.to_thread(edit_rule, profiles, owner, rule, text, now=now_epoch())

    @router.delete("/assistant/rules/{rule_id}")
    async def forget_rule(request: Request, rule_id: str) -> dict[str, Any]:
        _, owner = person_owner(request, auth_provider)
        await asyncio.to_thread(delete_rule, profiles, owner, validate_rule_id(rule_id))
        return {"deleted": True}

    @router.get("/assistant/agent/overview")
    async def agent_overview(request: Request) -> dict[str, Any]:
        user_id, _, _ = await agent_assistant(
            request,
            "Reading the overview",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        return await asyncio.to_thread(
            overview,
            user_id,
            project_store=project_store,
            ticket_store=ticket_store,
            conversation_store=conversations,
            factory=factory_of(request),
        )

    @router.get("/assistant/agent/project")
    async def agent_project(
        request: Request,
        project: str = Query(min_length=1, max_length=_PROJECT_REFERENCE_MAX_CHARS),
        view: str = Query(max_length=20),
        ticket_id: str | None = Query(default=None, max_length=_ID_MAX_CHARS),
        stage_id: str | None = Query(default=None, max_length=_ID_MAX_CHARS),
        cursor: str | None = Query(default=None, max_length=_CURSOR_MAX_CHARS),
        limit: int = Query(default=PAGE_DEFAULT, ge=1, le=PAGE_MAX),
    ) -> dict[str, Any]:
        user_id, _, _ = await agent_assistant(
            request,
            "Reading a project",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        factory = factory_of(request)

        def read() -> dict[str, Any]:
            target = resolve_project(
                project, user_id=user_id, project_store=project_store, factory=factory
            )
            return project_view(
                target,
                view,
                ticket_store=ticket_store,
                project_store=project_store,
                file_store=file_store,
                factory=factory,
                ticket_id=ticket_id,
                stage_id=stage_id,
                cursor=cursor,
                limit=limit,
            )

        return await asyncio.to_thread(read)

    @router.get("/assistant/agent/needs-you")
    async def agent_needs_you(
        request: Request,
        limit: int = Query(default=NEEDS_YOU_LIMIT_DEFAULT, ge=1, le=NEEDS_YOU_LIMIT_MAX),
    ) -> dict[str, Any]:
        user_id, owner, _ = await agent_assistant(
            request,
            "Reading Needs you",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        page = await asyncio.to_thread(
            owner_needs_you,
            user_id,
            owner=owner,
            project_store=project_store,
            ticket_store=ticket_store,
            conversation_store=conversations,
            factory=factory_of(request),
            profiles=profiles,
            limit=limit,
            now=now_epoch(),
            # Otto reads the same list the person sees, mailbox items included.
            assistant_mail=getattr(
                getattr(request.app.state, "assistant_mailbox", None), "store", None
            ),
            metrics=assistant_metrics(request.app),
        )
        return {
            "object": "assistant.needs_you",
            "has_more": page.has_more,
            "is_complete": page.is_complete,
            "content": fenced_read({"items": [item.view() for item in page.items]}),
        }

    @router.post("/assistant/agent/flags")
    async def agent_flag(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        user_id, owner, _ = await agent_assistant(
            request,
            "Flagging for Needs you",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        kind, ref_id, project_ref, reason = validate_flag_body(body)
        factory = factory_of(request)
        now = now_epoch()

        def flag() -> dict[str, Any]:
            project_id, target_id = resolve_flag_target(
                kind,
                ref_id,
                project_ref,
                user_id=user_id,
                project_store=project_store,
                ticket_store=ticket_store,
                conversation_store=conversations,
                permission_store=permissions,
                factory=factory,
            )
            item_id = flag_id(kind, target_id)
            already_flagged = any(
                existing.get("id") == item_id
                for existing in flags_of(profiles.get_settings(owner))
            )
            record = add_flag(
                profiles,
                owner,
                kind=kind,
                ref_id=target_id,
                project_id=project_id,
                reason=reason,
                now=now,
            )
            if not already_flagged:
                record_assistant_event(
                    request.app,
                    FLAG_RAISED,
                    owner,
                    surface="agent",
                    subject_id=item_key(record.id),
                )
            return {
                "object": "assistant.flag",
                "id": record.id,
                "kind": record.kind,
                "ref_id": record.ref_id,
                "project_id": record.project_id,
                "reason": record.reason,
            }

        return await asyncio.to_thread(flag)

    @router.post("/assistant/agent/unflag")
    async def agent_unflag(request: Request, body: Annotated[Any, Body()]) -> dict[str, Any]:
        _, owner, _ = await agent_assistant(
            request,
            "Unflagging",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        item_id, outcome = validate_unflag(body)
        await asyncio.to_thread(remove_flag, profiles, owner, item_id)
        await record_assistant_event_async(
            request.app,
            FLAG_OUTCOME_EVENTS[outcome],
            owner,
            surface="agent",
            subject_id=item_key(item_id),
        )
        return {"object": "assistant.unflag", "id": item_id, "outcome": outcome}

    @router.patch("/assistant/agent/notifications")
    async def agent_set_notifications(
        request: Request, body: Annotated[Any, Body()]
    ) -> dict[str, Any]:
        _, owner, _ = await agent_assistant(
            request,
            "Changing notification settings",
            auth_provider=auth_provider,
            conversations=conversations,
            permissions=permissions,
        )
        return await set_notifications(request, owner, body, surface="agent")

    return router
