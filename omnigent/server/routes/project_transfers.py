"""REST routes that hand a project to another of its members (``/v1/projects/{id}/transfer``).

The owner offers the project to a member, who accepts or declines it in the app.
Acceptance moves ownership in one store transaction, then hands over what runs as
the old owner: their Lead and role sessions are archived so the new owner's next
visit starts fresh ones on the new owner's own host, and their automations and the
project's Slack link are paused until the new owner sets them up.

Every route is a person's own decision. Any request from an agent's runner is
refused, so no agent can offer, accept, decline or withdraw a transfer.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request

from omnigent.entities import Project
from omnigent.entities.project import OwnershipTransfer
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_READ, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes.project_board_access import project_board_gate
from omnigent.server.routes.scheduled_task_permissions import request_from_agent
from omnigent.server.routes.sessions import announce_projects_changed
from omnigent.server.schemas import AcceptProjectTransferRequest, OfferProjectTransferRequest
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectStore, TransferHandover
from omnigent.stores.project_store.access import same_user_id
from omnigent.util.uuid import InvalidUuidError, normalize_uuid, uuid_to_bytes

logger = logging.getLogger(__name__)

# Config keys that place the project's sessions on a host; cleared with a host the
# new owner doesn't own.
_HOST_CONFIG_KEYS = ("host_id", "host_type", "workspace")
_MANAGED_HOST_ID = "__sandbox__"
_SLACK_PAUSE_REASON = "The project has a new owner, who needs to link this channel again."


def _transfer_response(transfer: OwnershipTransfer) -> dict[str, Any]:
    """Serialize a transfer as a ``ProjectTransferObject``."""
    return {
        "object": "project.transfer",
        "id": transfer.id,
        "project_id": transfer.project_id,
        "from_user_id": transfer.from_user_id,
        "to_user_id": transfer.to_user_id,
        "old_owner_role": transfer.old_owner_role,
        "keep_old_owner_approver": transfer.keep_old_owner_approver,
        "status": transfer.status,
        "created_at": transfer.created_at,
        "expires_at": transfer.expires_at,
        "resolved_at": transfer.resolved_at,
        "resolved_by": transfer.resolved_by,
        "summary": transfer.summary,
    }


def _refuse_agent(request: Request) -> None:
    """Handing over a project is a person's decision; an agent's runner is always refused."""
    if request_from_agent(request):
        raise OmnigentError(
            "Only a person can transfer a project's ownership; agents can't",
            code=ErrorCode.FORBIDDEN,
        )


def _transfer_id(transfer_id: str) -> str:
    normalized = normalize_uuid(transfer_id)
    if normalized is None:
        raise OmnigentError("Ownership offer not found", code=ErrorCode.NOT_FOUND)
    return normalized


def _user_has_live_host(request: Request, user_id: str) -> bool:
    """Whether *user_id* has a connected Omnigent host of their own."""
    registry = getattr(request.app.state, "host_registry", None)
    if registry is None:
        return False
    for host_id in registry.online_host_ids():
        connection = registry.get(host_id)
        if (
            connection is not None
            and same_user_id(connection.owner, user_id)
            and not connection.registered_with_managed_token
        ):
            return True
    return False


def _runs_on_managed_hosts(project: Project) -> bool:
    return (
        project.config.get("host_id") == _MANAGED_HOST_ID
        or project.config.get("host_type") == "managed"
    )


def create_project_transfers_router(
    project_store: ProjectStore,
    auth_provider: AuthProvider | None = None,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    agent_store: AgentStore | None = None,
    inbox_item_store: InboxItemStore | None = None,
) -> APIRouter:
    """Build the project ownership transfer router (mounted under ``/v1``).

    :param project_store: Holds projects, their shares and the transfer records.
    :param auth_provider: Identifies the signed-in person.
    :param conversation_store: Archives the old owner's Lead and role sessions.
    :param permission_store: Lets the new owner read those archived sessions.
    :param agent_store: Checks whether the Lead's or a role's agent is the old
        owner's private agent, and discards the roles' unused project agents.
    :param inbox_item_store: Posts the offer and its outcome to people's Inbox.
    """
    router = APIRouter(
        dependencies=[
            Depends(
                project_board_gate(
                    project_store, auth_provider=auth_provider, write_level=LEVEL_MANAGE
                )
            )
        ]
    )

    async def _signed_in(request: Request) -> str:
        _refuse_agent(request)
        user_id = require_user(request, auth_provider)
        if user_id is None or user_id == RESERVED_USER_LOCAL:
            raise OmnigentError(
                "Transferring a project needs a server with user sign-in",
                code=ErrorCode.INVALID_INPUT,
            )
        return user_id

    async def _project(project_id: str, user_id: str) -> Project:
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        return project

    async def _blockers(request: Request, project: Project, user_id: str) -> list[str]:
        """Why *user_id* can't accept yet: ``no_host`` and ``name_taken``."""
        blockers = []
        if not _runs_on_managed_hosts(project) and not _user_has_live_host(request, user_id):
            blockers.append("no_host")
        owned = await asyncio.to_thread(project_store.list, user_id=user_id)
        if any(
            other.id != project.id and other.user_id == user_id and other.name == project.name
            for other in owned
        ):
            blockers.append("name_taken")
        return blockers

    async def _status(
        request: Request, project: Project, transfer: OwnershipTransfer | None, user_id: str
    ) -> dict[str, Any]:
        recipient = transfer is not None and same_user_id(transfer.to_user_id, user_id)
        return {
            "object": "project.transfer_status",
            "project_id": project.id,
            "transfer": _transfer_response(transfer) if transfer is not None else None,
            "accept_blockers": (
                await _blockers(request, project, user_id)
                if recipient and transfer is not None and transfer.status == "offered"
                else []
            ),
        }

    async def _lead_source(session_id: str | None) -> tuple[str, str] | None:
        """A session and agent to post an Inbox card from; cards need one."""
        if conversation_store is None or session_id is None:
            return None
        session = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if session is None or session.agent_id is None:
            return None
        return session.id, session.agent_id

    async def _notify(
        user_id: str, project: Project, source: tuple[str, str] | None, *, topic: str, title: str
    ) -> None:
        """Post a plain notice to *user_id*'s Inbox; skipped without a source session."""
        if inbox_item_store is None or source is None:
            return
        from omnigent.server.inbox_dedupe import DedupeInputs, dedupe_key, normalize_topic
        from omnigent.stores.inbox_item_store import DuplicateInboxItemError, NewInboxItem

        inputs = DedupeInputs(kind="info", primary_link=None, topic=normalize_topic(topic))
        item = NewInboxItem(
            user_id=user_id,
            source_session_id=source[0],
            agent_id=source[1],
            kind="info",
            title=title,
            body_md=(
                f"Open **{project.name}** to see the details. Accepting, declining and "
                "withdrawing happen only in the project's Sharing settings."
            ),
            links=[],
            actions=[],
            media=[],
            primary_link=None,
            topic=inputs.topic,
            dedupe_key=dedupe_key(inputs),
        )
        try:
            await asyncio.to_thread(inbox_item_store.create, item)
        except (DuplicateInboxItemError, OmnigentError):
            logger.info("Transfer notice for project %s not posted", project.id, exc_info=True)

    async def _private_agent_ids(project: Project) -> frozenset[str]:
        """The Lead's and roles' agents that are the old owner's own, unused by any session.

        The new owner can't run another person's private agent, so those fall back
        to the project's default agent.
        """
        if agent_store is None:
            return frozenset()
        identities = await asyncio.to_thread(
            project_store.list_identities, project.id, user_id=project.user_id
        )
        candidates = {project.config.get("agent_id"), *(i.agent_id for i in identities)}
        private = set()
        for agent_id in candidates:
            if not isinstance(agent_id, str) or not agent_id:
                continue
            agent = await asyncio.to_thread(agent_store.get, agent_id)
            if (
                agent is not None
                and not agent.operator_authored
                and agent.session_id is None
                and agent.project_id is None
                and agent.created_by == project.user_id
            ):
                private.add(agent_id)
        return frozenset(private)

    async def _owns_host(host_id: str, user_id: str, host_store: Any) -> bool:
        """Whether *user_id* owns *host_id*; a malformed ID in the config names no host."""
        try:
            normalized = uuid_to_bytes(host_id).hex()
        except InvalidUuidError:
            return False
        if host_store is None:
            return False
        host = await asyncio.to_thread(host_store.get_host, normalized)
        return host is not None and same_user_id(host.user_id, user_id)

    async def _hand_over(
        request: Request,
        project: Project,
        transfer: OwnershipTransfer,
        handover: TransferHandover,
        new_owner: str,
    ) -> dict[str, Any]:
        """Archive, pause and notify for an accepted transfer; each step is best effort.

        Safe to run again: archived sessions, paused automations and a paused Slack
        link stay as they are.
        """
        app = request.app
        summary: dict[str, Any] = {}
        if permission_store is not None:
            permission_store.invalidate_access_cache()
        archived: list[str] = []
        if conversation_store is not None:
            from omnigent.server.routes._sessions.orchestration import _spawn_archive_stop

            for session_id in handover.retired_session_ids:
                try:
                    session = await asyncio.to_thread(
                        conversation_store.get_conversation, session_id
                    )
                    if session is None:
                        continue
                    if not session.archived:
                        await asyncio.to_thread(
                            conversation_store.update_conversation, session_id, archived=True
                        )
                        _spawn_archive_stop(
                            session_id,
                            conversation_store,
                            getattr(app.state, "runner_router", None),
                            getattr(app.state, "host_registry", None),
                            host_store=getattr(app.state, "host_store", None),
                            sandbox_config=getattr(app.state, "sandbox_config", None),
                            host_session_recoverer=getattr(
                                app.state, "host_session_recoverer", None
                            ),
                        )
                    if transfer.old_owner_role == "leave" and permission_store is not None:
                        # The old owner's sessions leave the project with them; the new
                        # owner keeps read access to its former Lead and roles.
                        await asyncio.to_thread(
                            permission_store.grant,
                            new_owner,
                            session_id,
                            LEVEL_READ,
                            ensure_minimum=True,
                        )
                    archived.append(session_id)
                except Exception:
                    logger.warning("Couldn't archive session %s", session_id, exc_info=True)
        summary["archived_session_ids"] = archived
        if agent_store is not None and conversation_store is not None:
            for agent_id in handover.role_agent_ids:
                try:
                    if (
                        await asyncio.to_thread(
                            conversation_store.count_sessions_for_agent, agent_id, cap=1
                        )
                        == 0
                    ):
                        await asyncio.to_thread(agent_store.delete, agent_id)
                except Exception:
                    logger.warning("Couldn't discard role agent %s", agent_id, exc_info=True)
        summary["paused_scheduled_task_ids"] = await _pause_tasks(request, project, handover)
        summary["slack"] = await _pause_slack(request, project, new_owner)
        summary["handover_complete"] = True
        await asyncio.to_thread(
            project_store.record_transfer_handover, project.id, transfer.id, summary
        )
        return summary

    async def _pause_tasks(
        request: Request, project: Project, handover: TransferHandover
    ) -> list[str]:
        """Pause the old owner's active automations in the project; nothing is deleted."""
        store = getattr(request.app.state, "scheduled_task_store", None)
        if store is None:
            return []
        paused: list[str] = []
        try:
            tasks = await asyncio.to_thread(
                store.list, owner_user_id=handover.old_owner, project_id=project.id
            )
        except Exception:
            logger.warning("Couldn't list automations of %s", project.id, exc_info=True)
            return paused
        scheduler = getattr(request.app.state, "scheduled_task_scheduler", None)
        dispatch = getattr(request.app.state, "scheduled_task_dispatch_enabled", False)
        for task in tasks:
            if task.state != "active":
                continue
            try:
                updated = await asyncio.to_thread(store.update, task.id, state="paused")
            except Exception:
                logger.warning("Couldn't pause automation %s", task.id, exc_info=True)
                continue
            if updated is None:
                continue
            if scheduler is not None and not dispatch:
                scheduler.update(updated)
            paused.append(task.id)
        return paused

    async def _pause_slack(request: Request, project: Project, new_owner: str) -> str:
        """Pause the project's Slack link until the new owner links it again."""
        store = getattr(request.app.state, "project_slack_store", None)
        if store is None:
            return "none"
        try:
            binding = await asyncio.to_thread(store.get, project.id)
            if binding is None:
                return "none"
            if binding.state == "needs_reconnect":
                return "paused"
            await asyncio.to_thread(
                store.set_state,
                project.id,
                "needs_reconnect",
                actor_user_id=new_owner,
                last_error=_SLACK_PAUSE_REASON,
                action="owner_transferred",
            )
            return "paused"
        except Exception:
            logger.warning("Couldn't pause the Slack link of %s", project.id, exc_info=True)
            return "failed"

    @router.get("/projects/{project_id}/transfer")
    async def get_project_transfer(request: Request, project_id: str) -> dict[str, Any]:
        """The open ownership offer, for its owner and its recipient only.

        ``transfer`` is ``null`` when there is none or the caller is neither. For the
        recipient, ``accept_blockers`` lists what must change first: ``no_host``
        (connect your own Omnigent host) or ``name_taken`` (choose a new name).
        """
        user_id = await _signed_in(request)
        project = await _project(project_id, user_id)
        transfer = await asyncio.to_thread(project_store.get_transfer, project.id, user_id=user_id)
        return await _status(request, project, transfer, user_id)

    @router.get("/project-transfers")
    async def list_project_transfer_offers(request: Request) -> dict[str, Any]:
        """Open ownership offers made to the caller, newest first."""
        user_id = await _signed_in(request)
        offers = await asyncio.to_thread(project_store.list_open_transfers_for, user_id=user_id)
        data = []
        for offer in offers:
            project = await asyncio.to_thread(project_store.get, offer.project_id, user_id=user_id)
            if project is not None:
                data.append({**_transfer_response(offer), "project_name": project.name})
        return {"object": "list", "data": data}

    @router.post("/projects/{project_id}/transfer")
    async def offer_project_transfer(
        request: Request, project_id: str, body: OfferProjectTransferRequest
    ) -> dict[str, Any]:
        """Offer the project to one of its members. The owner, in person, only.

        The offer lasts 7 days. The member accepts or declines it in the app.
        """
        user_id = await _signed_in(request)
        project = await _project(project_id, user_id)
        transfer = await asyncio.to_thread(
            project_store.offer_transfer,
            project.id,
            body.user_id.strip(),
            user_id=user_id,
            old_owner_role=body.old_owner_role,
            keep_old_owner_approver=body.keep_old_owner_approver,
        )
        announce_projects_changed(transfer.to_user_id)
        await _notify(
            transfer.to_user_id,
            project,
            await _lead_source(project.main_session_id),
            topic=f"ownership offer {transfer.id}",
            title=f"{user_id} offered you ownership of {project.name}",
        )
        return await _status(request, project, transfer, user_id)

    @router.post("/projects/{project_id}/transfer/{transfer_id}/withdraw")
    async def withdraw_project_transfer(
        request: Request, project_id: str, transfer_id: str
    ) -> dict[str, Any]:
        """Withdraw an open offer. Only the owner who made it."""
        user_id = await _signed_in(request)
        project = await _project(project_id, user_id)
        transfer = await asyncio.to_thread(
            project_store.withdraw_transfer, project.id, _transfer_id(transfer_id), user_id=user_id
        )
        announce_projects_changed(transfer.to_user_id)
        return await _status(request, project, transfer, user_id)

    @router.post("/projects/{project_id}/transfer/{transfer_id}/decline")
    async def decline_project_transfer(
        request: Request, project_id: str, transfer_id: str
    ) -> dict[str, Any]:
        """Decline an open offer. Only the member it was made to."""
        user_id = await _signed_in(request)
        project = await _project(project_id, user_id)
        transfer = await asyncio.to_thread(
            project_store.decline_transfer, project.id, _transfer_id(transfer_id), user_id=user_id
        )
        announce_projects_changed(transfer.from_user_id)
        await _notify(
            transfer.from_user_id,
            project,
            await _lead_source(project.main_session_id),
            topic=f"ownership declined {transfer.id}",
            title=f"{user_id} declined ownership of {project.name}",
        )
        return await _status(request, project, transfer, user_id)

    @router.post("/projects/{project_id}/transfer/{transfer_id}/accept")
    async def accept_project_transfer(
        request: Request,
        project_id: str,
        transfer_id: str,
        body: AcceptProjectTransferRequest | None = None,
    ) -> dict[str, Any]:
        """Accept an open offer and become the project's owner. Only its recipient.

        Needs a connected Omnigent host of the caller's own, unless the project runs
        on managed hosts, so the project's Lead and roles have somewhere to run.
        Accepting again after a handover was interrupted finishes it.
        """
        user_id = await _signed_in(request)
        transfer_id = _transfer_id(transfer_id)
        project = await _project(project_id, user_id)
        existing = await asyncio.to_thread(
            project_store.get_transfer, project.id, transfer_id, user_id=user_id
        )
        if existing is None or not same_user_id(existing.to_user_id, user_id):
            raise OmnigentError("Ownership offer not found", code=ErrorCode.NOT_FOUND)
        if existing.status == "accepted" and project.user_id == user_id:
            if not existing.summary.get("handover_complete"):
                await _hand_over(
                    request,
                    project,
                    existing,
                    TransferHandover(
                        old_owner=existing.from_user_id,
                        retired_session_ids=tuple(existing.summary.get("retired_session_ids", ())),
                        role_agent_ids=tuple(existing.summary.get("role_agent_ids", ())),
                    ),
                    user_id,
                )
                existing = await asyncio.to_thread(
                    project_store.get_transfer, project.id, transfer_id, user_id=user_id
                )
            return await _status(request, project, existing, user_id)
        if not _runs_on_managed_hosts(project) and not _user_has_live_host(request, user_id):
            raise OmnigentError(
                "Connect your Omnigent host first, so the project's Lead and roles can run "
                "on it, then accept.",
                code=ErrorCode.CONFLICT,
            )
        private_agents = await _private_agent_ids(project)
        clear_keys = await _clear_keys_for(request, project, user_id)
        if project.config.get("agent_id") in private_agents:
            clear_keys.append("agent_id")
        accepted_project, transfer, handover = await asyncio.to_thread(
            project_store.accept_transfer,
            project.id,
            transfer_id,
            user_id=user_id,
            new_name=body.new_name if body is not None else None,
            clear_config_keys=clear_keys,
            private_agent_ids=private_agents,
        )
        old_lead = handover.retired_session_ids[0] if project.main_session_id else None
        source = await _lead_source(old_lead)
        await _hand_over(request, accepted_project, transfer, handover, user_id)
        announce_projects_changed(user_id)
        announce_projects_changed(handover.old_owner)
        await _notify(
            handover.old_owner,
            accepted_project,
            source,
            topic=f"ownership accepted {transfer.id}",
            title=f"{user_id} is now the owner of {accepted_project.name}",
        )
        transfer = (
            await asyncio.to_thread(
                project_store.get_transfer, project.id, transfer.id, user_id=user_id
            )
            or transfer
        )
        return await _status(request, accepted_project, transfer, user_id)

    async def _clear_keys_for(request: Request, project: Project, new_owner: str) -> list[str]:
        """Config keys to drop on acceptance: a default host the new owner doesn't own."""
        host_id = project.config.get("host_id")
        if not isinstance(host_id, str) or not host_id or host_id == _MANAGED_HOST_ID:
            return []
        host_store = getattr(request.app.state, "host_store", None)
        if await _owns_host(host_id, new_owner, host_store):
            return []
        return list(_HOST_CONFIG_KEYS)

    return router
