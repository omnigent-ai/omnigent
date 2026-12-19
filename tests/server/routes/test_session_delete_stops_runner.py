"""Deleting a session stops its host runner once no session is left on it."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from omnigent.server.routes import sessions as sessions_module
from omnigent.server.routes.sessions.routes_events import _stop_runner_left_without_sessions

pytestmark = pytest.mark.asyncio


class _Store:
    def __init__(self, remaining: list[tuple[str, str | None]]) -> None:
        self._remaining = remaining
        self.reads = 0

    def list_runner_session_statuses(
        self, runner_id: str, *, after: str | None = None, limit: int = 200
    ) -> list[tuple[str, str | None]]:
        self.reads += 1
        return self._remaining[:limit]


class _Registry:
    """Host tunnels on this replica; ``connected`` lists the host ids held here."""

    def __init__(self, connected: tuple[str, ...] = ("host_1",)) -> None:
        self._connected = connected

    def get(self, host_id: str) -> object | None:
        return object() if host_id in self._connected else None


async def _run(
    store: Any,
    *,
    runner_id: str | None = "runner_1",
    host_id: str | None = "host_1",
    registry: Any = None,
) -> AsyncMock:
    stop = AsyncMock(return_value=True)
    with patch.object(sessions_module, "_stop_session_host_runner", stop):
        await _stop_runner_left_without_sessions(
            runner_id,
            host_id,
            "conv_1",
            conversation_store=store,
            host_registry=_Registry() if registry is None else registry,
        )
    return stop


async def test_stops_the_runner_when_the_last_session_is_deleted() -> None:
    stop = await _run(_Store([]))
    stop.assert_awaited_once()
    assert stop.await_args.args[:3] == ("conv_1", "host_1", "runner_1")


async def test_keeps_a_runner_other_sessions_still_use() -> None:
    (await _run(_Store([("conv_fork", None)]))).assert_not_awaited()


@pytest.mark.parametrize(("runner_id", "host_id"), [(None, "host_1"), ("runner_1", None)])
async def test_ignores_a_session_without_a_host_runner(
    runner_id: str | None, host_id: str | None
) -> None:
    (await _run(_Store([]), runner_id=runner_id, host_id=host_id)).assert_not_awaited()


async def test_a_host_on_another_replica_costs_no_read_and_no_stop() -> None:
    store = _Store([])
    stop = await _run(store, registry=_Registry(connected=()))
    stop.assert_not_awaited()
    assert store.reads == 0


async def test_a_failed_lookup_leaves_the_runner_to_its_idle_timeout() -> None:
    class _Broken:
        def list_runner_session_statuses(self, *args: Any, **kwargs: Any) -> list[Any]:
            raise RuntimeError("store down")

    (await _run(_Broken())).assert_not_awaited()
