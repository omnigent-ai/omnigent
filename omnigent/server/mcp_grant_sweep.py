"""Periodic check of stored MCP registry OAuth grants against their MCP servers."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from omnigent.db.db_models import workspace_scope
from omnigent.server.mcp_registry import (
    McpRegistry,
    McpSignInExpiredError,
    McpUpstreamError,
    refresh_claim_active,
)
from omnigent.server.routes.connections_base import ConnectionError

_logger = logging.getLogger(__name__)

_PAGE_SIZE = 100
# Metadata key of the time a replica last swept a grant.
SWEPT_AT_KEY = "swept_at"
# Later sweeps wait the interval scaled by a random factor in [0.9, 1.1].
_SWEEP_INTERVAL_JITTER = 0.1


@dataclass
class GrantSweepResult:
    """Outcome counts of one sweep."""

    checked: int = 0
    signed_out: int = 0
    failed: int = 0
    # Grants another replica swept recently or is refreshing now.
    skipped: int = 0


class McpGrantSweep:
    """Check each stored OAuth grant so a revoked sign-in is dropped before anyone looks.

    Each grant gets one MCP ``initialize`` through ``McpRegistry.execute``: an expired
    access token is refreshed first, a 401 refreshes once, and a refused refresh
    deletes the grant. Grants are checked one at a time, in primary-key pages.

    Every server replica runs this loop. Like the managed sandbox reaper, it waits a
    random part of one interval before its first sweep and jitters later intervals,
    so replicas sweep at independent times. Before checking a grant, a replica marks it
    swept with a conditional write; a grant marked within the last half interval, or
    one a replica is refreshing, is skipped. So each grant is checked about once per
    interval however many replicas run.
    """

    def __init__(
        self,
        *,
        registry: McpRegistry,
        app_state: Any,
        enabled: Callable[[], bool],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """
        Configure the sweep without starting its loop.

        :param registry: Registry whose OAuth services' grants are checked.
        :param app_state: Server state passed to the registry for credential lookups.
        :param enabled: Returns whether the sweep may run now; read before each sweep
            and each grant, so turning it off stops the work in progress.
        :param sleep: Awaits a delay in seconds. Tests substitute one that records it.
        """
        self._registry = registry
        self._app_state = app_state
        self._enabled = enabled
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start this server process's sweep loop."""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run(), name="mcp-grant-sweep")

    async def shutdown(self) -> None:
        """Stop the sweep loop and wait for cancellation to settle."""
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def sweep_once(self) -> GrantSweepResult:
        """Check every stored grant of the registry's OAuth services, across workspaces."""
        result = GrantSweepResult()
        services = {
            f"mcp:{service.id}": service
            for service in self._registry.services.values()
            if service.oauth
        }
        store = self._registry.store
        if not services or store is None:
            return result
        after = None
        while self._enabled():
            page = await asyncio.to_thread(
                store.list_keys_page, services.keys(), after=after, limit=_PAGE_SIZE
            )
            for workspace_id, user_id, provider, _account_id in page:
                if not self._enabled():
                    return result
                service = services[provider]
                if not service.permits(user_id):
                    continue
                with workspace_scope(workspace_id):
                    if not await asyncio.to_thread(self._mark_swept, provider, user_id):
                        result.skipped += 1
                        continue
                    result.checked += 1
                    outcome = await self._check(service.id, user_id)
                if outcome == "signed_out":
                    result.signed_out += 1
                elif outcome == "failed":
                    result.failed += 1
            if len(page) < _PAGE_SIZE:
                break
            after = page[-1]
        return result

    def _mark_swept(self, provider: str, user_id: str) -> bool:
        """Claim this interval's check of a grant; ``False`` when another replica has it."""
        store = self._registry.store
        assert store is not None
        conn = store.get(user_id, provider)
        if conn is None:
            return False
        metadata = dict(conn.metadata)
        if refresh_claim_active(metadata):
            return False
        now = time.time()
        swept_at = metadata.get(SWEPT_AT_KEY)
        recent = now - self._registry.config.grant_sweep_interval_s / 2
        if isinstance(swept_at, int | float) and swept_at > recent:
            return False
        return store.replace_if_metadata(
            user_id,
            provider,
            expected_metadata=metadata,
            metadata={**metadata, SWEPT_AT_KEY: now},
        )

    async def _check(self, service_id: str, user_id: str) -> str:
        try:
            await self._registry.execute(
                service_id, user_id, self._app_state, initialize_only=True
            )
        except McpSignInExpiredError:
            return "signed_out"
        except (McpUpstreamError, ConnectionError):
            # The grant is kept: only a refused refresh means the user must sign in again.
            return "failed"
        return "ok"

    async def _run(self) -> None:
        interval_s = self._registry.config.grant_sweep_interval_s
        await self._sleep(random.uniform(0, interval_s))
        while True:
            if self._enabled():
                try:
                    result = await self.sweep_once()
                    _logger.info(
                        "MCP grant sweep checked=%s signed_out=%s failed=%s skipped=%s",
                        result.checked,
                        result.signed_out,
                        result.failed,
                        result.skipped,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _logger.exception("MCP grant sweep failed; retrying later")
            await self._sleep(
                interval_s * random.uniform(1 - _SWEEP_INTERVAL_JITTER, 1 + _SWEEP_INTERVAL_JITTER)
            )
