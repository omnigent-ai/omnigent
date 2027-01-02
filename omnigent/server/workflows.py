"""Saved workflows API: named plans their owners can run.

Routes, under ``/v1``, each scoped to the caller:

* ``GET /workflows`` lists the caller's workflows by name, one page at a time.
* ``POST /workflows`` saves one.
* ``GET /workflows/shared`` lists the workflows other people shared with the caller.
* ``GET /workflows/{workflow_id}`` returns one, with its steps.
* ``PATCH /workflows/{workflow_id}`` changes its metadata, steps or planning session.
* ``DELETE /workflows/{workflow_id}`` deletes it.
* ``GET /workflows/{workflow_id}/runs`` lists the sessions that ran it, newest
  first, with where each run's steps stand.
* ``/workflows/{workflow_id}/permissions`` shares it (see ``workflow_permissions``).

Another user's workflow answers 404, unless it is shared with the caller: then
they can read it and its runs in sessions they can read, and run it. Every
change stays with its owner. A write from an agent tool whose session is shared
with edit or comment access is refused, as for memory.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from starlette.datastructures import State

from omnigent.entities import Conversation
from omnigent.entities.session_journal import JournalEntry
from omnigent.entities.workflow import InvalidWorkflowError, Workflow
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_READ, RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.permissions import check_session_access
from omnigent.server.proactive_agent import is_proactive_task
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._sessions.helpers import (
    _session_sandbox_status_cache,
    _session_status_from_cache,
)
from omnigent.server.routes.scheduled_task_permissions import (
    display_names_or_ids,
    request_from_agent,
    scheduled_task_viewer_role,
)
from omnigent.server.routes.workflow_permissions import (
    WorkflowViewerRole,
    readable_workflow,
    register_workflow_permissions_routes,
    stores_workflow_grants,
    workflow_shareable,
)
from omnigent.server.schemas import (
    CreateWorkflowRequest,
    SharedWorkflowList,
    UpdateWorkflowRequest,
    WorkflowDeleted,
    WorkflowList,
    WorkflowObject,
    WorkflowRun,
    WorkflowRunAutomation,
    WorkflowRunList,
    WorkflowRunProgress,
    WorkflowRunStarter,
    WorkflowStep,
    WorkflowSummary,
)
from omnigent.server.session_live_state import has_active_child
from omnigent.server.session_orchestration import (
    require_named_source_private,
    require_owned_session,
)
from omnigent.server.startup_inputs import STARTUP_LABEL
from omnigent.server.workflow_telemetry import log_workflow_saved
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    MAX_SESSION_FAMILY_MEMBERS,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)
from omnigent.stores.permission_store import MAX_SHARED_WORKFLOWS_PAGE_SIZE, PermissionStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore
from omnigent.stores.session_journal_store import SessionJournalStore
from omnigent.stores.workflow_store import (
    WORKFLOW_PAGE_MAX,
    WorkflowNameTakenError,
    WorkflowStore,
    workflow_page_cursor,
)
from omnigent.util.uuid import InvalidUuidError, normalize_uuid, uuid_to_bytes

_logger = logging.getLogger(__name__)

_DEFAULT_PAGE = 50
# Each run on a page costs one status lookup per step, so pages stay small.
_DEFAULT_RUNS_PAGE = 20
_RUNS_PAGE_MAX = 50
_DESCENDANT_RUNS_PAGE = 20
_DESCENDANT_RUNS_PAGE_MAX = 50

# custom-lint: disable-next=workspace-scoped-cache -- keyed by database URL; queries scope rows
_stores: dict[str, WorkflowStore] = {}
_stores_lock = threading.Lock()


def cached_database_urls() -> set[str]:
    """Return a snapshot of cached database URLs for test cleanup."""
    with _stores_lock:
        return set(_stores)


def clear_store_cache(
    database_uri: str, *, predicate: Callable[[object], bool] | None = None
) -> None:
    """Forget the matching store, optionally checking it before removing it."""
    with _stores_lock:
        store = _stores.get(database_uri)
        if predicate is None or (store is not None and predicate(store)):
            _stores.pop(database_uri, None)


def open_store(conversation_store: object) -> WorkflowStore | None:
    """Return the workflow store beside the session metadata, or ``None`` without SQL.

    :param conversation_store: The server's conversation store; workflows live in
        the database at its ``storage_location``.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    with _stores_lock:
        store = _stores.get(location)
        if store is None:
            try:
                store = WorkflowStore(location)
            except Exception:
                _logger.warning("Workflow storage is unavailable", exc_info=True)
                return None
            _stores[location] = store
        return store


