"""A failed session-stream reopen logs one quiet line, not a traceback.

The REPL configures no log handlers, so a WARNING with ``exc_info`` falls
through to ``logging.lastResort`` and paints a traceback over the terminal.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from omnigent_client import OmnigentClient
from omnigent_client._errors import InvalidInputError, RateLimitedError, ServerError

from omnigent.repl import _repl as repl_mod


async def _pump_once_failing(
    exc: BaseException, monkeypatch: pytest.MonkeyPatch
) -> list[logging.LogRecord]:
    """Run the stream pump with a first open that raises *exc*, then a quiet stream."""
    opens = 0
    reopened = asyncio.Event()

    async def stream(session_id: str):
        nonlocal opens
        opens += 1
        if opens == 1:
            raise exc
        reopened.set()
        await asyncio.Event().wait()
        yield  # pragma: no cover - never reached

    client = Mock(spec=OmnigentClient)
    client.sessions = SimpleNamespace(stream=stream, get=AsyncMock(return_value=object()))
    adapter = repl_mod._SessionsChatReplAdapter(client=client, agent_name="test-agent")
    adapter._session_id = "conv_existing"
    for name in ("_recover_runner_if_needed", "_bind_runner_if_needed"):
        monkeypatch.setattr(adapter, name, AsyncMock())
    monkeypatch.setattr(adapter, "_hydrate_from_session_snapshot", Mock())

    records: list[logging.LogRecord] = []
    handler = logging.Handler(level=logging.DEBUG)
    handler.emit = records.append  # type: ignore[method-assign]
    repl_mod._log.addHandler(handler)
    old_level = repl_mod._log.level
    repl_mod._log.setLevel(logging.DEBUG)
    try:
        await adapter._ensure_session()
        await asyncio.wait_for(reopened.wait(), timeout=5.0)
    finally:
        repl_mod._log.removeHandler(handler)
        repl_mod._log.setLevel(old_level)
        assert adapter._stream_task is not None
        adapter._stream_task.cancel()
    return records


@pytest.mark.parametrize(
    "exc",
    [
        ServerError("Bad Gateway", 502),
        ServerError("Service Unavailable", 503),
        ServerError("Gateway Timeout", 504),
        RateLimitedError("Too Many Requests", 429, retry_after_s=1.0),
    ],
    ids=["502", "503", "504", "429"],
)
async def test_transient_stream_open_status_logs_one_line_and_reconnects(
    exc: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = await _pump_once_failing(exc, monkeypatch)

    loud = [r for r in records if r.levelno >= logging.WARNING]
    assert not loud, f"a transient stream-open status was logged loudly: {loud}"
    info = [r for r in records if r.levelno == logging.INFO and "SSE" in r.getMessage()]
    assert len(info) == 1 and info[0].exc_info is None
    assert str(exc.status_code) in info[0].getMessage()
    # The traceback stays available behind DEBUG.
    assert any(r.levelno == logging.DEBUG and r.exc_info for r in records)


async def test_other_stream_errors_still_warn_with_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records = await _pump_once_failing(InvalidInputError("bad request", 400), monkeypatch)

    warnings = [r for r in records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and warnings[0].exc_info
    assert "SSE stream error" in warnings[0].getMessage()
