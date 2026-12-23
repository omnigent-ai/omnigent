"""Archive and detach families when the owner deletes a Factory project."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from typing import Any

from fastapi import Request
from starlette.requests import Request as StarletteRequest

from omnigent.chrome_browser_desktop_binding import SERVER_OWNED_LABEL_PREFIX
from omnigent.db.db_models import workspace_scope
from omnigent.entities import Conversation, Project
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.inner._subprocess_lifecycle import await_joined, to_thread_joined
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.routing import ROUTING_LABEL_KEYS
from omnigent.server.session_orchestration import require_archive_outside_source_lineage
from omnigent.server.session_sharing import (
    factory_session_policy_scope,
    project_policy_read_scope,
    project_uses_factory,
)
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.project_store import ProjectSessionCleanupIntent

_logger = logging.getLogger(__name__)
_WORKER_ARCHIVE_CONCURRENCY = 32


# This prefix is already protected from client writes by older replicas.
_STOP_RECEIPT_LABEL = SERVER_OWNED_LABEL_PREFIX + "project_cleanup.stopped_runner.v1"
_STOP_RECEIPT_ANCESTOR_LIMIT = 16


def _stop_receipt_value(session_id: str, host_id: str, runner_id: str) -> str:
    return f"{session_id}:{host_id}:{runner_id}"


def runner_stop_receipt_host(
    member: Conversation, conversation_store: ConversationStore
) -> str | None:
    """Return the host attested by the owner of this exact runner generation."""
    if not member.runner_id:
        return None
    seen: set[str] = set()
    ancestor_id: str | None = member.id
    for _ in range(_STOP_RECEIPT_ANCESTOR_LIMIT):
        if ancestor_id is None or ancestor_id in seen:
            return None
        seen.add(ancestor_id)
        ancestor = conversation_store.get_conversation(
            ancestor_id, label_keys=(_STOP_RECEIPT_LABEL,)
        )
        if ancestor is None:
            return None
        value = ancestor.labels.get(_STOP_RECEIPT_LABEL, "")
        parts = value.split(":", 2)
        if (
            len(parts) == 3
            and parts[0] == ancestor.id
            and parts[2] == member.runner_id
            and (member.host_id is None or member.host_id == parts[1])
            and _stop_receipt_value(ancestor.id, parts[1], member.runner_id) == value
        ):
            return parts[1]
        ancestor_id = ancestor.parent_conversation_id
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
    *,
    wait_for_stop: bool = False,
) -> None:
    options: dict[str, Any] = {"cleanup_project": project}
    if wait_for_stop:
        options["wait_for_stop"] = True
    if not await request.app.state.session_archive(request, user_id, member.id, **options):
        raise OmnigentError("Session archive failed", code=ErrorCode.CONFLICT)


async def unfile_archived_project_family(
    request: Request,
    project: Project,
    session_id: str,
    members: list[Conversation],
    conversation_store: ConversationStore,
) -> None:
    project_store = getattr(request.app.state, "project_store", None)
    ready = getattr(project_store, "session_cleanup_intent_tables_ready", None)
    guard = callable(ready) and bool(await asyncio.to_thread(ready))
    if not await asyncio.to_thread(
        conversation_store.set_conversation_project,
        members[0].id if members else session_id,
        None,
        expected_project_id=project.id,
        require_archived=True,
        require_no_cleanup_intents=guard,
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
        if member.archived and not reconcile_archived:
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
    queue_remote: bool = False,
    wait_for_stop: bool = False,
    defer_unfile: bool = False,
) -> set[str]:
    """Archive the local members, queue remote ones, then detach only archived families."""
    remote_host_ids: set[str] = set()
    for _, error in remote:
        if error.host_id is None:
            raise error
        remote_host_ids.add(error.host_id)
    if remote_host_ids and queue_remote:
        project_store = getattr(request.app.state, "project_store", None)
        if project_store is None or not callable(
            getattr(project_store, "record_session_cleanup_intent", None)
        ):
            raise OmnigentError("Session cleanup is unavailable", code=ErrorCode.CONFLICT)
        for host_id in sorted(remote_host_ids):
            recorded = await asyncio.to_thread(
                project_store.record_session_cleanup_intent,
                project.id,
                host_id,
                session_id,
                owner_user_id=user_id,
            )
            if not recorded:
                raise OmnigentError(
                    "Project ownership changed during session cleanup",
                    code=ErrorCode.CONFLICT,
                )
    if wait_for_stop:
        semaphore = asyncio.Semaphore(_WORKER_ARCHIVE_CONCURRENCY)

        async def archive(member: Conversation) -> None:
            async with semaphore:
                await archive_project_member(request, user_id, project, member, wait_for_stop=True)

        results = await asyncio.gather(
            *(archive(member) for member in local), return_exceptions=True
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
    else:
        for member in local:
            await archive_project_member(request, user_id, project, member)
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
        await unfile_archived_project_family(
            request, project, session_id, current, conversation_store
        )
    return remote_host_ids


class ProjectSessionCleanupWorker:
    """Consume durable family intents on the replica that owns a live host tunnel."""

    def __init__(
        self,
        *,
        app: Any,
        project_store: Any,
        conversation_store: ConversationStore,
        background_enabled: Callable[[], bool] | None = None,
        schema_ready: Callable[[], bool] | None = None,
    ) -> None:
        self._app = app
        self._project_store = project_store
        self._conversation_store = conversation_store
        self._background_enabled = background_enabled or (lambda: True)
        self._schema_ready = schema_ready or (lambda: True)
        self._host_tasks: dict[tuple[int, str], asyncio.Task[None]] = {}

    def schedule_host(self, host_id: str, workspace_id: int, cleanup_generation: str) -> None:
        """Schedule marked host work, coalescing repeated observations of its generation."""
        if not self._background_enabled():
            return
        key = (workspace_id, host_id)
        current = self._host_tasks.get(key)
        if current is not None and not current.done():
            return
        task = asyncio.create_task(
            self._run_scheduled_host(host_id, workspace_id, cleanup_generation),
            name=f"project-session-cleanup:{host_id}",
        )
        self._host_tasks[key] = task
        task.add_done_callback(lambda done: self._forget_host_task(key, done))

    async def _run_scheduled_host(
        self, host_id: str, workspace_id: int, cleanup_generation: str
    ) -> None:
        try:
            await self.process_host(host_id, workspace_id, cleanup_generation)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.exception("Project session cleanup pass failed for host %s", host_id)

    def _forget_host_task(self, key: tuple[int, str], task: asyncio.Task[None]) -> None:
        if self._host_tasks.get(key) is task:
            self._host_tasks.pop(key, None)

    async def shutdown(self) -> None:
        """Cancel and join cleanup passes when the owning server stops."""
        tasks = tuple(self._host_tasks.values())
        self._host_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def process_host(
        self,
        host_id: str,
        workspace_id: int,
        cleanup_generation: str | None = None,
    ) -> None:
        """Run one host pass, clearing only the generation that scheduled it."""
        factory = getattr(self._app.state, "factory", None)
        if (
            not self._background_enabled()
            or factory is None
            or not factory.may_be_enabled()
            or not await asyncio.to_thread(self._schema_ready)
            or not callable(getattr(self._project_store, "claim_session_cleanup_intent", None))
            or not callable(getattr(self._app.state, "session_archive", None))
        ):
            return
        with workspace_scope(workspace_id):
            intent = await asyncio.to_thread(
                self._project_store.claim_session_cleanup_intent,
                host_id,
                workspace_id=workspace_id,
            )
            if intent is not None:
                await await_joined(self._process_intent(intent))
        clear_generation = getattr(self._project_store, "clear_session_cleanup_generation", None)
        if cleanup_generation is not None and callable(clear_generation):
            await to_thread_joined(
                clear_generation,
                host_id,
                cleanup_generation,
                workspace_id=workspace_id,
            )

    async def _process_intent(self, intent: ProjectSessionCleanupIntent) -> None:
        with (
            factory_session_policy_scope(self._app.state.factory),
            project_policy_read_scope(fresh=True),
        ):
            try:
                project = await asyncio.to_thread(
                    self._project_store.get,
                    intent.project_id,
                    user_id=intent.owner_user_id,
                )
                if (
                    project is None
                    or project.user_id != intent.owner_user_id
                    or not project_uses_factory(project)
                ):
                    await self._complete(intent)
                    return
                members = await asyncio.to_thread(
                    self._conversation_store.get_project_cleanup_family,
                    intent.session_id,
                    label_keys=ROUTING_LABEL_KEYS,
                )
                placements = await asyncio.to_thread(
                    self._conversation_store.get_session_family_placements,
                    intent.session_id,
                )
                if not placements:
                    await self._complete(intent)
                    return
                require_family_in_project(members, project.id, placements)
                request = StarletteRequest({"type": "http", "headers": [], "app": self._app})
                local, remote = await preflight_project_family_archive(
                    request, members, self._conversation_store, reconcile_archived=True
                )
                # An archived peer has its own pending intent, if it still owes a stop.
                # Keep this host's lease when its tunnel moved to another replica.
                remote = [
                    (member, error)
                    for member, error in remote
                    if not member.archived or error.host_id == intent.host_id
                ]
                remote_host_ids = await apply_project_family_cleanup(
                    request,
                    intent.owner_user_id,
                    project,
                    intent.session_id,
                    local,
                    remote,
                    self._conversation_store,
                    queue_remote=True,
                    wait_for_stop=True,
                    defer_unfile=True,
                )
                if intent.host_id in remote_host_ids:
                    await self._release(intent)
                else:
                    await self._complete(intent)
                    if not remote_host_ids:
                        current = await asyncio.to_thread(
                            self._conversation_store.get_project_cleanup_family,
                            intent.session_id,
                            label_keys=ROUTING_LABEL_KEYS,
                        )
                        if not current or all(member.archived for member in current):
                            await unfile_archived_project_family(
                                request,
                                project,
                                intent.session_id,
                                current,
                                self._conversation_store,
                            )
            except OmnigentError as error:
                if error.fields.get("cleanup_code") == "family_spans_projects":
                    await self._complete(intent)
                else:
                    _logger.info(
                        "Project session cleanup remains pending for project %s (%s)",
                        intent.project_id,
                        error.code,
                    )
                    await self._release(intent)
            except Exception:
                _logger.exception(
                    "Project session cleanup remains pending for project %s",
                    intent.project_id,
                )
                await self._release(intent)

    async def _complete(self, intent: ProjectSessionCleanupIntent) -> None:
        await asyncio.to_thread(self._project_store.complete_session_cleanup_intent, intent)

    async def _release(self, intent: ProjectSessionCleanupIntent) -> None:
        await asyncio.to_thread(self._project_store.release_session_cleanup_intent, intent)
