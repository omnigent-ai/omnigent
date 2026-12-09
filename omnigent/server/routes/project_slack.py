"""Project settings → Slack: link a project to one Slack channel.

Any member can see the link; only the owner, a Manager or a configured product
approver can link, change, disable, enable or unlink it. Linking claims the
channel first: the database refuses a channel another project holds. The
watcher automation is then provisioned for the link (see
:mod:`omnigent.server.slack_provisioning`); disabling pauses it and keeps the
claim, and unlinking deletes it and frees the channel.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.product_approval import lists_user, product_approvers
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.slack_responder import (
    ANSWERING_ROLE_CONFIG_KEY,
    MEMBERS_ONLY_CONFIG_KEY,
    answering_role,
    channel_is_members_only,
)
from omnigent.stores.project_slack_store import TEAM_ID, ChannelTakenError, SlackBinding
from omnigent.stores.project_store.access import same_user_id

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.server.auth import AuthProvider
    from omnigent.stores import ProjectStore
    from omnigent.stores.project_slack_relay_store import SlackRelayStore
    from omnigent.stores.project_slack_store import ProjectSlackStore

CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{2,30}$")
# https://app.slack.com/client/T0123/C0456 carries both ids.
_CLIENT_LINK = re.compile(r"^https://app\.slack\.com/client/([A-Z0-9]+)/([A-Z0-9]+)/?(?:[?#].*)?$")
# https://<workspace>.slack.com/archives/C0456 carries only the channel.
_ARCHIVE_LINK = re.compile(
    r"^https://[a-z0-9-]+\.(?:enterprise\.)?slack\.com/archives/([A-Z0-9]+)/?(?:[?#].*)?$"
)
_DESTINATION_KEYS = ("automation_url", "agent", "model", "mcp_services")
# Settings earlier versions accepted; the managed API needs none of them.
_RETIRED_DESTINATION_KEYS = frozenset({"org", "repo", "username"})
# These run the owner's automation with the owner's login and connections.
_OWNER_ONLY_KEYS = ("automation_url", "agent", "mcp_services", "relay_url")


class AnsweringRoleBody(BaseModel):
    """Which role's setup answers the project's Slack threads; ``None`` means the Lead."""

    model_config = ConfigDict(extra="forbid")

    role_id: str | None = Field(default=None, max_length=64)


class AudienceBody(BaseModel):
    """Whether only project members are in the linked Slack channel."""

    model_config = ConfigDict(extra="forbid")

    members_only: bool


class SlackLinkBody(BaseModel):
    """What the owner, a Manager or a product approver enters in Project settings → Slack."""

    model_config = ConfigDict(extra="forbid")

    channel_link: str | None = Field(
        default=None,
        max_length=512,
        description="A Slack channel link, e.g. https://<workspace>.slack.com/archives/<channel> "
        "(Copy link in Slack) or https://app.slack.com/client/<team>/<channel>. The "
        "workspace ID is optional; the watcher records it on its first run.",
    )
    slack_team_id: str | None = Field(default=None, max_length=32)
    channel_id: str | None = Field(default=None, max_length=32)
    channel_name: str | None = Field(default=None, max_length=128)
    destination: dict[str, str] | None = Field(
        default=None,
        description="Where the watcher automation runs: automation_url (a managed Omnigent "
        "API, e.g. https://<workspace>/api/2.0/omnigent), agent (a packaged agent's name or "
        "an agent id), model, and mcp_services (comma-separated). Omit a setting to use the "
        "app's default. Only the project owner may set automation_url, agent or mcp_services.",
    )


def parse_channel(body: SlackLinkBody) -> tuple[str | None, str]:
    """The ``(slack_team_id, channel_id)`` a link body names; the team may be ``None``.

    :raises OmnigentError: ``INVALID_INPUT`` when the IDs are missing or malformed.
    """
    team_id = (body.slack_team_id or "").strip().upper() or None
    channel_id = (body.channel_id or "").strip().upper() or None
    link = (body.channel_link or "").strip()
    if link:
        if match := _CLIENT_LINK.match(link):
            team_id, channel_id = match.group(1), match.group(2)
        elif match := _ARCHIVE_LINK.match(link):
            channel_id = match.group(1)
        else:
            raise OmnigentError(
                "Paste a Slack channel link, e.g. https://app.slack.com/client/T0123/C0456",
                code=ErrorCode.INVALID_INPUT,
            )
    if channel_id is None or not CHANNEL_ID.match(channel_id):
        raise OmnigentError("Give a Slack channel ID like C0123ABCD", code=ErrorCode.INVALID_INPUT)
    if team_id is not None and not TEAM_ID.match(team_id):
        raise OmnigentError(
            "A Slack workspace (team) ID looks like T0123ABCD; or leave it out",
            code=ErrorCode.INVALID_INPUT,
        )
    return team_id, channel_id


def clean_automation_url(value: str) -> str:
    """The scheduled-task API base a link names, e.g. ``https://<workspace>/api/2.0/<service>``.

    :raises OmnigentError: ``INVALID_INPUT`` for anything but a plain HTTPS API URL.
    """
    parts = urlsplit(value.strip())
    path = parts.path.rstrip("/").removesuffix("/scheduled-tasks").removesuffix("/v1")
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or not path.startswith("/api/")
    ):
        raise OmnigentError(
            "Give the managed API's URL, like https://<workspace>/api/2.0/omnigent, "
            "not the Tasks page in the browser",
            code=ErrorCode.INVALID_INPUT,
        )
    return f"https://{parts.netloc}{path}"


def clean_destination(destination: dict[str, str] | None) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in (destination or {}).items():
        if key in _RETIRED_DESTINATION_KEYS:
            continue
        if key not in _DESTINATION_KEYS:
            raise OmnigentError(
                f"Unknown destination setting {key!r}; use automation_url, agent, model or "
                "mcp_services",
                code=ErrorCode.INVALID_INPUT,
            )
        value = str(value).strip()
        if not value and key != "mcp_services":
            continue
        if key == "automation_url":
            cleaned[key] = clean_automation_url(value[:512])
        else:
            cleaned[key] = value[:128]
    return cleaned


def request_base_url(request: Request) -> str:
    """The address the caller used to reach this server, behind a proxy too."""
    host = request.headers.get("x-forwarded-host", "").split(",")[0].strip()
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip()
    if not host:
        return str(request.base_url).rstrip("/")
    return f"{proto or request.url.scheme}://{host}"


def binding_json(
    binding: SlackBinding | None, *, can_manage: bool, automation_link: str | None = None
) -> dict[str, Any]:
    """The link as Project settings shows it; never any credential."""
    if binding is None:
        return {"object": "project.slack", "linked": False, "can_manage": can_manage}
    return {
        "object": "project.slack",
        "linked": True,
        "can_manage": can_manage,
        "id": binding.id,
        "slack_team_id": binding.slack_team_id,
        "channel_id": binding.channel_id,
        "channel_name": binding.channel_name,
        "state": binding.state,
        "destination": {
            key: value for key, value in binding.destination.items() if not key.startswith("_")
        },
        "bot_user_id": binding.bot_user_id,
        "automation_id": binding.automation_id,
        "automation_link": automation_link,
        "last_error": binding.last_error,
        "owner_user_id": binding.owner_user_id,
        "updated_by_user_id": binding.updated_by_user_id,
        "updated_at": binding.updated_at,
    }


def can_manage_slack_link(
    project: Project, user_id: str | None, project_store: ProjectStore
) -> bool:
    """Whether the person may change the project's Slack link and its queued posts.

    The owner, a Manager or a product approver; anyone on a server without sign-in.
    """
    if user_id is None or lists_user(product_approvers(project), user_id):
        return True
    return any(
        same_user_id(share.user_id, user_id) and share.role == "manager"
        for share in project_store.list_shares(project.id, user_id=user_id)
    )


def create_project_slack_router(
    project_store: ProjectStore,
    slack_store: ProjectSlackStore,
    *,
    auth_provider: AuthProvider | None = None,
    relay_store: SlackRelayStore | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/projects/{project_id}/slack")

    async def load(request: Request, project_id: str) -> tuple[str | None, Project, bool]:
        user_id = require_user(request, auth_provider)
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        can_manage = await asyncio.to_thread(
            can_manage_slack_link, project, user_id, project_store
        )
        return user_id, project, can_manage

    async def load_manager(request: Request, project_id: str) -> tuple[str, Project]:
        """A person who may change the link; never an agent, even one running as them.

        Linking provisions a watcher with the owner's connection, so only people,
        in the UI or over the API without an agent's headers, may do it.
        """
        from omnigent.server.routes.projects import is_agent_call

        if is_agent_call(request):
            raise OmnigentError(
                "Agents can't change a project's Slack link; a person does it in Project settings",
                code=ErrorCode.FORBIDDEN,
            )
        user_id, project, can_manage = await load(request, project_id)
        if not can_manage:
            raise OmnigentError(
                "Only the project owner, a Manager or a product approver can change its "
                "Slack link",
                code=ErrorCode.FORBIDDEN,
            )
        return user_id or project.user_id or "local", project

    def provisioner(request: Request) -> Any:
        return getattr(request.app.state, "slack_provisioner", None)

    def view(request: Request, binding: SlackBinding | None, *, can_manage: bool) -> dict:
        active = provisioner(request)
        link = active.config.automation_link(binding) if active and binding else None
        body = binding_json(binding, can_manage=can_manage, automation_link=link)
        if active is not None and binding is not None:
            # Whether setup is still running, and when a failed one is next retried.
            body.update(active.setup_status(binding.project_id))
        return body

    @router.get("")
    async def get_project_slack(request: Request, project_id: str) -> dict[str, Any]:
        """The project's Slack channel link, its state, and whether the caller may change it."""
        _, project, can_manage = await load(request, project_id)
        binding = await asyncio.to_thread(slack_store.get, project.id)
        body = view(request, binding, can_manage=can_manage)
        body["answering_role"] = await answering_role_json(project)
        body["members_only"] = channel_is_members_only(project)
        active = provisioner(request)
        if binding is not None and can_manage and active is not None:
            body["overlaps"] = active.known_overlaps(project, binding)
        if binding is not None and relay_store is not None:
            from omnigent.server.routes.slack_relay import outbox_json
            from omnigent.server.slack_watcher_health import watcher_health

            items = await asyncio.to_thread(relay_store.unsent, binding.id)
            now = time.time()
            body["watcher"] = watcher_health(binding, items, now=now).as_json()
            if can_manage:
                # What hasn't gone out yet and why, so people can fix the cause or cancel it.
                body["outbox"] = [outbox_json(item, now, binding) for item in items]
        return body

    async def answering_role_json(project: Project) -> dict[str, Any]:
        role = await asyncio.to_thread(answering_role, project, project_store)
        configured = (project.config or {}).get(ANSWERING_ROLE_CONFIG_KEY)
        return {"id": role.role_id, "name": role.name, "is_default": configured is None}

    @router.put("/audience")
    async def set_audience(
        request: Request, project_id: str, body: AudienceBody
    ) -> dict[str, Any]:
        """Say whether only project members are in the channel.

        When others are too, Slack answers use only their thread's own ticket and the
        project's name and description; the server refuses other reads. Members only is
        the default.
        """
        actor, project = await load_manager(request, project_id)
        config = dict(project.config or {})
        if body.members_only:
            config.pop(MEMBERS_ONLY_CONFIG_KEY, None)
        else:
            config[MEMBERS_ONLY_CONFIG_KEY] = False
        updated = await asyncio.to_thread(
            project_store.update, project.id, user_id=project.user_id, config=config
        )
        if updated is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        await asyncio.to_thread(
            slack_store.record,
            project.id,
            "audience_changed",
            actor_user_id=actor,
            detail={"members_only": body.members_only},
        )
        return {"object": "project.slack.audience", "members_only": body.members_only}

    @router.put("/answering-role")
    async def set_answering_role(
        request: Request, project_id: str, body: AnsweringRoleBody
    ) -> dict[str, Any]:
        """Choose the role whose setup (not its conversation) answers Slack threads.

        People who may change the link choose it; ``null`` or the Lead's id restores the
        default. New threads pick it up; a thread's existing responder keeps its role.
        """
        from omnigent.entities.project_routing import LEAD_IDENTITY_ID

        actor, project = await load_manager(request, project_id)
        config = dict(project.config or {})
        role_id = body.role_id
        if role_id in (None, "", LEAD_IDENTITY_ID):
            config.pop(ANSWERING_ROLE_CONFIG_KEY, None)
            role_id = None
        else:
            identity = await asyncio.to_thread(
                project_store.get_identity, project.id, role_id, user_id=project.user_id
            )
            if identity is None:
                raise OmnigentError("No such role in this project", code=ErrorCode.NOT_FOUND)
            role_id = identity.id
            config[ANSWERING_ROLE_CONFIG_KEY] = role_id
        updated = await asyncio.to_thread(
            project_store.update, project.id, user_id=project.user_id, config=config
        )
        if updated is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        await asyncio.to_thread(
            slack_store.record,
            project.id,
            "answering_role_changed",
            actor_user_id=actor,
            detail={"role_id": role_id or LEAD_IDENTITY_ID},
        )
        return {"object": "project.slack.answering_role", **await answering_role_json(updated)}

    @router.put("")
    async def link_project_slack(
        request: Request, project_id: str, body: SlackLinkBody
    ) -> dict[str, Any]:
        """Link the project to a Slack channel, or change the link.

        The channel is claimed before anything is provisioned; a channel another
        project holds is refused with 409. The project owner owns the watcher.
        """
        actor, project = await load_manager(request, project_id)
        team_id, channel_id = parse_channel(body)
        destination = clean_destination(body.destination)
        existing = await asyncio.to_thread(slack_store.get, project.id)
        previous = existing.destination if existing is not None else {}
        if actor == (project.user_id or actor):
            # The watcher calls back on the address the owner saved the link from.
            destination["relay_url"] = request_base_url(request)
        else:
            # The watcher runs with the owner's login and connections and sends
            # channel messages to the relay URL, so only the owner chooses these.
            for key in _OWNER_ONLY_KEYS:
                if key != "relay_url" and destination.get(key, previous.get(key)) != previous.get(
                    key
                ):
                    raise OmnigentError(
                        f"Only the project owner can set {key}", code=ErrorCode.FORBIDDEN
                    )
                destination.pop(key, None)
                if key in previous:
                    destination[key] = previous[key]
        active = provisioner(request)
        if active is not None and existing is not None and existing.automation_id:
            moved_to = destination.get("automation_url") or active.config.api_url
            if moved_to.rstrip("/") != active.config.api_url_for(existing):
                raise OmnigentError(
                    "This link's watcher runs in another automation workspace. Unlink, then "
                    "link again to move it.",
                    code=ErrorCode.CONFLICT,
                )
        try:
            binding = await asyncio.to_thread(
                slack_store.claim,
                project.id,
                slack_team_id=team_id,
                channel_id=channel_id,
                channel_name=(body.channel_name or "").strip().lstrip("#") or None,
                destination=destination,
                owner_user_id=project.user_id or actor,
                actor_user_id=actor,
            )
        except ChannelTakenError:
            raise OmnigentError(
                "That Slack channel is already linked to another project. Unlink it there "
                "first; a channel can belong to one project.",
                code=ErrorCode.CONFLICT,
            ) from None
        if active is not None:
            binding = await active.provision(project, binding, actor_user_id=actor)
        return view(request, binding, can_manage=True)

    @router.post("/disable")
    async def disable_project_slack(request: Request, project_id: str) -> dict[str, Any]:
        """Stop watching the channel but keep the claim; the watcher is paused."""
        actor, project = await load_manager(request, project_id)
        binding = await asyncio.to_thread(slack_store.get, project.id)
        if binding is None:
            raise OmnigentError("This project has no Slack link", code=ErrorCode.NOT_FOUND)
        active = provisioner(request)
        if active is not None:
            binding = await active.pause(project, binding, actor_user_id=actor)
        else:
            binding = await asyncio.to_thread(
                slack_store.set_state, project.id, "disabled", actor_user_id=actor
            )
        return view(request, binding, can_manage=True)

    @router.post("/enable")
    async def enable_project_slack(request: Request, project_id: str) -> dict[str, Any]:
        """Resume watching a disabled link (or retry one that failed)."""
        actor, project = await load_manager(request, project_id)
        binding = await asyncio.to_thread(slack_store.get, project.id)
        if binding is None:
            raise OmnigentError("This project has no Slack link", code=ErrorCode.NOT_FOUND)
        active = provisioner(request)
        if active is not None:
            binding = await active.provision(project, binding, actor_user_id=actor)
        else:
            binding = await asyncio.to_thread(
                slack_store.set_state, project.id, "claimed", actor_user_id=actor, action="enabled"
            )
        return view(request, binding, can_manage=True)

    @router.delete("")
    async def unlink_project_slack(request: Request, project_id: str) -> dict[str, Any]:
        """Unlink: delete the watcher, then free the channel for any project."""
        actor, project = await load_manager(request, project_id)
        binding = await asyncio.to_thread(slack_store.get, project.id)
        if binding is None:
            return binding_json(None, can_manage=True)
        active = provisioner(request)
        if active is not None:
            await active.remove(project, binding, actor_user_id=actor)
        await asyncio.to_thread(slack_store.release, project.id, actor_user_id=actor)
        return binding_json(None, can_manage=True)

    @router.get("/audit")
    async def project_slack_audit(request: Request, project_id: str) -> dict[str, Any]:
        """Recent link changes and relay events, newest first; for people who can change it."""
        _, project = await load_manager(request, project_id)
        entries = await asyncio.to_thread(slack_store.audit, project.id)
        return {
            "object": "list",
            "data": [
                {
                    "id": entry.id,
                    "action": entry.action,
                    "actor_user_id": entry.actor_user_id,
                    "detail": entry.detail,
                    "created_at": entry.created_at,
                }
                for entry in entries
            ],
        }

    return router
