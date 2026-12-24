"""Archive and detach families when the owner deletes a Factory project."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from contextlib import nullcontext
from typing import Any

from fastapi import Request

from omnigent.chrome_browser_desktop_binding import SERVER_OWNED_LABEL_PREFIX
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.inner._subprocess_lifecycle import await_joined
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.routing import ROUTING_LABEL_KEYS, routing_host_session
from omnigent.server.session_orchestration import require_archive_outside_source_lineage
from omnigent.server.session_sharing import _factory_policy
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.project_store import factory_config_enabled

_ARCHIVE_CONCURRENCY = 32


# This prefix is already protected from client writes by older replicas.
_STOP_RECEIPT_LABEL = SERVER_OWNED_LABEL_PREFIX + "project_cleanup.stopped_runner.v1"
_STOP_RECEIPT_ANCESTOR_LIMIT = 16
_MEMBER_TEARDOWN_LABEL = SERVER_OWNED_LABEL_PREFIX + "project_cleanup.member.v1"


def _member_teardown_value(member: Conversation) -> str:
    return json.dumps([member.project_id, member.host_id, member.workspace, member.git_branch])


def _stop_receipt_value(session_id: str, host_id: str, runner_id: str) -> str:
    return f"{session_id}:{host_id}:{runner_id}"


def runner_stop_receipt_host(
    member: Conversation, conversation_store: ConversationStore
) -> str | None:
    """Return the host attested by the owner of this exact runner generation."""
    if not member.runner_id:
        return None
    label_keys = (*ROUTING_LABEL_KEYS, _STOP_RECEIPT_LABEL)
    current = conversation_store.get_conversation(member.id, label_keys=label_keys)
    if current is None or current.runner_id != member.runner_id:
        return None
    owner = routing_host_session(
        current,
        conversation_store,
        max_ancestor_reads=_STOP_RECEIPT_ANCESTOR_LIMIT - 1,
        label_keys=label_keys,
    )
    if owner is None:
        return None
    value = owner.labels.get(_STOP_RECEIPT_LABEL, "")
    parts = value.split(":", 2)
    if (
        len(parts) == 3
        and parts[0] == owner.id
        and parts[1] == owner.host_id
        and parts[2] == member.runner_id
        and (member.host_id is None or member.host_id == parts[1])
        and _stop_receipt_value(owner.id, parts[1], member.runner_id) == value
    ):
        return parts[1]
    return None


def require_family_in_project(
    members: list[Conversation],
    project_id: str,
    placements: Mapping[str, str | None] | None = None,
) -> None:
    if any(member.project_id != project_id for member in members) or (
        placements is not None and any(source != project_id for source in placements.values())
    ):
        raise OmnigentError(
            "Session family spans projects; turn Factory off for the project, "
            "then have an owner move or unfile the family's representative "
            "before retrying cleanup.",
            code=ErrorCode.CONFLICT,
            fields={"cleanup_code": "family_spans_projects"},
        )


async def archive_project_member(
    request: Request,
    user_id: str | None,
    project: Project,
    member: Conversation,
    conversation_store: ConversationStore,
    *,
    wait_for_stop: bool = False,
) -> None:
    options: dict[str, Any] = {"cleanup_project": project}
    if wait_for_stop:
        options["wait_for_stop"] = True
    from omnigent.server.project_cleanup_walks import cleanup_walk_scope, current_cleanup_budget

    with cleanup_walk_scope() if current_cleanup_budget() is None else nullcontext():
        if not await await_joined(
            request.app.state.session_archive(request, user_id, member.id, **options)
        ):
            raise OmnigentError("Session archive failed", code=ErrorCode.CONFLICT)
    if wait_for_stop:
        from omnigent.server.project_cleanup_walks import descendant_walks, runner_status_walks

        descendant_walks.pop(member.id, None)
        if member.runner_id is not None:
            runner_status_walks.pop(member.runner_id, None)
    if wait_for_stop and member.runner_id is None:
        await asyncio.to_thread(
            conversation_store.set_labels,
            member.id,
            {_MEMBER_TEARDOWN_LABEL: _member_teardown_value(member)},
        )


async def unfile_archived_project_family(
    project: Project,
    session_id: str,
    members: list[Conversation],
    conversation_store: ConversationStore,
) -> None:
    if not await asyncio.to_thread(
        conversation_store.set_conversation_project,
        members[0].id if members else session_id,
        None,
        expected_project_id=project.id,
        require_archived=True,
    ):
        raise OmnigentError("Session unfile failed", code=ErrorCode.CONFLICT)


async def preflight_project_family_archive(
    request: Request,
    members: list[Conversation],
    conversation_store: ConversationStore,
    *,
    reconcile_archived: bool = False,
) -> tuple[list[Conversation], list[tuple[Conversation, WrongReplicaError]]]:
    """Return active local members and every remote member, before any writes."""
    from omnigent.server.routes.sessions.routes_core import (
        _require_archive_spares_source_runner,
        _require_archive_teardown_replica,
    )

    local = []
    remote: list[tuple[Conversation, WrongReplicaError]] = []
    for member in members:
        if member.archived:
            if not reconcile_archived:
                continue
            if member.runner_id is None:
                completed = await asyncio.to_thread(
                    conversation_store.get_conversation,
                    member.id,
                    label_keys=(_MEMBER_TEARDOWN_LABEL,),
                )
                children = await asyncio.to_thread(
                    conversation_store.list_child_conversation_ids_page,
                    member.id,
                    limit=1,
                )
                if completed is not None and (
                    completed.labels.get(_MEMBER_TEARDOWN_LABEL) == _member_teardown_value(member)
                    or (not children and member.host_id is None and not member.git_branch)
                ):
                    continue
            # The owning host already acknowledged this archived runner generation.
            receipt_host = await asyncio.to_thread(
                runner_stop_receipt_host, member, conversation_store
            )
            if receipt_host is not None and member.runner_id is not None:
                from omnigent.server.routes._sessions.orchestration import (
                    _query_host_runner_status,
                )

                registry = getattr(request.app.state, "host_registry", None)
                connection = registry.get(receipt_host) if registry is not None else None
                if (
                    registry is None
                    or connection is None
                    or await _query_host_runner_status(connection, registry, member.runner_id)
                    in ("dead", "unknown")
                ):
                    continue
        if request.headers.get(ORCHESTRATION_SOURCE_HEADER):
            await asyncio.to_thread(
                require_archive_outside_source_lineage, request, member.id, conversation_store
            )
            await _require_archive_spares_source_runner(request, member.id, conversation_store)
        try:
            await _require_archive_teardown_replica(request, member.id, conversation_store, member)
        except WrongReplicaError as error:
            remote.append((member, error))
        else:
            local.append(member)
    return local, remote


async def apply_project_family_cleanup(
    request: Request,
    user_id: str | None,
    project: Project,
    session_id: str,
    local: list[Conversation],
    remote: list[tuple[Conversation, WrongReplicaError]],
    conversation_store: ConversationStore,
    *,
    wait_for_stop: bool = False,
    defer_unfile: bool = False,
) -> set[str]:
    """Stop local members, then detach only families whose teardown is complete."""
    remote_host_ids: set[str] = set()
    for _, error in remote:
        if error.host_id is None:
            raise error
        remote_host_ids.add(error.host_id)
    if wait_for_stop:
        semaphore = asyncio.Semaphore(_ARCHIVE_CONCURRENCY)

        async def archive(member: Conversation) -> None:
            async with semaphore:
                await archive_project_member(
                    request, user_id, project, member, conversation_store, wait_for_stop=True
                )

        results = await asyncio.gather(
            *(archive(member) for member in local), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
    else:
        for member in local:
            await archive_project_member(request, user_id, project, member, conversation_store)
    current = await asyncio.to_thread(
        conversation_store.get_project_cleanup_family,
        session_id,
        label_keys=ROUTING_LABEL_KEYS,
    )
    placements = await asyncio.to_thread(
        conversation_store.get_session_family_placements, session_id
    )
    if not placements:
        return remote_host_ids
    require_family_in_project(current, project.id, placements)
    if not defer_unfile and (not current or all(member.archived for member in current)):
        await unfile_archived_project_family(project, session_id, current, conversation_store)
    return remote_host_ids


def project_uses_factory(project: Project) -> bool:
    """Honor the owner's live flag and the project's plain Factory setting."""
    factory = _factory_policy.get()
    return (
        factory is not None
        and factory.may_be_enabled()
        and factory.enabled_for(project.user_id)
        and factory_config_enabled(project.config)
    )
