"""Tests for the FastAPI app lifespan hook.

Exercises the ``_lifespan`` context manager in
``omnigent.server.app`` to verify shutdown wiring for the
:class:`TerminalRegistry`. Per ``designs/OMNIGENT_TERMINAL_BRIDGE.md``
§4.4, every live tmux session must be closed when the server's
lifespan exits.
"""

from __future__ import annotations

import asyncio
import gc
import threading
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI

from tests.budgets import budget

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("ci", [True, False])
async def test_lifespan_usage_telemetry_uses_server_ci_environment(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ci: bool,
) -> None:
    """Server CI suppresses usage telemetry without a runner or host opt-out."""
    import omnigent.telemetry.client as telemetry
    from omnigent.telemetry.environment import CI_ENV_VARS
    from omnigent.telemetry.events import SessionStoppedEvent

    for name in CI_ENV_VARS | {
        "OMNIGENT_ANALYTICS",
        "DISABLE_TELEMETRY",
        "OMNIGENT_DISABLE_TELEMETRY",
        "DO_NOT_TRACK",
    }:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    if ci:
        monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(telemetry, "_CLIENT", None)
    monkeypatch.setattr(telemetry, "_IS_DISABLED_CACHE", [None])
    client_factory = Mock()
    monkeypatch.setattr(telemetry, "TelemetryClient", client_factory)
    installation_id = Mock(return_value="server-installation")
    monkeypatch.setattr("omnigent.telemetry.installation_id.get_installation_id", installation_id)
    event = SessionStoppedEvent("server-installation", "test-session", None)

    async with app.router.lifespan_context(app):
        telemetry.emit(event)
        if ci:
            assert telemetry.get_client() is None
            client_factory.assert_not_called()
            installation_id.assert_not_called()
        else:
            client_factory.assert_called_once_with()
            client_factory.return_value._ensure_started.assert_called_once_with()
            client_factory.return_value.emit.assert_called_once_with(event)


async def test_lifespan_shutdown_invokes_registry_shutdown(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lifespan exit awaits ``registry.shutdown()``.

    Spies on the registry's ``shutdown`` method and asserts it
    was called exactly once during the lifespan exit. Catches
    the failure mode where the shutdown hook regresses to
    ``pass`` or skips the registry — every long-lived server
    would leak tmux subprocesses on restart.

    What breaks if this fails: deploy hosts accumulate orphan
    tmux sockets across restarts. Each restart adds another
    leaked socket directory. After enough restarts, /tmp fills
    up. We catch this here (in CI, in seconds) instead of in
    production after weeks of restarts.

    Doesn't actually launch any terminals — that requires a
    real tmux subprocess + real spec, which is overkill for
    verifying the *call*. The terminal-side cleanup behavior
    itself is covered by ``tests/terminals/test_registry.py``.
    """
    from omnigent.runtime import get_terminal_registry

    registry = get_terminal_registry()
    real_shutdown = registry.shutdown

    shutdown_calls = 0

    async def spy_shutdown() -> None:
        nonlocal shutdown_calls
        shutdown_calls += 1
        await real_shutdown()

    monkeypatch.setattr(registry, "shutdown", spy_shutdown)

    async with app.router.lifespan_context(app):
        # Inside the lifespan: shutdown shouldn't have run yet.
        assert shutdown_calls == 0

    # After lifespan exit: shutdown was called exactly once.
    # If 0, the lifespan dropped the call (regression).
    # If >1, something is double-invoking the hook (also wrong).
    assert shutdown_calls == 1, (
        f"Expected registry.shutdown() to be called exactly once on "
        f"lifespan exit, got {shutdown_calls}. If 0, the shutdown "
        f"hook is missing — every server restart will leak any tmux "
        f"sessions registered during the previous lifetime."
    )


async def test_lifespan_starts_periodic_metrics_otel_publisher(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The lifespan starts periodic OTEL publication for server metrics.

    If this wiring regresses, request/resource gauges stop exporting
    even though per-request duration histograms still work.
    """
    from omnigent.server import app as server_app
    from omnigent.server.performance_metrics import (
        ServerMetricsOtelPublisher,
        ServerPerformanceMetrics,
    )

    publisher_started = asyncio.Event()

    async def fake_publisher(
        metrics: ServerPerformanceMetrics,
        *,
        otel_publisher: ServerMetricsOtelPublisher,
        interval_seconds: float = 10.0,
    ) -> None:
        """
        Capture lifespan publisher arguments and wait for cancellation.

        :param metrics: Metrics tracker owned by the app lifespan.
        :param otel_publisher: OTEL publisher supplied by the app
            lifespan.
        :param interval_seconds: Publisher interval in seconds, e.g.
            ``10.0``.
        """
        assert isinstance(metrics, ServerPerformanceMetrics)
        assert isinstance(otel_publisher, ServerMetricsOtelPublisher)
        assert interval_seconds == 10.0
        publisher_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        server_app,
        "publish_server_metrics_periodically",
        fake_publisher,
    )

    threads_before = set(threading.enumerate())
    async with app.router.lifespan_context(app):
        await asyncio.wait_for(publisher_started.wait(), timeout=1.0)
        watchdogs = [
            thread
            for thread in set(threading.enumerate()) - threads_before
            if thread.name == "omnigent-event-loop-watchdog"
        ]
        assert len(watchdogs) == 1
    watchdogs[0].join(timeout=budget(3))
    assert not watchdogs[0].is_alive()


