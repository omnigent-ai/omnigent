"""A timer's run says "succeeded" only once its session took the wake.

A durable timer that fires while the session is mid-turn reaches a runner that
holds the wake for later rather than starting a turn on it. That run is
dispatched, not delivered: it reads ``running`` until a turn takes the wake,
and ``failed`` if the runner goes away first. The server, runner, scheduler and
tunnel are real processes; a gated mock model holds the session's turn open.

Excluded from default ``pytest`` runs via ``--ignore=tests/e2e``. Invoke with::

    pytest tests/e2e/test_timer_held_wake_run_status_e2e.py -v
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.live_server import terminate_process
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import ServerRunner
from tests.e2e.conftest import (
    configure_mock_llm,
    release_mock_gate,
    send_user_message_to_session,
    set_fallback_mock_llm,
)
from tests.e2e.test_session_timers_e2e import (
    _DURABLE_SECONDS,
    _REPLY,
    _durable_timer_env,
    _firings,
    _model_saw,
    _set_timer,
    _timer_session,
    _timer_stack,
)

pytestmark = [
    pytest.mark.timeout(900, method="signal"),
    # The short durable clock is a test-only env that 0.28 servers and runners read.
    pytest.mark.min_server_version("0.28.0"),
    pytest.mark.min_runner_version("0.28.0"),
]

_HELD_LOG_LINE = "buffering message for active turn"


def _gate_pending(mock_url: str) -> bool:
    return bool(httpx.get(f"{mock_url}/gate/pending", timeout=5).json().get("pending"))


def _fired_run(client: httpx.Client, timer_id: str) -> dict[str, Any] | None:
    """The timer's first run whose wake has been sent, or ``None`` before it fires."""
    response = client.get(f"/v1/scheduled-tasks/{timer_id}/runs")
    response.raise_for_status()
    body = response.json()
    runs = [
        run
        for run in body.get("runs") or body.get("data") or []
        if run.get("status") not in {"scheduled", "starting"}
    ]
    return min(runs, key=lambda run: run.get("scheduled_at") or 0) if runs else None


def _runner_held_a_wake(stack: ServerRunner) -> bool:
    """Whether the runner logged that it held a message for the turn in progress."""
    paths = set(stack.root.glob("*.log")) | set((stack.runner_home / ".omnigent").rglob("*.log"))
    return any(_HELD_LOG_LINE in path.read_text(errors="replace") for path in paths)


def _fire_into_busy_turn(
    client: httpx.Client, stack: ServerRunner, mock_url: str, model: str
) -> tuple[str, str, dict[str, Any]]:
    """Set a durable timer, hold a turn open across its firing, and return the fired run."""
    session_id = _timer_session(client, stack, mock_url, model)
    timer = _set_timer(
        client,
        mock_url,
        session_id,
        model,
        {"seconds": _DURABLE_SECONDS, "repeat": True, "note": "check the queue"},
    )
    assert (timer["status"], timer["durable"]) == ("scheduled", True), timer
    timer_id = timer["timer_id"]
    fire_at = datetime.fromisoformat(timer["fire_at"]).timestamp()
    poll_until(
        lambda: client.get(f"/v1/sessions/{session_id}").json()["status"] == "idle",
        timeout_s=60,
    )
    configure_mock_llm(mock_url, [{"text": "Still on it.", "block": True}], key=model)
    send_user_message_to_session(client, session_id=session_id, content="Work on the report.")
    poll_until(lambda: _gate_pending(mock_url), timeout_s=60)
    assert time.time() < fire_at, "the turn started after the timer fired; lengthen the timer"

    poll_until(
        lambda: _fired_run(client, timer_id),
        timeout_s=fire_at - time.time() + 30,
        interval_s=0.2,
    )
    run = _fired_run(client, timer_id)
    assert run is not None
    # The wake went out while the turn was still open, and the runner held it.
    assert _firings(client, session_id, timer_id), stack.log_tail()
    assert _gate_pending(mock_url)
    poll_until(lambda: _runner_held_a_wake(stack), timeout_s=30)
    return session_id, timer_id, run


def test_a_held_wake_reads_running_until_a_turn_takes_it(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    model = f"mock-timer-held-{uuid.uuid4().hex[:6]}"
    set_fallback_mock_llm(mock_url, model, _REPLY)
    timer_env = _durable_timer_env(tmp_path)
    with _timer_stack(tmp_path, server_env=timer_env, runner_env=timer_env) as (stack, client):
        try:
            session_id, timer_id, run = _fire_into_busy_turn(client, stack, mock_url, model)
            assert run["status"] == "running", run
        finally:
            release_mock_gate(mock_url)

        poll_until(lambda: _model_saw(mock_url, model, f"timer {timer_id} fired"), timeout_s=60)
        poll_until(
            lambda: (_fired_run(client, timer_id) or {}).get("status") == "succeeded",
            timeout_s=60,
        )
        assert client.get(f"/v1/sessions/{session_id}").status_code == 200


def test_a_held_wake_the_runner_never_takes_does_not_read_succeeded(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    model = f"mock-timer-lost-{uuid.uuid4().hex[:6]}"
    set_fallback_mock_llm(mock_url, model, _REPLY)
    timer_env = _durable_timer_env(tmp_path)
    with _timer_stack(tmp_path, server_env=timer_env, runner_env=timer_env) as (stack, client):
        try:
            _, timer_id, _ = _fire_into_busy_turn(client, stack, mock_url, model)
            # The runner goes away holding the wake, so no turn ever takes it.
            terminate_process(stack.runner)
            stack.runner = None
            poll_until(
                lambda: (
                    not client.get(f"/v1/runners/{stack.runner_id}/status").json().get("online")
                ),
                timeout_s=60,
            )
            poll_until(
                lambda: (_fired_run(client, timer_id) or {}).get("status") != "running",
                timeout_s=90,
            )
            assert (_fired_run(client, timer_id) or {}).get("status") == "failed", _fired_run(
                client, timer_id
            )
        finally:
            release_mock_gate(mock_url)
