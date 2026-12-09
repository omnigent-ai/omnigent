"""Keep Factory roles bound to live sessions without depending on a browser.

Each pass discovers one project, reads at most twenty roles and attempts two starts.
Local retry state bounds crash loops; durable bindings and start keys arbitrate replicas.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any

from fastapi import Request

from omnigent.db.db_models import current_workspace_id
from omnigent.factory.access import FactoryCaller
from omnigent.factory.background import background_scope
from omnigent.factory.identity_sessions import (
    ROLE_LIFECYCLE_LABEL_KEYS,
    HostDiscoveryPending,
    role_host_id,
    start_identity_session,
    unplaced_native_role_session,
)
from omnigent.factory.identity_store import retired_identities
from omnigent.factory.project_settings import auto_start_roles, factory_settings
from omnigent.factory.runtime import FactoryRuntime
from omnigent.planes.http_client import HttpRoleSessions
from omnigent.server.auth import LEVEL_MANAGE, RESERVED_USER_LOCAL
from omnigent.stores.conversation_store import ARCHIVED_AT_LABEL_KEY, PROJECT_IDENTITY_LABEL_KEY
from omnigent.util.session_lifecycle import (
    ARCHIVE_UNDO_GRACE_SECONDS,
    RUNNER_CRASH_SEAL_LABEL_KEY,
    is_session_closed,
    runner_crash_seal,
)

_logger = logging.getLogger(__name__)
ALL_ROLES = True
ROLES_PER_PASS = 20
STARTS_PER_PASS = 2
START_SECONDS = 5.0
_STATE_LIMIT = 1000


@dataclass
class _Retry:
    failures: int = 0
    not_before: float = 0
    ended: tuple[str, str | None] | None = None
    error: dict[str, str] | None = None
    starting: bool = False


class FactoryRoleKeepalive:
    """Session-plane triggers and bounded reconciliation, sharing the explicit start path."""

    def __init__(
        self,
        app: Any,
        runtime: FactoryRuntime,
        owner_scope: Callable[[str | None], AbstractContextManager[Any]],
    ) -> None:
        self.app, self.runtime, self.owner_scope = app, runtime, owner_scope
        self._wall_clock = time.time
        self._cursor: tuple[int, str] | None = None
        self._discover_next = False
        self._role_cursors: OrderedDict[tuple[int, str], str | None] = OrderedDict()
        self._owner_wakes: OrderedDict[tuple[int, str | None], str | None] = OrderedDict()
        self._owners: OrderedDict[tuple[int, str], str | None] = OrderedDict()
        self._pending: OrderedDict[tuple[int, str], None] = OrderedDict()
        self._retry: OrderedDict[tuple[int, str, str], _Retry] = OrderedDict()
        self._crashed: OrderedDict[tuple[int, str, str], tuple[str, str | None, str | None]] = (
            OrderedDict()
        )
        self._lock = threading.RLock()
        self._pass_lock = asyncio.Lock()
        self._wake: Callable[[], None] = lambda: None
        self.enabled = False

    def open(self) -> bool:
        return self.enabled and self.runtime.may_be_enabled() and self.runtime.background_enabled()

    def attach(self, wake: Callable[[], None]) -> None:
        self._wake = wake
        self.enabled = True

    def detach(self) -> None:
        self.enabled = False
        self._wake = lambda: None

    def wake(
        self, project_id: str | None = None, *, reset: bool = False, identity_id: str | None = None
    ) -> None:
        if not self.open():
            return
        workspace = current_workspace_id()
        with self._lock:
            if reset:
                for key in list(self._retry):
                    if (
                        key[0] == workspace
                        and (project_id is None or key[1] == project_id)
                        and (identity_id is None or key[2] == identity_id)
                    ):
                        state = self._retry[key]
                        state.failures, state.not_before, state.error = 0, 0, None
            if project_id is not None:
                self._pending[(workspace, project_id)] = None
                self._trim(self._pending)
        self._wake()

    def owner_available(self, owner_id: str | None) -> None:
        """Queue a bounded owner-project walk, without borrowing a request's authority."""
        if not self.open():
            return
        workspace = current_workspace_id()
        if not self.runtime.authenticated and owner_id == RESERVED_USER_LOCAL:
            owner_id = None
        self.runtime.role_host_discovery.reset_owner(owner_id or RESERVED_USER_LOCAL)
        with self._lock:
            self._owner_wakes[(workspace, owner_id)] = None
            self._trim(self._owner_wakes)
            for key, state in self._retry.items():
                if key[0] == workspace and self._owners.get(key[:2], object()) == owner_id:
                    state.failures, state.not_before, state.error = 0, 0, None
        self._wake()

    @staticmethod
    def _trim(values: OrderedDict) -> None:
        while len(values) > _STATE_LIMIT:
            values.popitem(last=False)

    def _state(self, key: tuple[int, str, str]) -> _Retry:
        with self._lock:
            state = self._retry.setdefault(key, _Retry())
            self._retry.move_to_end(key)
            self._trim(self._retry)
            return state

    def _failure(self, state: _Retry, ended: tuple[str, str | None] | None = None) -> None:
        if ended is not None and state.ended == ended:
            return
        state.failures = min(state.failures + 1, 6)
        state.not_before = self.runtime._monotonic() + min(60 * 2 ** (state.failures - 1), 1800)
        if ended is not None:
            state.ended = ended

    def ended(self, session: Any, *, crashed: bool = False) -> None:
        if not self.open():
            return
        # Archive teardown reports a process exit too; Undo must not inherit a crash marker.
        if getattr(session, "archived", False):
            crashed = False
        identity_id = session.labels.get(PROJECT_IDENTITY_LABEL_KEY)
        if not session.project_id or not identity_id:
            return
        key = (current_workspace_id(), session.project_id, identity_id)
        state = self._state(key)
        ended = (session.id, getattr(session, "runner_id", None))
        if state.ended == ended and (
            not crashed
            or self._crashed.get(key)
            == (session.id, getattr(session, "runner_id", None), getattr(session, "host_id", None))
        ):
            return
        # Deletes carry only id/project/labels. Treat an unobserved lifetime conservatively.
        created_at = getattr(session, "created_at", None)
        if created_at is None or time.time() - created_at < 600:
            self._failure(state, ended)
        else:
            state.failures, state.not_before, state.ended = 0, 0, ended
        if crashed:
            with self._lock:
                self._crashed[key] = (
                    session.id,
                    getattr(session, "runner_id", None),
                    getattr(session, "host_id", None),
                )
                self._trim(self._crashed)
        self.wake(session.project_id)

    def status(self, project_id: str, identity_id: str) -> dict[str, Any]:
        with self._lock:
            state = self._retry.get((current_workspace_id(), project_id, identity_id))
            if state is None or not self.open():
                return {"state": "waiting"}
            return {
                "state": "starting" if state.starting else "waiting",
                **({"error": state.error} if state.error else {}),
            }

    async def run_pass(self) -> None:
        if not self.open() or self._pass_lock.locked():
            return
        async with self._pass_lock:
            if not await asyncio.to_thread(self.runtime.tables_ready):
                return
            with self._lock:
                prefer_discovery = self._discover_next
                pending = (
                    self._pending.popitem(last=False)[0]
                    if self._pending and not self._discover_next
                    else None
                )
                self._discover_next = not self._discover_next
            with self._lock:
                owner_page = (
                    self._owner_wakes.popitem(last=False)
                    if pending is None and self._owner_wakes and not prefer_discovery
                    else None
                )
            if owner_page is not None and self.runtime._project_store is not None:
                (workspace, owner_id), after_id = owner_page
                try:
                    with background_scope(workspace):
                        projects, more = await asyncio.to_thread(
                            self.runtime._project_store.list_page,
                            user_id=owner_id,
                            limit=1,
                            after_id=after_id,
                        )
                except Exception:
                    with self._lock:
                        self._owner_wakes.setdefault((workspace, owner_id), after_id)
                    raise
                if projects:
                    pending = (workspace, projects[0].id)
                    with self._lock:
                        if more:
                            self._owner_wakes.setdefault((workspace, owner_id), projects[0].id)
                        self._owners[pending] = owner_id
                        self._trim(self._owners)
                        for retry_key, state in self._retry.items():
                            if retry_key[:2] == pending:
                                state.failures, state.not_before, state.error = 0, 0, None
            if pending is None:
                pending = await asyncio.to_thread(
                    self.runtime.identities.next_project, self._cursor
                )
                self._cursor = pending
                if pending is None:
                    with self._lock:
                        pending = self._pending.popitem(last=False)[0] if self._pending else None
            if pending is None or not self.open():
                return
            try:
                with background_scope(pending[0]):
                    await self._project(pending[1])
            except Exception:
                _logger.warning("Could not reconcile Factory role sessions", exc_info=True)

    async def _project(self, project_id: str) -> None:
        project = await asyncio.to_thread(self.runtime.project, project_id, refresh_gate=False)
        if project is None or not await asyncio.to_thread(self.runtime.project_active, project):
            return
        store = self.runtime.conversation_store
        if store is None:
            return
        key = (current_workspace_id(), project_id)
        self._owners[key] = project.user_id
        self._trim(self._owners)
        page = await asyncio.to_thread(
            self.runtime.identities.list_identities,
            project_id,
            after=self._role_cursors.get(key),
            limit=ROLES_PER_PASS,
        )
        self._trim(self._role_cursors)
        retired = retired_identities(factory_settings(project.config))
        authorized = auto_start_roles(factory_settings(project.config))
        attempts = 0
        for identity in page.items:
            if not self.open() or attempts >= STARTS_PER_PASS:
                break
            previous_role = self._role_cursors.get(key)
            self._role_cursors[key] = f"{identity.created_at}:{identity.id}"
            if (
                identity.id not in authorized
                or identity.id in retired
                or (not ALL_ROLES and not identity.is_lead)
            ):
                continue
            request = Request(
                {"type": "http", "app": self.app, "headers": [], "method": "POST", "path": "/"}
            )
            state_key = (*key, identity.id)
            with self._lock:
                state = self._retry.get(state_key, _Retry())
            session = (
                await asyncio.to_thread(
                    store.get_conversation,
                    identity.active_session_id,
                    label_keys=ROLE_LIFECYCLE_LABEL_KEYS,
                )
                if identity.active_session_id
                else None
            )
            if session is not None and (
                session.project_id != project.id
                or session.labels.get(PROJECT_IDENTITY_LABEL_KEY) != identity.id
            ):
                session = None
            crash = self._crashed.get(state_key)
            if crash is not None and (
                session is None or crash != (session.id, session.runner_id, session.host_id)
            ):
                self._crashed.pop(state_key, None)
                crash = None
            crashed = crash[0] if crash is not None else None
            if (
                session is not None
                and session.labels.get("omnigent.last_task_error_code")
                in ("runner_process_crash", "runner_failed_to_start")
                and session.labels.get("omnigent.last_task_error_runner_id") == session.runner_id
                and session.host_id is not None
                and session.labels.get("omnigent.last_task_error_host_id") == session.host_id
                and session.labels.get(RUNNER_CRASH_SEAL_LABEL_KEY)
                == runner_crash_seal(session.id, session.labels)
            ):
                crashed = session.id
                self.ended(session, crashed=True)
            live = (
                session is not None
                and not session.archived
                and not is_session_closed(session.labels, session.title)
            )
            if (
                live
                and session is not None
                and session.id != crashed
                and (
                    isinstance(self.app.state.role_sessions, HttpRoleSessions)
                    or not await asyncio.to_thread(
                        unplaced_native_role_session, self.runtime, session
                    )
                )
            ):
                state.error = None
                state.ended = None
                if time.time() - session.created_at >= 600:
                    state.failures = 0
                continue
            if session is not None and not live:
                self.ended(session)
            with self._lock:
                state = self._retry.get(state_key, state)
            if session is not None and session.archived:
                try:
                    archived_at = float(session.labels.get(ARCHIVED_AT_LABEL_KEY, ""))
                except ValueError:
                    archived_at = session.updated_at or session.created_at
                # Stored archive seconds survive resets, fast Undo/re-archive and replica moves.
                if self._wall_clock() < archived_at + ARCHIVE_UNDO_GRACE_SECONDS + 1:
                    continue
            if self.runtime._monotonic() < state.not_before:
                continue
            try:
                host_id = await asyncio.to_thread(role_host_id, request, project, identity)
            except HostDiscoveryPending:
                self._role_cursors[key] = previous_role
                return
            if host_id is None:
                sandbox = identity.session_overrides.get("host_id") or project.config.get(
                    "host_id"
                )
                if sandbox != "__sandbox__" and project.config.get("host_type") != "managed":
                    self._state((*key, identity.id)).error = {
                        "code": "factory_role_agent_required",
                        "message": f"Connect a host to start the {identity.name}",
                    }
                continue
            stored_host = (
                await asyncio.to_thread(self.app.state.host_store.get_host, host_id)
                if self.app.state.host_store is not None
                else None
            )
            if (
                stored_host is None
                or stored_host.user_id != (project.user_id or RESERVED_USER_LOCAL)
                or stored_host.sandbox_provider is not None
                or (
                    project.config.get("host_type") == "managed"
                    and not identity.session_overrides.get("host_id")
                )
            ):
                continue
            start_deadline = asyncio.get_running_loop().time() + START_SECONDS
            archived_crash = False
            if live and session is not None and session.id == crashed:
                attempts += 1
                # Teardown follows the old binding, independently of replacement placement.
                from omnigent.errors import WrongReplicaError

                try:
                    with self.owner_scope(project.user_id):
                        async with asyncio.timeout_at(start_deadline):
                            archived = await self.app.state.session_archive(
                                request, project.user_id, session.id, expected_runner=session
                            )
                    if not archived:
                        self._crashed.pop(state_key, None)
                        continue
                    archived_crash = True
                except WrongReplicaError:
                    continue
                except Exception:
                    self._failure(state)
                    _logger.warning("Could not archive crashed Factory role", exc_info=True)
                    continue
            # Background work cannot redirect a create to a different pod or create an unbound row.
            if self.app.state.host_registry.get(host_id) is None:
                continue
            host = self.app.state.host_registry.get(host_id)
            if (
                host.owner not in (project.user_id, project.user_id or RESERVED_USER_LOCAL)
                or host.registered_with_managed_token
            ):
                continue
            state = self._state(state_key)
            if not archived_crash:
                attempts += 1
            state.starting = True
            try:
                with self.owner_scope(project.user_id):
                    async with asyncio.timeout_at(start_deadline):
                        await start_identity_session(
                            request,
                            self.runtime,
                            FactoryCaller(project.user_id, project, LEVEL_MANAGE),
                            identity.id,
                            automatic=True,
                            required_host_id=host_id,
                        )
                state.error = None
                self._crashed.pop(state_key, None)
            except Exception as exc:
                from omnigent.errors import OmnigentError, WrongReplicaError

                if isinstance(exc, WrongReplicaError):
                    continue
                self._failure(state)
                state.error = (
                    {"code": str(exc.code), "message": str(exc)}
                    if isinstance(exc, OmnigentError)
                    else None
                )
                _logger.warning("Could not start Factory role session", exc_info=True)
            finally:
                state.starting = False
        else:
            self._role_cursors[key] = page.next_cursor