def _summary(
    workflow: Workflow,
    *,
    shareable: bool,
    viewer_role: WorkflowViewerRole = "owner",
    owner_display_name: str | None = None,
) -> WorkflowSummary:
    """Serialize a workflow for a list.

    :param shareable: From :func:`workflow_shareable`.
    :param viewer_role: ``"viewer"`` for someone it is shared with.
    :param owner_display_name: The owner's name, for a viewer.
    """
    return WorkflowSummary(
        id=workflow.id,
        name=workflow.name,
        description=workflow.description,
        created_at=workflow.created_at,
        updated_at=workflow.updated_at,
        is_draft=not workflow.steps,
        viewer_role=viewer_role,
        owner_display_name=owner_display_name,
        shareable=shareable,
    )


def _object(
    workflow: Workflow,
    *,
    shareable: bool,
    viewer_role: WorkflowViewerRole = "owner",
    owner_display_name: str | None = None,
) -> WorkflowObject:
    """Serialize a workflow with its steps; the parameters are :func:`_summary`'s."""
    return WorkflowObject(
        **_summary(
            workflow,
            shareable=shareable,
            viewer_role=viewer_role,
            owner_display_name=owner_display_name,
        ).model_dump(),
        steps=[WorkflowStep(**step) for step in workflow.steps],
        planning_session_id=workflow.planning_session_id,
        description_source=workflow.description_source,
    )


def _steps(steps: list[WorkflowStep] | None) -> list[dict[str, Any]] | None:
    return None if steps is None else [step.model_dump() for step in steps]


def _not_found() -> OmnigentError:
    return OmnigentError("Workflow not found", code=ErrorCode.NOT_FOUND)


def _progress(
    plan: JournalEntry, statuses: dict[str, JournalEntry], revision: str | int | None = None
) -> WorkflowRunProgress:
    """Count the run's latest steps by their current status."""
    steps = plan.content.get("steps", [])
    reported = [statuses[step["id"]] for step in steps if step["id"] in statuses]
    counts = Counter(
        statuses[step["id"]].content.get("status") if step["id"] in statuses else None
        for step in steps
    )
    newest = max(reported, key=lambda entry: entry.position, default=None)
    current_revision = revision if revision is not None else plan.content.get("graph_revision")
    if current_revision is None:
        current_revision = plan.position
    skipped = (
        counts[None]
        if newest
        and newest.content.get("status") == "no_work"
        and (
            current_revision <= newest.position
            if isinstance(current_revision, int)
            else current_revision == newest.content.get("graph_revision")
        )
        and all(entry.content.get("status") in ("done", "no_work") for entry in reported)
        else 0
    )
    return WorkflowRunProgress(
        total=len(steps),
        started=counts["started"],
        done=counts["done"],
        needs_input=counts["needs_input"],
        failed=counts["failed"],
        no_work=counts["no_work"],
        skipped=skipped,
    )


def _sessions_below(
    direct: Sequence[Conversation], started: Mapping[str, Sequence[Conversation]]
) -> list[str]:
    """The sessions below a run: each one it started, then the ones that one started.

    :param direct: The sessions the run's session started while the run was current.
    :param started: Each session's own sessions, oldest first, by its ID.
    :returns: Their IDs, each right after the session that started it.
    """
    ordered: list[str] = []
    seen: set[str] = set()
    stack = list(reversed(direct))
    while stack and len(ordered) < MAX_SESSION_FAMILY_MEMBERS:
        session = stack.pop()
        if session.id in seen:
            continue
        seen.add(session.id)
        ordered.append(session.id)
        stack.extend(reversed(started.get(session.id, ())))
    return ordered


def _started_during(
    members: Sequence[Conversation], start: int, end: int | None
) -> list[Conversation]:
    """Those of *members* created while a run was current: from its start until the next run's."""
    return [
        member
        for member in members
        if member.created_at >= start and (end is None or member.created_at < end)
    ]


def _run_active(run: WorkflowRun) -> bool:
    """Whether a run is working or waiting for input, as its row shows it."""
    working = run.is_current and (
        run.session_status == "running" or run.background_work_running or run.sandbox_launching
    )
    return working or run.progress.needs_input > 0


def _sandbox_launching(session: Conversation) -> bool:
    """Whether the session's sandbox launch is under way: neither up nor failed.

    The launching replica caches the launch's stage. Any other replica reads the
    startup label, which the launch keeps on the session until its first messages
    are delivered and which records a failure.
    """
    launch = _session_sandbox_status_cache.get(session.id)
    if launch is not None:
        return launch.stage != "failed"
    return session.labels.get(STARTUP_LABEL) == "pending"


