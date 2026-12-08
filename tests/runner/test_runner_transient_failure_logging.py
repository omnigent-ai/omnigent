"""Expected transient runner failures log one line; other failures keep their traceback."""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from omnigent.runner.app import create_runner_app
from omnigent.runner.session_history import build_session_history
from tests.runner.conftest import _FakeProcessManager, _runner_client, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient


class _FailingInterruptHarnessClient(_ScriptedHarnessClient):
    """Harness whose interrupt POST fails with *error*."""

    def __init__(self, error: Exception) -> None:
        super().__init__([])
        self._error = error

    async def post(self, url: str, *, json: dict[str, Any], timeout: Any = None) -> Any:
        raise self._error


async def _forward_interrupt(error: Exception) -> None:
    conv = "conv_interrupt_logging"
    app = create_runner_app(
        process_manager=_FakeProcessManager(_FailingInterruptHarnessClient(error)),  # type: ignore[arg-type]
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    async with _runner_client(app):
        app.state.active_turns[conv] = None
        await app.state.resync_turn_state(conv, "verdict_delivery_channel_dead")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "level", "has_traceback"),
    [
        # The harness already stopped the turn (a refused approval) and answers late.
        (httpx.ReadTimeout("slow"), logging.INFO, False),
        (httpx.ConnectError("harness gone"), logging.WARNING, True),
    ],
    ids=["timeout", "connect-error"],
)
async def test_interrupt_forward_failure_logging(
    caplog: pytest.LogCaptureFixture, error: Exception, level: int, has_traceback: bool
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.runner.app")

    await _forward_interrupt(error)

    records = [r for r in caplog.records if "Interrupt forward" in r.getMessage()]
    assert [r.levelno for r in records] == [level]
    assert (records[0].exc_info is not None) is has_traceback


class _FailingServerClient:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def get(self, *args: Any, **kwargs: Any) -> Any:
        raise self._error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "has_traceback"),
    [
        (httpx.ReadError("tunnel dropped"), False),
        (ValueError("bad json"), True),
    ],
    ids=["transport-error", "invalid-json"],
)
async def test_last_item_seed_failure_logging(
    caplog: pytest.LogCaptureFixture, error: Exception, has_traceback: bool
) -> None:
    caplog.set_level(logging.WARNING, logger="omnigent.runner.app")
    history = build_session_history(
        _background_tasks=set(),
        _last_server_item_id={},
        _persist_cancellation_items=None,  # type: ignore[arg-type]
        _session_histories={},
        _session_spec_cache={},
        server_client=_FailingServerClient(error),  # type: ignore[arg-type]
    )

    await history.seed_last_server_item_id("conv_seed_logging")

    records = [r for r in caplog.records if "Last-item seed failed" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert bool(records[0].exc_info) is has_traceback
