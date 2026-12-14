"""One shared loop-lag sampler per event loop; loop-lag warnings coalesce per loop."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass

import pytest

from omnigent.runner.transports.ws_tunnel import diagnostics as diagnostics_module
from omnigent.runner.transports.ws_tunnel.diagnostics import TunnelDiagnostics
from tests._helpers.polling import poll_until_async

pytestmark = pytest.mark.asyncio

_TUNNELS = 50
_MONITOR_TASK = "tunnel-diagnostics"


@dataclass
class _Clock:
    now: float = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _monitor_tasks() -> int:
    return sum(1 for task in asyncio.all_tasks() if task.get_name() == _MONITOR_TASK)


async def test_fifty_tunnels_share_one_monitor_task_and_release_it_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostics_module, "_SAMPLE_INTERVAL_S", 0.01)
    tasks_before = asyncio.all_tasks()
    tunnels = [TunnelDiagnostics() for _ in range(_TUNNELS)]
    async with contextlib.AsyncExitStack() as stack:
        for index, diagnostics in enumerate(tunnels):
            await stack.enter_async_context(
                diagnostics.monitoring(lambda: None, connection_id=f"conn-{index}")
            )
        assert _monitor_tasks() == 1
    assert _monitor_tasks() == 0
    assert asyncio.all_tasks() == tasks_before


async def test_monitor_restarts_for_a_later_tunnel_and_stops_after_it_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostics_module, "_SAMPLE_INTERVAL_S", 0.01)
    for _ in range(2):
        async with TunnelDiagnostics().monitoring(lambda: None):
            assert _monitor_tasks() == 1
        assert _monitor_tasks() == 0


async def test_every_tunnel_receives_the_shared_loop_lag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostics_module, "_SAMPLE_INTERVAL_S", 0.01)
    clock = _Clock()
    tunnels = [TunnelDiagnostics(clock=clock) for _ in range(_TUNNELS)]
    reports: list[int] = []
    async with contextlib.AsyncExitStack() as stack:
        for index, diagnostics in enumerate(tunnels):
            await stack.enter_async_context(
                diagnostics.monitoring(lambda index=index: reports.append(index))
            )
        # Due at 100.01, so the loop is 7.99 s late when it next gets to run.
        clock.advance(8)
        assert {t.snapshot()["loop_lag_max_s"] for t in tunnels} == {7.99}
        await poll_until_async(lambda: len(reports) == 1, timeout_s=1, interval_s=0.01)
        assert {t.snapshot()["loop_lag_max_s"] for t in tunnels} == {7.99}
        clock.advance(2)
        snapshots = [t.snapshot() for t in tunnels]
        assert {s["loop_lag_max_age_s"] for s in snapshots} == {2.0}
        assert {s["sends_in_flight"] for s in snapshots} == {0}
        # One shared sample, one report: not one per tunnel.
        assert len(reports) == 1


async def test_shared_loop_lag_reports_once_per_minute_for_all_tunnels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostics_module, "_SAMPLE_INTERVAL_S", 0.01)
    clock = _Clock()
    tunnels = [TunnelDiagnostics(clock=clock) for _ in range(_TUNNELS)]
    reports: list[int] = []
    async with contextlib.AsyncExitStack() as stack:
        for index, diagnostics in enumerate(tunnels):
            await stack.enter_async_context(
                diagnostics.monitoring(lambda index=index: reports.append(index))
            )
        clock.advance(3)  # Lag of 2.99 s on the shared sampler.
        await poll_until_async(
            lambda: tunnels[0]._loop_due_at is not None and tunnels[0]._loop_due_at > clock.now,
            timeout_s=1,
            interval_s=0.01,
        )
        assert len(reports) == 1
        clock.advance(10)  # Still inside the loop-wide 60 s window.
        await poll_until_async(
            lambda: tunnels[0]._loop_due_at is not None and tunnels[0]._loop_due_at > clock.now,
            timeout_s=1,
            interval_s=0.01,
        )
        assert len(reports) == 1
        clock.advance(50)  # 60 s after the first loop-level report.
        await poll_until_async(lambda: len(reports) == 2, timeout_s=1, interval_s=0.01)
        assert len(reports) == 2


async def test_connection_local_slow_sends_still_report_for_each_stalled_tunnel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(diagnostics_module, "_SAMPLE_INTERVAL_S", 0.01)
    clock = _Clock()
    tunnels = [TunnelDiagnostics(clock=clock) for _ in range(_TUNNELS)]
    reported: list[int] = []
    release = asyncio.Event()

    async def send(_data: str) -> None:
        await release.wait()

    sends: list[asyncio.Task[None]] = []
    async with contextlib.AsyncExitStack() as stack:
        for index, diagnostics in enumerate(tunnels):
            await stack.enter_async_context(
                diagnostics.monitoring(lambda index=index: reported.append(index))
            )
        try:
            sends = [asyncio.create_task(t.send(send, "payload")) for t in tunnels]
            await asyncio.sleep(0)
            # Every tunnel's own send is now 2 s old, so each one reports itself.
            clock.advance(2)
            await poll_until_async(lambda: len(reported) == _TUNNELS, timeout_s=1, interval_s=0.01)
            assert sorted(reported) == list(range(_TUNNELS))
            # Each tunnel keeps its own 60 s throttle; nothing repeats yet.
            clock.advance(10)
            await poll_until_async(
                lambda: (
                    tunnels[0]._loop_due_at is not None and tunnels[0]._loop_due_at > clock.now
                ),
                timeout_s=1,
                interval_s=0.01,
            )
            assert len(reported) == _TUNNELS
        finally:
            release.set()
            await asyncio.gather(*sends, return_exceptions=True)
    assert all(t.snapshot()["sends_in_flight"] == 0 for t in tunnels)
    assert _monitor_tasks() == 0
