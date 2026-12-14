"""Stop on an idle session succeeds while its host sleeps; a turn under way keeps the 503.

The host sleeps the way a laptop lid closes: its processes freeze and its links drop. The
server enables ``serving_capacity``, which ``offline_host_stop`` follows.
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
#: Long enough that the tool is still running when the host sleeps.
_TOOL_S = 45.0
#: ``offline_host_stop`` follows this existing feature until a deployment names it.
_FEATURES = ("serving_capacity",)


def _runner_pids(lab: Lab) -> set[int]:
    return {proc.pid for proc in lab.runner_processes()}


def _stop_while_the_host_sleeps(lab: Lab, session_id: str) -> dict[str, Any]:
    """Freeze the host, drop its links, wait until the server sees it gone, then Stop."""
    assert lab.client is not None
    with lab.sleep_host():
        lab.proxies.host.reset()
        wait_for(
            lambda: (
                True
                if not lab.snapshot(session_id).get("host_online")
                and not lab.snapshot(session_id).get("runner_online")
                else None
            ),
            timeout=contract.RECOVERY_S,
            what="the server to see the host and runner offline",
        )
        status_before = lab.snapshot(session_id).get("status")
        lab.events.emit("user", "stop", action="clicks Stop while the host sleeps")
        started = time.monotonic()
        response: httpx.Response = lab.client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "stop_session", "data": {}},
            timeout=120,
        )
        elapsed = time.monotonic() - started
    return {
        "status_before_stop": status_before,
        "stop": {
            "status": response.status_code,
            "body": response.text[:300],
            "elapsed_s": round(elapsed, 2),
        },
    }


def _back_online(lab: Lab, session_id: str) -> bool:
    snapshot = lab.snapshot(session_id)
    return bool(snapshot.get("host_online") and snapshot.get("runner_online"))


@pytest.mark.timeout(900)
def test_stop_on_an_idle_session_succeeds_while_its_host_sleeps(
    lab_factory: Callable[..., Lab],
) -> None:
    lab = lab_factory(server_features=_FEATURES)
    driver = SessionDriver.create(lab, _HARNESS)
    session_id = driver.session_id
    contract.enter(driver, contract.IDLE, outage_s=0)
    runners = _runner_pids(lab)
    assert runners, "the session's runner should be running before the host sleeps"

    summary = _stop_while_the_host_sleeps(lab, session_id)
    answer = summary["stop"]
    summary["runner_stopped"] = (
        json.loads(answer["body"]).get("runner_stopped") if answer["status"] < 400 else None
    )
    # Nothing was stopped: after the wake, the same runner comes back idle.
    summary["back_online"] = bool(
        contract.eventually(
            lambda: True if _back_online(lab, session_id) else None, timeout=contract.RECOVERY_S
        )
    )
    summary["same_runner_after_wake"] = bool(runners & _runner_pids(lab))
    summary["status_after_wake"] = lab.snapshot(session_id).get("status")
    # The user's next message works.
    try:
        driver.round_trip(timeout=contract.RECOVERY_S)
        summary["next_message_round_trips"] = True
    except (AssertionError, TimeoutError) as exc:
        summary["next_message_round_trips"] = f"failed: {exc}"
    print(json.dumps(summary))

    assert summary["status_before_stop"] == "idle", summary
    assert answer["status"] < 400, summary
    # The answer says so: the runner wasn't stopped.
    assert summary["runner_stopped"] is False, summary
    assert summary["back_online"], summary
    assert summary["same_runner_after_wake"], summary
    assert summary["status_after_wake"] == "idle", summary
    assert summary["next_message_round_trips"] is True, summary


@pytest.mark.timeout(900)
def test_stop_on_a_turn_under_way_keeps_its_503_while_the_host_sleeps(
    lab_factory: Callable[..., Lab],
) -> None:
    lab = lab_factory(server_features=_FEATURES)
    driver = SessionDriver.create(lab, _HARNESS)
    session_id = driver.session_id
    entered = contract.enter(driver, contract.TOOL_RUNNING, outage_s=_TOOL_S - 20)
    turn = entered.turn
    assert turn is not None and turn.done is not None

    summary = _stop_while_the_host_sleeps(lab, session_id)
    # The Stop didn't land, so after the wake the frozen turn goes on and finishes.
    done = turn.done
    finished = contract.eventually(
        lambda: True if done.exists() or driver.count_text(turn.reply, role="assistant") else None,
        timeout=_TOOL_S + contract.RECOVERY_S,
    )
    summary["turn_finished_after_wake"] = bool(finished)
    print(json.dumps(summary))

    assert summary["stop"]["status"] == 503, summary
    assert "runner_unavailable" in summary["stop"]["body"], summary
    assert summary["turn_finished_after_wake"], summary
