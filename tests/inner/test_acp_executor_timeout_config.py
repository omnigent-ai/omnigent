"""Tests for ACP executor timeout configuration."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from unittest.mock import Mock

import pytest

from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import ExecutorError, TurnComplete

_TIMEOUT_ENV = "HARNESS_ACP_PROMPT_TIMEOUT_S"
_PRINT_TIMEOUT = (
    "from omnigent.inner.acp_executor import _PROMPT_TIMEOUT_SECONDS; "
    "print(_PROMPT_TIMEOUT_SECONDS)"
)


def _subprocess_env(value: str | None) -> dict[str, str]:
    env = os.environ.copy()
    if value is None:
        env.pop(_TIMEOUT_ENV, None)
    else:
        env[_TIMEOUT_ENV] = value
    return env


def test_prompt_timeout_defaults_and_override() -> None:
    assert (
        subprocess.check_output(
            [sys.executable, "-c", _PRINT_TIMEOUT],
            env=_subprocess_env(None),
            text=True,
        ).strip()
        == "None"
    )
    assert (
        subprocess.check_output(
            [sys.executable, "-c", _PRINT_TIMEOUT],
            env=_subprocess_env("7200"),
            text=True,
        ).strip()
        == "7200.0"
    )


def test_prompt_timeout_malformed_value_fails_loud() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _PRINT_TIMEOUT],
        env=_subprocess_env("not-a-number"),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert _TIMEOUT_ENV in result.stderr.strip().splitlines()[-1]


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_prompt_timeout_rejects_non_positive_or_non_finite_values(value: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _PRINT_TIMEOUT],
        env=_subprocess_env(value),
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert _TIMEOUT_ENV in result.stderr.strip().splitlines()[-1]


async def test_run_turn_waits_without_timeout_when_default_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.inner.acp_executor._PROMPT_TIMEOUT_SECONDS", None)
    executor = AcpExecutor(AcpAgentConfig(command="unused", omnigent_mcp=False))
    executor._proc = Mock(returncode=None)
    executor._initialized = True
    executor._session_id = "acp-session"
    executor._system_prompt_sent = True

    tasks: list[asyncio.Task[None]] = []

    async def send(message: dict) -> None:
        req_id = message["id"]

        async def finish_later() -> None:
            await asyncio.sleep(0.05)
            executor._pending[req_id].set_result({"result": {"stopReason": "end_turn"}})

        tasks.append(asyncio.create_task(finish_later()))

    executor._send = send  # type: ignore[method-assign]
    events = [
        event
        async for event in executor.run_turn([{"role": "user", "content": "hi"}], [], "system")
    ]
    assert any(isinstance(event, TurnComplete) for event in events)


async def test_run_turn_respects_finite_prompt_timeout_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.inner.acp_executor._PROMPT_TIMEOUT_SECONDS", 0.05)
    executor = AcpExecutor(AcpAgentConfig(command="unused", omnigent_mcp=False))
    executor._proc = Mock(returncode=None)
    executor._initialized = True
    executor._session_id = "acp-session"
    executor._system_prompt_sent = True

    async def send(message: dict) -> None:
        _ = message

    executor._send = send  # type: ignore[method-assign]
    events = [
        event
        async for event in executor.run_turn([{"role": "user", "content": "hi"}], [], "system")
    ]
    assert events == [ExecutorError(message="Timeout waiting for ACP response", retryable=True)]