@pytest.mark.parametrize(
    ("setting", "freezes"),
    [(None, True), ("1", True), ("0", False)],
)
async def test_lifespan_freezes_startup_heap_until_shutdown(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    setting: str | None,
    freezes: bool,
) -> None:
    """The startup heap stays frozen while the server runs and is released at shutdown.

    A false ``OMNIGENT_SERVER_GC_FREEZE`` leaves the process's GC freezing alone, so a
    deployment that freezes its own heap keeps it frozen through the server's lifespan.
    """
    if setting is None:
        monkeypatch.delenv("OMNIGENT_SERVER_GC_FREEZE", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_SERVER_GC_FREEZE", setting)
    if not freezes:
        gc.freeze()  # The deployment's own freeze.
    try:
        before = gc.get_freeze_count()
        async with app.router.lifespan_context(app):
            running = gc.get_freeze_count()
        after = gc.get_freeze_count()
    finally:
        if not freezes:
            gc.unfreeze()
    if freezes:
        assert running > before
        assert after <= before, "shutdown left the startup heap frozen"
    else:
        # Reference counting still frees frozen objects, so the count may only drop a
        # little; an unfreeze would empty it.
        assert running <= before, "the lifespan froze despite the opt-out"
        assert after > before // 2, "shutdown unfroze the deployment's own freeze"


@pytest.mark.parametrize("failure", ["serving", "shutdown"])
async def test_lifespan_releases_startup_heap_when_it_fails_after_freezing(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """A server that fails while serving, or partway through shutdown, still unfreezes."""
    from omnigent.runtime import get_terminal_registry

    monkeypatch.delenv("OMNIGENT_SERVER_GC_FREEZE", raising=False)
    registry = get_terminal_registry()
    real_shutdown = registry.shutdown

    async def failing_shutdown() -> None:
        await real_shutdown()
        raise RuntimeError("shutdown step failed")

    if failure == "shutdown":
        monkeypatch.setattr(registry, "shutdown", failing_shutdown)
    before = gc.get_freeze_count()
    with pytest.raises(RuntimeError, match="failed"):
        async with app.router.lifespan_context(app):
            assert gc.get_freeze_count() > before
            if failure == "serving":
                raise RuntimeError("serving failed")
    assert gc.get_freeze_count() <= before, "a failed lifespan left the startup heap frozen"


@pytest.mark.parametrize(
    ("setting", "young"),
    [(None, None), ("", None), ("20000", 20000), (" 1 ", 1), ("1000000", 1_000_000)],
)
async def test_lifespan_applies_gc_young_threshold_until_shutdown(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    setting: str | None,
    young: int | None,
) -> None:
    """``OMNIGENT_SERVER_GC_YOUNG_THRESHOLD`` sets the young threshold while serving.

    Unset or empty keeps the process's thresholds. Shutdown restores what it replaced,
    since thresholds are process-wide and tests and embedders outlive the server.
    """
    if setting is None:
        monkeypatch.delenv("OMNIGENT_SERVER_GC_YOUNG_THRESHOLD", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_SERVER_GC_YOUNG_THRESHOLD", setting)
    before = gc.get_threshold()
    with caplog.at_level("INFO", logger="omnigent.server.app"):
        async with app.router.lifespan_context(app):
            running = gc.get_threshold()
    after = gc.get_threshold()
    logged = [r.getMessage() for r in caplog.records if "GC thresholds set" in r.getMessage()]
    assert after == before, "shutdown did not restore the process's GC thresholds"
    if young is None:
        assert running == before
        assert not logged
    else:
        assert running == (young, before[1], before[2])
        assert logged == [
            f"Server GC thresholds set to {running} (were {before}) "
            "from OMNIGENT_SERVER_GC_YOUNG_THRESHOLD"
        ]


@pytest.mark.parametrize("setting", ["0", "-5", "1000001", "lots", "2e4"])
async def test_lifespan_ignores_invalid_gc_young_threshold(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    setting: str,
) -> None:
    """A value outside 1..1,000,000 is ignored with a warning; 0 must never disable GC."""
    monkeypatch.setenv("OMNIGENT_SERVER_GC_YOUNG_THRESHOLD", setting)
    before = gc.get_threshold()
    with caplog.at_level("WARNING", logger="omnigent.server.app"):
        async with app.router.lifespan_context(app):
            running = gc.get_threshold()
    assert running == before
    assert gc.get_threshold() == before
    assert any(
        "Ignoring OMNIGENT_SERVER_GC_YOUNG_THRESHOLD" in r.getMessage() for r in caplog.records
    )


async def test_lifespan_restores_gc_thresholds_when_serving_fails(
    app: FastAPI,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that fails while serving still gives the process its thresholds back."""
    monkeypatch.setenv("OMNIGENT_SERVER_GC_YOUNG_THRESHOLD", "20000")
    before = gc.get_threshold()
    with pytest.raises(RuntimeError, match="serving failed"):
        async with app.router.lifespan_context(app):
            assert gc.get_threshold()[0] == 20000
            raise RuntimeError("serving failed")
    assert gc.get_threshold() == before
