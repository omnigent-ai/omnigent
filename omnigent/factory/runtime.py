"""The Factory's runtime for one server: its gates and its lazily created stores.

Core reaches Factory only through the :class:`FactoryRuntime` on
``app.state.factory``, and only after asking it whether Factory is on. Until then
it creates no store, opens no connection and runs no query, so with the
``factory`` flag off the server behaves as if Factory weren't there.

A project is a Factory project when Factory is on for its owner and the project
has turned it on (``projects.config.factory.enabled``).
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import threading
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from omnigent.entities import Project
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import factory_turned_on
from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore
from omnigent.stores.project_store import FACTORY_CONFIG_KEY
from omnigent.stores.project_store.access import ProjectAccessProvider

if TYPE_CHECKING:
    from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore

_logger = logging.getLogger(__name__)

#: Most ticket batches one project delete removes, so a delete request stays bounded.
PROJECT_DELETE_MAX_BATCHES = 50
#: Seconds between beta retention runs (the expiry purge, then the deleted-project sweep).
BETA_RETENTION_INTERVAL_SECONDS = 600.0


def _beta_closed(_project_id: str) -> bool:
    """Beta reads and writes stay off until their hooks land; retention isn't gated."""
    return False


class FactoryRuntime:
    """Factory's gates and stores for one server.

    :param storage_location: The database URI the Factory tables live in.
    :param enabled_for: Whether the ``factory`` flag is on for an owner; call it as
        that user (in their request, or in their identity scope for background work).
    :param access_provider: The server's project access provider.
    """

    def __init__(
        self,
        storage_location: str,
        *,
        enabled_for: Callable[[str | None], bool],
        access_provider: ProjectAccessProvider,
    ) -> None:
        self._storage_location = storage_location
        self._enabled_for = enabled_for
        self._access_provider = access_provider
        self._lock = threading.Lock()
        self._stores: dict[str, Any] = {}

    def enabled_for(self, owner_id: str | None) -> bool:
        """Whether the ``factory`` flag is on for *owner_id*. Runs no query."""
        return self._enabled_for(owner_id)

    def project_active(self, project: Project) -> bool:
        """Whether *project* is a Factory project right now. Runs no query."""
        return factory_turned_on(project.config) and self._enabled_for(project.user_id)

    def _store(self, name: str, build: Callable[[], Any]) -> Any:
        store = self._stores.get(name)
        if store is None:
            with self._lock:
                store = self._stores.get(name)
                if store is None:
                    store = self._stores[name] = build()
        return store

    @property
    def tickets(self) -> SqlAlchemyProjectTicketStore:
        return self._store("tickets", lambda: SqlAlchemyProjectTicketStore(self._storage_location))

    @property
    def identities(self) -> SqlAlchemyProjectIdentityStore:
        return self._store(
            "identities", lambda: SqlAlchemyProjectIdentityStore(self._storage_location)
        )

    @property
    def beta(self) -> SqlAlchemyBetaFactoryStore:
        """The beta store, on its own small pool, opened on first use."""

        def build() -> SqlAlchemyBetaFactoryStore:
            from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore

            return SqlAlchemyBetaFactoryStore(self._storage_location, gate=_beta_closed)

        return self._store("beta", build)

    def delete_project_data(self, project: Project) -> bool:
        """Remove *project*'s Factory data before the project row is deleted.

        It runs when Factory is on for the owner and the project has a Factory
        namespace, whether or not it's turned on, so a project that was turned off
        leaves no rows behind. Each store is cleared in bounded batches; beta rows a
        call doesn't reach are left to the deleted-project sweep.

        :returns: ``False`` when tickets remain after this call's batches, so the
            caller must keep the project row and try again; otherwise ``True``.
        """
        if FACTORY_CONFIG_KEY not in project.config or not self._enabled_for(project.user_id):
            return True
        for _ in range(PROJECT_DELETE_MAX_BATCHES):
            if not self.tickets.delete_project_tickets(project.id):
                break
        else:
            if self.tickets.list_tickets(project.id, limit=1).items:
                return False
        self.identities.delete_project_identities(project.id)
        self._access_provider.on_project_deleted(project)
        for _ in range(PROJECT_DELETE_MAX_BATCHES):
            if not self.beta.delete_project(project.id):
                break
        return True

    def start_beta_retention(self, *, enabled: Callable[[], bool]) -> asyncio.Task[None] | None:
        """Start beta retention when Factory is on deployment-wide, else return ``None``.

        *enabled* is read without a user scope, so a flag a deployment turns on only
        for some users reads as off here.
        """
        if not enabled():
            return None
        return asyncio.create_task(self.run_beta_retention(enabled=enabled))

    async def run_beta_retention(
        self,
        *,
        enabled: Callable[[], bool],
        interval_seconds: float = BETA_RETENTION_INTERVAL_SECONDS,
    ) -> None:
        """Every *interval_seconds*, run the beta purge and then the deleted-project sweep.

        Start it only where Factory is on deployment-wide; *enabled* is asked again
        before each run, so turning the flag off stops the work at the next run.
        Every process may run it: the workers' leases let one run at a time. When
        cancelled mid-run, it lets that bounded run finish and release its lease.
        """
        holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        while True:
            await asyncio.sleep(interval_seconds)
            if not enabled():
                continue
            run = asyncio.ensure_future(asyncio.to_thread(self._retention_run, holder))
            try:
                await asyncio.shield(run)
            except asyncio.CancelledError:
                await asyncio.wait([run])
                raise

    def _retention_run(self, holder: str) -> None:
        from omnigent.factory.beta.workers import run_purge, run_sweep

        try:
            run_purge(self.beta, holder=holder)
            run_sweep(self.beta, holder=holder)
        except Exception:
            _logger.exception("Factory beta retention run failed")

    def close(self) -> None:
        """Release the beta store's pool, if it was opened."""
        beta = self._stores.get("beta")
        if beta is not None:
            beta.close()
