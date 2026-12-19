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
    EXCHANGE_TIMEOUT_SECONDS,
    LAST_USED_KEY,
    SIGNED_OUT_KEY,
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
# Shutdown lets an in-flight check finish: longer than one token exchange, so
# a rotated refresh token is saved rather than abandoned mid-exchange.
_SHUTDOWN_TIMEOUT_SECONDS = EXCHANGE_TIMEOUT_SECONDS + 5.0


@dataclass
class GrantSweepResult:
    """Outcome counts of one sweep."""

    checked: int = 0
    signed_out: int = 0
    failed: int = 0
    # Grants not checked: swept recently, being refreshed, already signed out,
    # expired outside the active window, or the feature is off for that user.
    skipped: int = 0


class McpGrantSweep:
    """Check stored OAuth grants so a refused sign-in shows as signed out early.

    Each eligible grant gets one MCP ``initialize`` through ``McpRegistry.execute``:
    a 401 refreshes once, and a refused refresh marks the grant signed out (the
    row is kept). Grants are checked one at a time, paging connection keys in
    bounded primary-key pages and filtering providers here, since provider is
    the third primary-key column and filtering in SQL could scan the table.

    An expired grant is refreshed only when it was really used within the
    configured active window (``grant_sweep_active_window_days``): refreshing
    dormant grants forever would defeat provider idle-expiry and conditional
    access and keep live credentials for users who no longer use the service.
    A grant whose access token is still current is always probed, which only
    surfaces a revocation early; the probe itself is not real use.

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
        enabled: Callable[[str], bool],
        may_be_enabled: Callable[[], bool] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """
        Configure the sweep without starting its loop.

        :param registry: Registry whose OAuth services' grants are checked.
        :param app_state: Server state passed to the registry for credential lookups.
        :param enabled: Whether the sweep may run for a user id; read per grant
            inside that grant's workspace scope, so a scoped flag turning off
            stops the work before that user's next grant.
        :param may_be_enabled: Whether the sweep could be on for anyone; when it
            returns ``False`` a pass reads nothing at all. ``None`` skips that
            guard and relies on the per-user check alone.
        :param sleep: Awaits a delay in seconds. Tests substitute one that records it.
        """
        self._registry = registry
        self._app_state = app_state
        self._enabled = enabled
        self._may_be_enabled = may_be_enabled
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None
        self._stopping = asyncio.Event()

    async def start(self) -> None:
        """Start this server process's sweep loop."""
        if self._task is not None and not self._task.done():
            return
        self._stopping = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="mcp-grant-sweep")

    async def shutdown(self) -> None:
        """Stop between grants, letting an in-flight check finish within a bound.

        A later :meth:`start` clears the stopping state and runs the loop again.
        """
        task = self._task
        self._task = None
        self._stopping.set()
        if task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), _SHUTDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    async def sweep_once(self) -> GrantSweepResult:
        """Check every eligible stored grant of the registry's OAuth services."""
        result = GrantSweepResult()
        services = {
            f"mcp:{service.id}": service
            for service in self._registry.services.values()
            if service.oauth
        }
        store = self._registry.store
        if not services or store is None:
            return result
        if self._may_be_enabled is not None and not self._may_be_enabled():
            return result
        after = None
        while not self._stopping.is_set():
            page = await asyncio.to_thread(store.list_keys_page, after=after, limit=_PAGE_SIZE)
            for workspace_id, user_id, provider, _account_id in page:
                if self._stopping.is_set():
                    return result
                service = services.get(provider)
                if service is None or not service.permits(user_id):
                    continue
                with workspace_scope(workspace_id):
                    if not self._enabled(user_id):
                        result.skipped += 1
                        continue
                    if not await asyncio.to_thread(self._claim_check, provider, user_id):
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
            # Advance past every key examined, matched or not.
            after = page[-1]
        return result

    def _claim_check(self, provider: str, user_id: str) -> bool:
        """Claim this interval's check of a grant; ``False`` when it must be skipped.

        One metadata read decides eligibility and the claim: already signed
        out, being refreshed, swept recently, or expired outside the active
        window all skip without marking ``swept_at``, so the grant becomes
        eligible as soon as that changes (for example after its next real use).
        """
        store = self._registry.store
        assert store is not None
        conn = store.get(user_id, provider)
        if conn is None:
            return False
        metadata = dict(conn.metadata)
        if SIGNED_OUT_KEY in metadata or refresh_claim_active(metadata):
            return False
        now = time.time()
        if self._expired(metadata, now) and not self._recently_used(metadata, now):
            return False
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

    @staticmethod
    def _expired(metadata: dict[str, Any], now: float) -> bool:
        """Whether a refresh is due; an unreadable expiry is left to the check."""
        expires_at = metadata.get("expires_at")
        if expires_at is None:
            return False
        try:
            return float(expires_at) <= now + 30
        except (TypeError, ValueError):
            return False

    def _recently_used(self, metadata: dict[str, Any], now: float) -> bool:
        window_days = self._registry.config.grant_sweep_active_window_days
        last_used = metadata.get(LAST_USED_KEY)
        if window_days <= 0 or not isinstance(last_used, int | float):
            return False
        if isinstance(last_used, bool):
            return False
        return now - last_used <= window_days * 86400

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
        except Exception as exc:  # noqa: BLE001 — one grant must not stop the sweep
            _logger.warning(
                "MCP grant sweep check failed service=%s error=%s",
                service_id,
                type(exc).__name__,
            )
            return "failed"
        return "ok"

    async def _wait(self, delay: float) -> None:
        """Sleep for *delay*, waking at once when shutdown starts."""
        sleep_task = asyncio.ensure_future(self._sleep(delay))
        stop_task = asyncio.ensure_future(self._stopping.wait())
        try:
            await asyncio.wait({sleep_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleep_task, stop_task):
                if not task.done():
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
        if sleep_task.done() and not sleep_task.cancelled():
            sleep_task.result()  # surface a failing sleep instead of looping on it

    async def _run(self) -> None:
        interval_s = self._registry.config.grant_sweep_interval_s
        await self._wait(random.uniform(0, interval_s))
        while not self._stopping.is_set():
            if self._may_be_enabled is None or self._may_be_enabled():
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
            await self._wait(
                interval_s * random.uniform(1 - _SWEEP_INTERVAL_JITTER, 1 + _SWEEP_INTERVAL_JITTER)
            )
