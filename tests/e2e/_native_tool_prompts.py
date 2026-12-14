"""Shared steps for the native Claude Code and Codex journal, timer and reminder prompt E2Es."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from tests._helpers.mock_llm import find_captured_tool_result
from tests._helpers.polling import poll_until
from tests._helpers.session import send_user_text
from tests.e2e.conftest import configure_mock_llm, get_mock_requests

#: Every journal, timer and reminder tool, each with arguments it accepts.
FAMILY_CALLS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("sys_journal_read", {}),
    (
        "sys_journal_write_plan",
        {"name": "Unprompted tools", "steps": [{"id": "check", "name": "Check the tools"}]},
    ),
    ("sys_journal_write_status", {"step": "check", "status": "started"}),
    ("sys_journal_write_note", {"step": "check", "body": "NOTE_FROM_UNPROMPTED_TOOLS"}),
    ("sys_timer_set", {"seconds": 3600, "note": "unprompted timer"}),
    ("sys_timer_cancel", {"timer_id": "timer_absent"}),
    ("sys_reminder_set", {"message": "unprompted reminder", "delay_seconds": 3600}),
)
#: Written by the note in :data:`FAMILY_CALLS`; the server's journal holds it once it ran.
NOTE_BODY = "NOTE_FROM_UNPROMPTED_TOOLS"
#: Durable timers and one-time reminders, so those calls do their real work.
SERVER_FEATURES = {"OMNIGENT_FEATURES": "session_timers,one_time_automations"}
RUN_TIMEOUT_S = 150.0


@dataclass
class ToolRun:
    """What one scripted turn showed: each call's result, the approval cards and the journal."""

    session_id: str
    results: dict[str, str | None]
    cards: list[str]
    blocked_on: set[str]
    journal: str
    pane: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def report(self) -> str:
        return (
            f"session {self.session_id}\nresults: {json.dumps(self.results, indent=1)}\n"
            f"cards: {self.cards}\nblocked_on: {sorted(self.blocked_on)}\n"
            f"extra: {self.extra}\npane:\n{self.pane}"
        )


def process_env() -> dict[str, str]:
    """The ambient variables the server and runner keep; everything else is the test's."""
    keep = {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    return {key: value for key, value in os.environ.items() if key in keep}


def session_snapshot(client: httpx.Client, session_id: str) -> dict[str, Any]:
    response = client.get(f"/v1/sessions/{session_id}", params={"include_items": "false"})
    response.raise_for_status()
    return response.json()


def wait_for_tools(
    client: httpx.Client,
    mock_url: str,
    session_id: str,
    probe: str,
    listed: Callable[[list[dict[str, Any]]], bool],
) -> None:
    """A native CLI can answer before its MCP relay connects, so probe until it lists the tools."""
    configure_mock_llm(mock_url, [{"text": "probed"}] * 20, match=probe)
    send_user_text(client, session_id=session_id, text=probe)
    sent = 1

    def ready() -> bool:
        nonlocal sent
        requests = [r for r in get_mock_requests(mock_url) if probe in json.dumps(r)]
        if requests and listed(requests):
            return True
        if len(requests) >= sent and session_snapshot(client, session_id).get("status") == "idle":
            send_user_text(client, session_id=session_id, text=probe)
            sent += 1
        return False

    poll_until(ready, timeout_s=RUN_TIMEOUT_S, interval_s=1.0)
    poll_until(lambda: session_snapshot(client, session_id).get("status") == "idle", timeout_s=60)


def observe_calls(
    client: httpx.Client, mock_url: str, session_id: str, call_ids: list[str]
) -> ToolRun:
    """Watch until every call returns, or a little past the first prompt nobody answers."""
    results: dict[str, str | None] = dict.fromkeys(call_ids)
    cards: list[str] = []
    blocked_on: set[str] = set()
    deadline = time.monotonic() + RUN_TIMEOUT_S
    prompted_at: float | None = None
    while time.monotonic() < deadline:
        requests = get_mock_requests(mock_url)
        results = {call_id: find_captured_tool_result(requests, call_id) for call_id in call_ids}
        snapshot = session_snapshot(client, session_id)
        cards = [json.dumps(card) for card in snapshot.get("pending_elicitations") or []]
        if snapshot.get("blocked_on"):
            blocked_on.add(str(snapshot["blocked_on"]))
        if all(result is not None for result in results.values()):
            break
        if (cards or blocked_on) and prompted_at is None:
            prompted_at = time.monotonic()
        if prompted_at is not None and time.monotonic() - prompted_at > 5:
            break
        time.sleep(0.5)
    journal = client.get(f"/v1/sessions/{session_id}/journal")
    return ToolRun(
        session_id=session_id,
        results=results,
        cards=cards,
        blocked_on=blocked_on,
        journal=journal.text if journal.status_code == 200 else f"HTTP {journal.status_code}",
    )


def assert_family_ran(run: ToolRun, mode: str) -> None:
    """Every call returned its own result, with no approval card and no refusal."""
    report = run.report()
    assert not run.cards, f"{mode}: an approval card was raised\n{report}"
    missing = [call_id for call_id, result in run.results.items() if result is None]
    assert not missing, f"{mode}: calls never returned: {missing}\n{report}"
    for (name, _), result in zip(FAMILY_CALLS, run.results.values(), strict=True):
        assert result is not None
        lowered = result.lower()
        assert not result.startswith("is_error=True"), (mode, name, result)
        assert not any(word in lowered for word in _REFUSALS), (mode, name, result)
        # Codex nests the tool's JSON in its own, so compare with the quotes unescaped.
        for expected in _SUCCESS_FIELDS.get(name, ()):
            assert expected in result.replace('\\"', '"'), (mode, name, expected, result)
    # The journal write reached Omnigent's server, not just the CLI's transcript.
    assert NOTE_BODY in run.journal, f"{mode}: the note is missing from the journal\n{report}"


# What each tool returns once the server has done its work.
_SUCCESS_FIELDS = {
    "sys_journal_read": ('"entries": [',),
    "sys_journal_write_plan": ('"id": "', '"position": ', '"version": '),
    "sys_journal_write_status": ('"id": "', '"position": '),
    "sys_journal_write_note": ('"id": "', '"position": '),
    "sys_timer_set": ('"status": "scheduled"', '"durable": true', '"timer_id": "'),
    "sys_timer_cancel": ('"timer_id": "timer_absent"', '"status": "not_found"'),
    "sys_reminder_set": ('"status": "scheduled"', '"scheduled_task_id": "'),
}
# How a CLI reports a call that a permission check stopped instead of its result.
_REFUSALS = (
    "permission",
    "denied",
    "declined",
    "rejected",
    "cancelled",
    "don't ask",
    "plan mode",
    "no such tool",
    "requires approval",
    "approval policy is never",
)
