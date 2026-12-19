"""S5: the host is offline while the user, elsewhere, keeps using the session.

The host's links are down (refused, as when the laptop has no network) and the
server and browser are fine. The user sends a message, answers a pending
approval, or stops a running turn. Contract: each action is either applied
exactly once when the host returns, or refused at once so the user knows to
retry. It is never silently dropped or applied twice.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable

import httpx
import pytest

from tests.e2e.resilience.lab.driver import SessionDriver
from tests.e2e.resilience.lab.lab import Harness, Lab, wait_for
from tests.e2e.resilience.lab.proxy import Fault
from tests.e2e.resilience.lab.report import ScenarioReport
from tests.e2e.resilience.scenarios import _contract as contract

_ACTIONS = {
    "send": contract.IDLE,
    "approve": contract.APPROVAL_PENDING,
    "stop": contract.TOOL_RUNNING,
}
_KNOWN_GAPS = {
    **contract.gaps(
        "R2: the permission hook gives up after ~90s of failed re-POSTs, so an approval "
        "given while the host was offline never reaches Claude",
        [("approve", 150)],
    ),
}
#: A refusal slower than this is not "at once" for a user waiting on a button.
_PROMPT_REFUSAL_S = 35.0


def _host_offline(lab: Lab) -> list[Fault]:
    links = (lab.proxies.host, lab.proxies.model)
    faults = [link.refuse() for link in links]
    for link in links:
        link.reset()
    return faults


@pytest.mark.timeout(900)
@pytest.mark.parametrize(
    ("harness", "action", "outage_s"),
    contract.cases(_ACTIONS, contract.outages([20], [150]), _KNOWN_GAPS),
)
def test_s5_host_offline_user_acts(
    lab_factory: Callable[..., Lab], harness: Harness, action: str, outage_s: int
) -> None:
    lab = lab_factory()
    driver = SessionDriver.create(lab, harness)
    session_id = driver.session_id
    report = ScenarioReport(
        "S5 host offline, user acts", {"harness": harness, "action": action, "outage_s": outage_s}
    )
    with contract.observe(lab, driver, report) as watcher:
        entered = contract.enter(driver, _ACTIONS[action], outage_s=outage_s)
        started = time.time()
        faults = _host_offline(lab)
        try:
            time.sleep(2.0)
            response, elapsed = _act(driver, entered, action)
            accepted = response is not None and response.status_code < 400
            status = response.status_code if response is not None else "timeout"
            report.check(
                "action_accepted_or_refused_promptly",
                accepted or elapsed <= _PROMPT_REFUSAL_S,
                f"HTTP {status} after {elapsed:.1f}s",
            )
            time.sleep(max(0.0, started + outage_s - time.time()))
        finally:
            for fault in faults:
                fault.clear()
        ended = time.time()
        _check_outcome(report, lab, driver, entered, action, accepted)
        contract.check_settled_idle(report, lab, session_id)
        contract.eventually_round_trip(driver, report)
        if outage_s < contract.GRACE_S:
            contract.check_no_failure(
                report, watcher, started, max(time.time(), ended + contract.SETTLE_S)
            )
    report.require()


def _act(
    driver: SessionDriver, entered: contract.Phase, action: str
) -> tuple[httpx.Response | None, float]:
    started = time.monotonic()
    try:
        if action == "send":
            entered.turn = driver.text_turn()
            response = driver.send_raw(entered.turn, timeout=120)
        elif action == "approve":
            assert entered.approval_id is not None
            response = driver.approve(entered.approval_id)
        else:
            assert driver.lab.client is not None
            driver.lab.events.emit("user", "stop", action="clicks Stop")
            response = driver.lab.client.post(
                f"/v1/sessions/{driver.session_id}/events",
                json={"type": "stop_session", "data": {}},
                timeout=120,
            )
    except httpx.HTTPError:
        response = None
    return response, time.monotonic() - started


def _check_outcome(
    report: ScenarioReport,
    lab: Lab,
    driver: SessionDriver,
    entered: contract.Phase,
    action: str,
    accepted: bool,
) -> None:
    turn = entered.turn
    assert turn is not None
    if action == "stop":
        if not accepted:
            # A refused Stop must leave the turn alone: it finishes normally.
            contract.check_turn_completes(report, driver, turn)
            return
        stopped = contract.eventually(
            lambda: True if lab.snapshot(driver.session_id).get("status") != "running" else None,
            timeout=contract.RECOVERY_S,
        )
        report.check(
            "stop_takes_effect",
            bool(stopped),
            f"status={lab.snapshot(driver.session_id).get('status')}",
        )
        # The tool outlives the outage by about 20 s (longer for a Codex chain that
        # stalled on hooks); finishing at any point proves it was only shown as stopped.
        assert turn.done is not None
        done = turn.done
        ran_on = contract.eventually(
            lambda: (
                True if done.exists() or driver.count_text(turn.reply, role="assistant") else None
            ),
            timeout=contract.RECOVERY_S + 30,
        )
        report.check(
            "stopped_turn_does_not_finish",
            not ran_on,
            "the stopped turn finished on the host after it returned" if ran_on else "",
        )
        return
    if action == "approve" and not accepted:
        # A refused approval leaves the prompt for the user to answer once reachable.
        pending = contract.eventually(
            lambda: driver.pending_approval(turn), timeout=contract.SETTLE_S
        )
        report.check(
            "refused_approval_can_be_answered_again",
            pending is not None,
            "" if pending else "no pending approval after the host returned",
        )
        if pending is not None:
            driver.approve(str(pending["elicitation_id"]))
    if action == "send" and not accepted:
        copies = driver.count_text(turn.marker, role="user")
        report.check("refused_message_not_delivered", copies == 0, f"{copies} copies")
        return
    contract.check_turn_completes(report, driver, turn)


def _terminal_sockets(lab: Lab, session_id: str) -> list[str]:
    assert lab.observer is not None
    response = lab.observer.get(f"/v1/sessions/{session_id}/resources")
    response.raise_for_status()
    return [
        str(row["metadata"]["tmux_socket"])
        for row in response.json().get("data", [])
        if row.get("type") == "terminal" and (row.get("metadata") or {}).get("tmux_socket")
    ]


def _tmux_alive(socket: str) -> bool:
    result = subprocess.run(
        ["tmux", "-S", socket, "has-session"], capture_output=True, timeout=10, check=False
    )
    return result.returncode == 0


@pytest.mark.timeout(900)
@pytest.mark.parametrize("harness", contract.HARNESSES)
def test_s5_host_offline_user_deletes_session(
    lab_factory: Callable[..., Lab], harness: Harness
) -> None:
    """A session deleted while its host is offline must stop on the host once it returns."""
    outage_s = 20
    lab = lab_factory()
    driver = SessionDriver.create(lab, harness)
    driver.round_trip()
    sockets = _terminal_sockets(lab, driver.session_id)
    assert sockets and all(_tmux_alive(socket) for socket in sockets)

    assert lab.client is not None
    started = time.time()
    faults = _host_offline(lab)
    try:
        wait_for(
            lambda: True if not lab.snapshot(driver.session_id).get("host_online") else None,
            timeout=contract.SETTLE_S,
            what="the server to see the host offline",
        )
        lab.events.emit("user", "delete", action="deletes the session")
        response = lab.client.delete(f"/v1/sessions/{driver.session_id}", timeout=120)
        assert response.status_code == 200, f"{response.status_code} {response.text}"
        time.sleep(max(0.0, started + outage_s - time.time()))
    finally:
        for fault in faults:
            fault.clear()

    def _host_online() -> bool | None:
        assert lab.observer is not None
        host = lab.observer.get(f"/v1/hosts/{lab.host_id}")
        return True if host.status_code == 200 and host.json().get("status") == "online" else None

    wait_for(_host_online, timeout=contract.SETTLE_S, what="the host to reconnect")
    stopped = contract.eventually(
        lambda: True if not any(_tmux_alive(socket) for socket in sockets) else None,
        timeout=contract.RECOVERY_S,
    )
    assert stopped, (
        f"session deleted during the outage still runs its {harness} terminal "
        f"{contract.RECOVERY_S:g}s after the host returned: {sockets}"
    )