def workflows_enabled(app_state: State | None) -> bool:
    """Whether the server whose ``app.state`` this is enables workflows.

    :param app_state: The server's ``app.state``; ``None`` reads the default flags.
    """
    flags = getattr(app_state, "feature_flags", FeatureFlags())
    return flags.enabled(Feature.WORKFLOWS)


def require_workflows(request: Request) -> None:
    """Reject workflow and journal requests unless the server enables workflows."""
    if not workflows_enabled(request.app.state):
        raise OmnigentError("Workflows are disabled on this server", code=ErrorCode.NOT_FOUND)


def create_workflows_router(
    conversation_store: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    scheduled_task_store: ScheduledTaskStore | None = None,
) -> APIRouter:
    """Build the workflows router, mounted under ``/v1``.

    :param conversation_store: The server's conversation store. Workflows are
        stored in its database; without a SQL backend every route answers 404.
        It also resolves the calling session an agent tool names.
    :param auth_provider: Identifies the caller; ``None`` in single-user mode.
    :param permission_store: Checks whether that calling session is shared
        with edit or comment access, and keeps who each workflow is shared with; ``None``
        disables the check and sharing.
    :param scheduled_task_store: Names the automation whose scheduled run started
        each listed run; ``None`` names none.
    """
    router = APIRouter(dependencies=[Depends(require_workflows)])

    def _store() -> WorkflowStore:
        store = open_store(conversation_store)
        if store is None:
            raise OmnigentError(
                "Workflows are not available on this server", code=ErrorCode.NOT_FOUND
            )
        return store

    def _shareable(workflow_id: str) -> bool:
        return workflow_shareable(permission_store, workflow_id)

    def _load_owned(request: Request, workflow_id: str) -> Workflow:
        """The caller's workflow, or the 404 every workflow route gives. Blocking."""
        workflow = _store().get(workflow_id, user_id=require_user(request, auth_provider))
        if workflow is None:
            raise _not_found()
        return workflow

    async def _readable_workflow(
        request: Request, workflow_id: str
    ) -> tuple[Workflow, WorkflowViewerRole]:
        """A workflow its owner or someone it is shared with may read, or the 404."""
        user_id = require_user(request, auth_provider)
        found = await asyncio.to_thread(
            readable_workflow,
            _store(),
            workflow_id,
            user_id,
            permission_store=permission_store,
        )
        if found is None:
            raise _not_found()
        return found

    async def _owner_names(workflows: Sequence[Workflow]) -> dict[str, str]:
        """Display names for the owners of workflows shown to a viewer, in one batch."""
        owners = sorted({workflow.user_id for workflow in workflows})
        if not owners or permission_store is None:
            return {}
        return await asyncio.to_thread(display_names_or_ids, permission_store, owners)

    async def _writer(request: Request) -> str | None:
        """The caller, once an agent tool's write from a shared session is refused."""
        user_id = require_user(request, auth_provider)
        await asyncio.to_thread(
            require_named_source_private,
            request,
            user_id,
            conversation_store,
            permission_store,
            owner_private=True,
        )
        return user_id

    @router.get("/workflows", response_model=WorkflowList)
    async def list_workflows(
        request: Request,
        limit: int = Query(default=_DEFAULT_PAGE, ge=1, le=WORKFLOW_PAGE_MAX),
        after: str | None = None,
        name: str | None = None,
    ) -> WorkflowList:
        """List the caller's workflows by name, without their steps.

        :param limit: Page size, e.g. ``50``.
        :param after: The previous page's ``next_cursor``; legacy workflow IDs also work.
        :param name: Only the workflow with this exact name, for ``/workflow <name>``.
        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 400 for
            an invalid cursor or a foreign workflow ID.
        """
        user_id = require_user(request, auth_provider)
        store = _store()
        try:
            page, has_more = await asyncio.to_thread(
                store.list_page,
                user_id=user_id,
                limit=limit,
                after=after,
                name=name,
            )
        except InvalidWorkflowError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        return WorkflowList(
            data=[_summary(workflow, shareable=_shareable(workflow.id)) for workflow in page],
            first_id=page[0].id if page else None,
            last_id=page[-1].id if page else None,
            next_cursor=workflow_page_cursor(page[-1]) if has_more and page else None,
            has_more=has_more,
        )

    @router.post("/workflows", response_model=WorkflowObject)
    async def create_workflow(request: Request, body: CreateWorkflowRequest) -> WorkflowObject:
        """Save a workflow owned by the caller.

        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 400 for
            an invalid field or steps too large to store, 409 if the caller
            already has a workflow with this name.
        """
        user_id = await _writer(request)
        store = _store()
        try:
            workflow = await asyncio.to_thread(
                store.create,
                user_id=user_id,
                name=body.name,
                description=body.description,
                steps=_steps(body.steps),
            )
        except InvalidWorkflowError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        except WorkflowNameTakenError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.ALREADY_EXISTS) from exc
        log_workflow_saved(
            workflow,
            created=True,
            plan_saved=True,
            source_session_id=request.headers.get(ORCHESTRATION_SOURCE_HEADER),
        )
        return _object(workflow, shareable=_shareable(workflow.id))

    # Before ``/workflows/{workflow_id}``, which would otherwise match ``shared``.
    @router.get("/workflows/shared", response_model=SharedWorkflowList)
    async def list_shared_workflows(
        request: Request,
        limit: int = Query(default=_DEFAULT_PAGE, ge=1, le=MAX_SHARED_WORKFLOWS_PAGE_SIZE),
        after: str | None = Query(
            default=None, max_length=64, description="Cursor: a previous page's next_cursor"
        ),
    ) -> SharedWorkflowList:
        """List one page of the workflows other people shared with the caller.

        A grant to the caller or to any of their groups counts, and each workflow is
        listed once, ordered by ID. Deleted workflows, those of deleted accounts and the
        caller's own are left out, so a page can be short, or empty while
        ``next_cursor`` is set. Each item
        has ``viewer_role`` ``"viewer"`` and the owner's ``owner_display_name``. Empty
        on a server that cannot share workflows and for the local user.

        :param limit: Max workflows to return (1–100, default 50).
        :param after: Cursor, a previous page's ``next_cursor``.
        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 403 for an
            agent's request, 400 for a malformed cursor.
        """
        if request_from_agent(request):
            raise OmnigentError(
                "Agents cannot list the workflows shared with you", code=ErrorCode.FORBIDDEN
            )
        user_id = require_user(request, auth_provider)
        if user_id in (None, RESERVED_USER_LOCAL) or not stores_workflow_grants(permission_store):
            return SharedWorkflowList()
        assert permission_store is not None and user_id is not None
        try:
            cursor = uuid_to_bytes(after).hex() if after is not None else None
        except InvalidUuidError as exc:
            raise OmnigentError(
                "Invalid shared workflows cursor", code=ErrorCode.INVALID_INPUT
            ) from exc
        store = _store()

        def page() -> tuple[list[Workflow], str | None]:
            principals = permission_store.caller_principals(user_id)
            workflow_ids, next_cursor = permission_store.list_workflows_shared_with(
                principals, limit=limit, after_workflow_id=cursor
            )
            loaded = store.get_many(workflow_ids)
            # A deleted owner's workflows stop being shared before their cleanup ends.
            deleted = permission_store.deleted_accounts(
                [workflow.user_id for workflow in loaded.values()]
            )
            shared = [
                workflow
                for workflow_id in workflow_ids
                if (workflow := loaded.get(workflow_id)) is not None
                and workflow.user_id != user_id
                and workflow.user_id not in deleted
            ]
            return shared, next_cursor

        shared, next_cursor = await asyncio.to_thread(page)
        names = await _owner_names(shared)
        return SharedWorkflowList(
            data=[
                _summary(
                    workflow,
                    shareable=_shareable(workflow.id),
                    viewer_role="viewer",
                    owner_display_name=names.get(workflow.user_id, workflow.user_id),
                )
                for workflow in shared
            ],
            next_cursor=next_cursor,
        )

    @router.get("/workflows/{workflow_id}", response_model=WorkflowObject)
    async def get_workflow(request: Request, workflow_id: str) -> WorkflowObject:
        """Return a workflow the caller owns or that is shared with them, with its steps.

        ``viewer_role`` says which, and someone it is shared with also gets the owner's
        ``owner_display_name``. Agents read shared workflows too, so a run of one can
        load its description.

        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 404 if
            the caller can't read such a workflow.
        """
        workflow, role = await _readable_workflow(request, workflow_id)
        owner_name = None
        if role == "viewer":
            owner_name = (await _owner_names([workflow])).get(workflow.user_id, workflow.user_id)
        return _object(
            workflow,
            shareable=_shareable(workflow.id),
            viewer_role=role,
            owner_display_name=owner_name,
        )

    @router.patch("/workflows/{workflow_id}", response_model=WorkflowObject)
    async def update_workflow(
        request: Request, workflow_id: str, body: UpdateWorkflowRequest
    ) -> WorkflowObject:
        """Change one of the caller's workflows; fields left out keep their values.

        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 400 for
            an invalid field, 404 if the caller has no such workflow, 409 if
            another of the caller's workflows has the new name.
        """
        user_id = await _writer(request)
        store = _store()
        planning_session_id = body.planning_session_id
        if planning_session_id is not None:
            if await asyncio.to_thread(store.get, workflow_id, user_id=user_id) is None:
                raise _not_found()
            planning_session_id = normalize_uuid(planning_session_id)
            if planning_session_id is None:
                raise OmnigentError("Invalid planning session ID", code=ErrorCode.INVALID_INPUT)
            if user_id not in (None, RESERVED_USER_LOCAL) and permission_store is not None:
                assert user_id is not None
                await asyncio.to_thread(
                    require_owned_session,
                    planning_session_id,
                    user_id,
                    conversation_store,
                    permission_store,
                    private=True,
                    owner_private=True,
                )
            else:
                session = await asyncio.to_thread(
                    conversation_store.get_conversation, planning_session_id
                )
                if session is None or session.archived:
                    raise OmnigentError("Planning session not found", code=ErrorCode.NOT_FOUND)
        description_source = body.description_source
        if description_source is not None:
            try:
                uuid_to_bytes(description_source)
            except InvalidUuidError as exc:
                raise OmnigentError(
                    "description_source must be a journal entry ID", code=ErrorCode.INVALID_INPUT
                ) from exc
            description_source = normalize_uuid(description_source)
        try:
            workflow = await asyncio.to_thread(
                store.update,
                workflow_id,
                user_id=user_id,
                name=body.name,
                description=body.description,
                expected_description=body.expected_description,
                description_source=description_source,
                steps=_steps(body.steps),
                planning_session_id=planning_session_id,
            )
        except InvalidWorkflowError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
        except WorkflowNameTakenError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.ALREADY_EXISTS) from exc
        if workflow is None:
            raise _not_found()
        log_workflow_saved(
            workflow,
            created=False,
            plan_saved=body.steps is not None,
            source_session_id=request.headers.get(ORCHESTRATION_SOURCE_HEADER),
        )
        return _object(workflow, shareable=_shareable(workflow.id))

    @router.delete("/workflows/{workflow_id}", response_model=WorkflowDeleted)
    async def delete_workflow(request: Request, workflow_id: str) -> WorkflowDeleted:
        """Delete one of the caller's workflows, and then who it was shared with.

        Grants a failed cleanup leaves are inert, since readers check the workflow.

        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 404 if
            the caller has no such workflow.
        """
        user_id = await _writer(request)
        deleted = await asyncio.to_thread(_store().delete, workflow_id, user_id=user_id)
        if not deleted:
            raise _not_found()
        if stores_workflow_grants(permission_store):
            assert permission_store is not None
            try:
                await asyncio.to_thread(
                    permission_store.delete_for_workflow,
                    normalize_uuid(workflow_id) or workflow_id,
                )
            except Exception:
                _logger.exception(
                    "could not delete the grants of deleted workflow %s", workflow_id
                )
        return WorkflowDeleted(id=workflow_id)

    def _readable(user_id: str | None, session: Conversation) -> bool:
        if permission_store is None:
            return True
        return check_session_access(
            user_id, session.id, LEVEL_READ, permission_store, conversation_store, session
        )

    def _runs(
        journal: SessionJournalStore, plans: Sequence[JournalEntry], user_id: str | None
    ) -> list[WorkflowRun]:
        """The page's runs in sessions the caller can read, with their progress."""
        from omnigent.server.session_journal import entry_to_response

        session_ids = [plan.conversation_id for plan in plans]
        sessions = conversation_store.get_conversations(session_ids)
        readable = [
            plan
            for plan in plans
            if plan.conversation_id in sessions
            and _readable(user_id, sessions[plan.conversation_id])
        ]
        latest_plans = journal.run_latest_plans(readable)
        revisions = journal.plan_graph_revisions(latest_plans)
        statuses = journal.plan_step_statuses(latest_plans)
        current_plans = journal.current_run_plan_ids(readable)
        runs = []
        for plan, latest_plan, revision, step_statuses in zip(
            readable, latest_plans, revisions, statuses, strict=True
        ):
            session = sessions[plan.conversation_id]
            is_current = (
                plan.id in current_plans
                and plan.scheduled_task_run_id == session.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
            )
            runs.append(
                WorkflowRun(
                    id=plan.id,
                    workflow_id=plan.workflow_id or "",
                    plan_graph_revision=revision,
                    session_id=plan.conversation_id,
                    title=session.title or "",
                    started_at=plan.created_at,
                    is_current=is_current,
                    session_status=(
                        "running"
                        if has_active_child(session.id)
                        else _session_status_from_cache(session.id, session.live_status)
                    )
                    if is_current
                    else "idle",
                    background_work_running=is_current and session.background_work_running is True,
                    sandbox_launching=is_current and _sandbox_launching(session),
                    archived=session.archived,
                    progress=_progress(latest_plan, step_statuses, revision),
                    steps=[WorkflowStep(**step) for step in latest_plan.content.get("steps", [])],
                    statuses=[entry_to_response(entry) for entry in step_statuses.values()],
                )
            )
        return runs

    def _family(
        session_ids: Sequence[str],
    ) -> tuple[dict[str, Conversation], dict[str, list[Conversation]]]:
        """The sessions' families, by ID, and the sessions each one started, oldest first.

        The sessions a session starts join its family, so one family read finds
        them, and a creator label records which session started each one.
        """
        sessions = conversation_store.get_conversations(list(session_ids))
        families = conversation_store.get_session_families(
            list(dict.fromkeys(s.family_id for s in sessions.values() if s.family_id))
        )
        known = {member.id: member for family in families.values() for member in family}
        known.update(sessions)
        started: dict[str, list[Conversation]] = {}
        for member in known.values():
            if starter := member.labels.get(CREATED_BY_SESSION_LABEL_KEY):
                started.setdefault(starter, []).append(member)
        for members in started.values():
            members.sort(key=lambda member: (member.created_at, member.id))
        return known, started

    def _below(
        journal: SessionJournalStore,
        plans: Sequence[JournalEntry],
        known: Mapping[str, Conversation],
        started: Mapping[str, Sequence[Conversation]],
        user_id: str | None,
    ) -> tuple[dict[str, list[str]], dict[str, JournalEntry]]:
        """Each run's readable descendant sessions that began workflow runs, and those runs.

        A run ends when its session begins its next run, so a session that
        reruns lists each run's sessions under that run only. That holds at
        every level: a session below a run follows only the sessions it started
        during the workflow run it began with, and a session with no workflow
        run follows all of its own.

        :param plans: The plans that started the runs.
        :returns: The session IDs below each run, in order, by the run's ID, and
            each such session's first plan, by session ID.
        """
        ends = journal.next_run_starts(plans)
        direct = {
            plan.id: _started_during(started.get(plan.conversation_id, ()), plan.created_at, end)
            for plan, end in zip(plans, ends, strict=True)
        }
        children: dict[str, list[Conversation]] = {}
        first_runs: dict[str, JournalEntry] = {}
        # Each family gets its own budget, so a page of runs in different
        # families lists every one's runs, as each run's own page does.
        visited: Counter[str] = Counter()
        frontier = [member.id for members in direct.values() for member in members]
        while frontier:
            level = []
            for session_id in dict.fromkeys(frontier):
                family = known[session_id].family_id or session_id
                if session_id in children or visited[family] >= MAX_SESSION_FAMILY_MEMBERS:
                    continue
                visited[family] += 1
                level.append(session_id)
            if not level:
                break
            found = journal.first_workflow_runs(level)
            first_runs.update(found)
            run_ends = dict(zip(found, journal.next_run_starts(list(found.values())), strict=True))
            frontier = []
            for session_id in level:
                own = list(started.get(session_id, ()))
                if (plan := found.get(session_id)) is not None:
                    own = _started_during(own, plan.created_at, run_ends[session_id])
                children[session_id] = own
                frontier.extend(member.id for member in own)
        below = {
            run_id: [
                session_id
                for session_id in _sessions_below(members, children)
                if session_id in first_runs and _readable(user_id, known[session_id])
            ]
            for run_id, members in direct.items()
        }
        return below, first_runs

    def _started_by(
        known: dict[str, Conversation], user_id: str | None
    ) -> Callable[[str], WorkflowRunStarter | None]:
        """Name the session that started each session, when the caller can read it."""
        starter_ids = {
            starter
            for member in known.values()
            if (starter := member.labels.get(CREATED_BY_SESSION_LABEL_KEY))
            and starter not in known
        }
        if starter_ids:
            known.update(conversation_store.get_conversations(list(starter_ids)))

        def started_by(session_id: str) -> WorkflowRunStarter | None:
            session = known.get(session_id)
            starter = (
                known.get(session.labels.get(CREATED_BY_SESSION_LABEL_KEY, ""))
                if session
                else None
            )
            if starter is None or not _readable(user_id, starter):
                return None
            return WorkflowRunStarter(session_id=starter.id, title=starter.title or "")

        return started_by

    def _descendant_page(
        journal: SessionJournalStore,
        below: Sequence[str],
        first_runs: Mapping[str, JournalEntry],
        user_id: str | None,
        *,
        after: str | None,
        limit: int,
    ) -> tuple[list[WorkflowRun], str | None]:
        """One page of a run's descendant runs, after the session *after* names.

        :raises OmnigentError: 400 if *after* isn't below the run.
        """
        start = 0
        if after is not None:
            if after not in below:
                raise OmnigentError("Invalid descendant runs cursor", code=ErrorCode.INVALID_INPUT)
            start = below.index(after) + 1
        page = below[start : start + limit]
        runs = _runs(journal, [first_runs[session_id] for session_id in page], user_id)
        more = start + limit < len(below)
        return runs, page[-1] if more and page else None

    def _name_workflows(runs: Sequence[WorkflowRun], user_id: str | None) -> None:
        """Name each run's workflow, and its descendants', if the caller can read it.

        A workflow shared by a deleted owner goes unnamed, as it is unreadable.
        """
        every = [*runs, *(descendant for run in runs for descendant in run.descendant_runs)]
        workflow_ids = list(dict.fromkeys(run.workflow_id for run in every if run.workflow_id))
        names = _store().names(workflow_ids, user_id=user_id)
        others = [workflow_id for workflow_id in workflow_ids if workflow_id not in names]
        if others and user_id not in (None, RESERVED_USER_LOCAL):
            assert user_id is not None
            if stores_workflow_grants(permission_store):
                assert permission_store is not None
                principals = permission_store.caller_principals(user_id)
                # Grants first: get_many reads whoever owns a workflow.
                granted = [
                    workflow_id
                    for workflow_id in others
                    if permission_store.resolve_workflow_access(principals, workflow_id)
                    is not None
                ]
                shared = _store().get_many(granted) if granted else {}
                deleted = permission_store.deleted_accounts(
                    [workflow.user_id for workflow in shared.values()]
                )
                for workflow_id, workflow in shared.items():
                    if workflow.user_id not in deleted:
                        names[workflow_id] = workflow.name
        for run in every:
            run.workflow_name = names.get(run.workflow_id)

    def _link_runs(
        journal: SessionJournalStore,
        runs: list[WorkflowRun],
        plans: Sequence[JournalEntry],
        user_id: str | None,
    ) -> list[WorkflowRun]:
        """Add who started each run and the first page of the workflow runs below it.

        :param plans: The plans that started *runs*, among others.
        """
        known, started = _family([run.session_id for run in runs])
        by_id = {plan.id: plan for plan in plans}
        below, first_runs = _below(
            journal, [by_id[run.id] for run in runs], known, started, user_id
        )
        started_by = _started_by(known, user_id)
        for run in runs:
            ids = below[run.id]
            run.started_by = started_by(run.session_id)
            run.descendant_run_count = len(ids)
            run.descendant_runs, run.descendant_runs_cursor = _descendant_page(
                journal, ids, first_runs, user_id, after=None, limit=_DESCENDANT_RUNS_PAGE
            )
            # A run past the first page that's working or waiting opens the list too.
            off_page = ids[_DESCENDANT_RUNS_PAGE:] if run.descendant_runs_cursor else []
            run.descendant_runs_active = any(map(_run_active, run.descendant_runs)) or (
                bool(off_page)
                and any(
                    map(
                        _run_active,
                        _runs(
                            journal, [first_runs[session_id] for session_id in off_page], user_id
                        ),
                    )
                )
            )
            for descendant in run.descendant_runs:
                descendant.started_by = started_by(descendant.session_id)
        _name_workflows(runs, user_id)
        return runs

    def _name_automations(
        request: Request, runs: Sequence[WorkflowRun], user_id: str | None
    ) -> None:
        """
        Name the automation whose scheduled run started each run's session, when the
        caller may see that automation. Blocking.
        """
        if scheduled_task_store is None:
            return
        sessions = conversation_store.get_conversations([run.session_id for run in runs])
        origins = {
            session_id: task_id
            for session_id, session in sessions.items()
            if (task_id := session.labels.get(SCHEDULED_TASK_ORIGIN_LABEL_KEY))
        }
        if not origins:
            return
        tasks = scheduled_task_store.get_many(sorted(set(origins.values())))
        caller_id = None if user_id == RESERVED_USER_LOCAL else user_id
        for run in runs:
            task = tasks.get(origins.get(run.session_id, ""))
            if (
                task is not None
                and not is_proactive_task(task)
                and scheduled_task_viewer_role(request, task, caller_id, permission_store)
            ):
                run.automation = WorkflowRunAutomation(id=task.id, name=task.name)

    def _readable_session(user_id: str | None, session_id: str) -> Conversation | None:
        try:
            session = conversation_store.get_conversation(uuid_to_bytes(session_id).hex())
        except InvalidUuidError:
            return None
        return session if session is not None and _readable(user_id, session) else None

    @router.get("/workflows/{workflow_id}/runs", response_model=WorkflowRunList)
    async def list_workflow_runs(
        request: Request,
        workflow_id: str,
        limit: int = Query(default=_DEFAULT_RUNS_PAGE, ge=1, le=_RUNS_PAGE_MAX),
        before: str | None = None,
        session_id: str | None = None,
    ) -> WorkflowRunList:
        """List the runs of a workflow the caller owns or that is shared with them, newest first.

        A run is the plan that named the workflow, so a session that ran it
        twice is listed twice. Sessions the caller can't read are left out, so
        someone a workflow is shared with sees their own runs, and its owner
        doesn't see theirs; a page can be short while ``next_cursor`` is set.
        Each run names the session that started it and the workflow runs below it.

        :param limit: Page size, e.g. ``20``.
        :param before: The previous page's ``next_cursor``.
        :param session_id: Only that session's current run, when it follows this
            workflow, e.g. for its Tasks tab. Read access to the session stands
            in for owning the workflow, so people it is shared with see it too.
        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 404 if
            the caller can't read such a workflow or the session, 400 for an
            invalid cursor.
        """
        # Imported here: the journal router checks workflows through this module.
        from omnigent.server.session_journal import open_store as open_journal_store

        user_id = require_user(request, auth_provider)
        journal = open_journal_store(conversation_store)
        next_cursor = None
        if session_id is not None:
            session = await asyncio.to_thread(_readable_session, user_id, session_id)
            if session is None:
                raise _not_found()
            if journal is None:
                return WorkflowRunList()
            plan = await asyncio.to_thread(journal.current_workflow_run, session.id)
            wanted = normalize_uuid(workflow_id)
            # An automation's next occurrence ends the run before its first journal write.
            occurrence = session.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY)
            plans = (
                [plan]
                if plan is not None
                and plan.workflow_id == wanted
                and plan.scheduled_task_run_id == occurrence
                else []
            )
        else:
            workflow, _ = await _readable_workflow(request, workflow_id)
            if journal is None:
                return WorkflowRunList()
            try:
                page = await asyncio.to_thread(
                    journal.list_workflow_runs, workflow.id, limit=limit, before=before
                )
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            plans, next_cursor = page.plans, page.next_cursor

        def runs(store: SessionJournalStore) -> list[WorkflowRun]:
            listed = _runs(store, plans, user_id)
            if not listed:
                return listed
            _name_automations(request, listed, user_id)
            return _link_runs(store, listed, plans, user_id)

        data = await asyncio.to_thread(runs, journal)
        return WorkflowRunList(data=data, next_cursor=next_cursor)

    @router.get(
        "/workflows/{workflow_id}/runs/{run_id}/descendant_runs", response_model=WorkflowRunList
    )
    async def list_workflow_run_descendants(
        request: Request,
        workflow_id: str,
        run_id: str,
        session_id: str,
        after: str | None = None,
        limit: int = Query(default=_DESCENDANT_RUNS_PAGE, ge=1, le=_DESCENDANT_RUNS_PAGE_MAX),
    ) -> WorkflowRunList:
        """List the workflow runs below a run, in the order its ``descendant_runs`` start.

        Read access to the run's session stands in for owning the workflow, as
        with the runs list's ``session_id``.

        :param run_id: The run's ID.
        :param session_id: The session that ran it.
        :param after: The previous page's cursor, e.g. the run's ``descendant_runs_cursor``.
        :param limit: Page size, e.g. ``20``.
        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 404 if
            the caller can't read the session or it has no such run of this
            workflow, 400 for an invalid cursor.
        """
        from omnigent.server.session_journal import open_store as open_journal_store

        user_id = require_user(request, auth_provider)
        session = await asyncio.to_thread(_readable_session, user_id, session_id)
        journal = open_journal_store(conversation_store)
        if session is None or journal is None:
            raise _not_found()

        def page(store: SessionJournalStore) -> WorkflowRunList:
            plan = store.get_entry(session.id, run_id)
            if (
                plan is None
                or plan.kind != "plan"
                or plan.workflow_id is None
                or plan.workflow_id != normalize_uuid(workflow_id)
            ):
                raise _not_found()
            known, started = _family([session.id])
            below, first_runs = _below(store, [plan], known, started, user_id)
            runs, cursor = _descendant_page(
                store, below[plan.id], first_runs, user_id, after=after, limit=limit
            )
            started_by = _started_by(known, user_id)
            for run in runs:
                run.started_by = started_by(run.session_id)
            _name_workflows(runs, user_id)
            return WorkflowRunList(data=runs, next_cursor=cursor)

        return await asyncio.to_thread(page, journal)

    register_workflow_permissions_routes(
        router, load_owned_workflow=_load_owned, permission_store=permission_store
    )
    return router
