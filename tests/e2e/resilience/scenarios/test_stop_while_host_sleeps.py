"""Stop on a session whose host is asleep succeeds, and its runner stops when the host wakes.

Most failed Stops are sessions on a host that went to sleep or offline: the server can't
reach the host, so it can't confirm the runner stopped. It answered 503 "try again", but
no retry can succeed until the host is back, and automations kept retrying. Stop on such
a host now succeeds at once. When the host reconnects, the server stops the session's
runner, so the stopped session doesn't carry on, and the next message still works.

The host is put to sleep the way a laptop lid closes: its processes freeze and its network
drops, so the server sees the host's connections close.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.e2e.resilience.lab.driver import SessionDriver
from tests.e2e.resilience.lab.lab import Lab, wait_for
from tests.e2e.resilience.scenarios import _contract as contract

#: The host-launched native harness these sessions run.
_HARNESS = "codex"
#: A tool still running after the wake proves the stopped turn carried on.
_TOOL_S = 45.0


def _runner_pids(lab: Lab) -> set[int]:
    return {proc.pid for proc in lab.runner_processes()}


def _stop_while_the_host_sleeps(lab: Lab, session_id: str) -> tuple[httpx.Response, float]:
    """Freeze the host, drop its connections, wait until the server sees it offline, then Stop."""
    assert lab.client is not None
    with lab.sleep_host():
        lab.proxies.host.reset()
        wait_for(
            lambda: True if not lab.snapshot(session_id).get("host_online") else None,
            timeout=contract.RECOVERY_S,
            what="the server to see the host offline",
        )
        lab.events.emit("user", "stop", action="clicks Stop while the host sleeps")
        started = time.monotonic()
        response = lab.client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "stop_session", "data": {}},
            timeout=120,
        )
        return response, time.monotonic() - started


def _answer(response: httpx.Response, elapsed: float) -> dict[str, Any]:
    return {
        "status": response.status_code,
        "body": response.text[:300],
        "elapsed_s": round(elapsed, 2),
    }


@pytest.mark.timeout(900)
def test_stop_while_the_host_sleeps_succeeds_and_the_runner_stops_on_wake(
    lab_factory: Callable[..., Lab],
) -> None:
    lab = lab_factory()
    driver = SessionDriver.create(lab, _HARNESS)
    session_id = driver.session_id
    contract.enter(driver, contract.IDLE, outage_s=0)
    runners = _runner_pids(lab)
    assert runners, "the session's runner should be running before the host sleeps"

    response, elapsed = _stop_while_the_host_sleeps(lab, session_id)
    summary: dict[str, Any] = {"stop": _answer(response, elapsed)}

    # After the wake, the runner that served the session exits.
    stopped = contract.eventually(
        lambda: True if not runners & _runner_pids(lab) else None, timeout=contract.RECOVERY_S
    )
    summary["runner_stopped_after_wake"] = bool(stopped)
    summary["status_after_wake"] = lab.snapshot(session_id).get("status")
    # The user's next message still works: it starts the session's runner again.
    try:
        driver.round_trip(timeout=contract.RECOVERY_S)
        summary["next_message_round_trips"] = True
    except (AssertionError, TimeoutError) as exc:
        summary["next_message_round_trips"] = f"failed: {exc}"
    print(json.dumps(summary))

    assert summary["stop"]["status"] < 400, summary
    assert summary["runner_stopped_after_wake"], summary
    assert summary["status_after_wake"] == "idle", summary
    assert summary["next_message_round_trips"] is True, summary


@pytest.mark.timeout(900)
def test_a_turn_stopped_while_the_host_sleeps_does_not_finish_on_wake(
    lab_factory: Callable[..., Lab],
) -> None:
    lab = lab_factory()
    driver = SessionDriver.create(lab, _HARNESS)
    session_id = driver.session_id
    entered = contract.enter(driver, contract.TOOL_RUNNING, outage_s=_TOOL_S - 20)
    turn = entered.turn
    assert turn is not None and turn.done is not None
    runners = _runner_pids(lab)

    response, elapsed = _stop_while_the_host_sleeps(lab, session_id)
    summary: dict[str, Any] = {"stop": _answer(response, elapsed)}

    stopped = contract.eventually(
        lambda: True if not runners & _runner_pids(lab) else None, timeout=contract.RECOVERY_S
    )
    summary["runner_stopped_after_wake"] = bool(stopped)
    # The frozen tool resumes when the host wakes; it must not get to finish its turn.
    done = turn.done
    finished = contract.eventually(
        lambda: True if done.exists() or driver.count_text(turn.reply, role="assistant") else None,
        timeout=_TOOL_S + 15,
    )
    summary["stopped_turn_finished"] = bool(finished)
    summary["status_after_wake"] = lab.snapshot(session_id).get("status")
    print(json.dumps(summary))

    assert summary["stop"]["status"] < 400, summary
    assert summary["runner_stopped_after_wake"], summary
    assert not summary["stopped_turn_finished"], summary
    assert summary["status_after_wake"] == "idle", summary
