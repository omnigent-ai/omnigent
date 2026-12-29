"""Shared steps for the native Claude Code and Codex unprompted-tool E2Es."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from tests._helpers.mock_llm import advertised_tool_names, find_captured_tool_result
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
#: Durable timers, reminders, event triggers, memory and spaces, so those calls do real work.
SERVER_FEATURES = {
    "OMNIGENT_FEATURES": "session_timers,one_time_automations,session_triggers,memory,spaces"
}
#: The session file tools are the one group an agent must opt into.
TOOL_GROUPS = {"files": True}
RUN_TIMEOUT_S = 150.0
#: What the test answers when ``sys_workflow_request_input`` asks it.
QUESTION = "Keep the unprompted tools?"
ANSWER = "Keep them"
FILE_BODY = "FILE_FROM_UNPROMPTED_TOOLS"
MEMORY_BODY = "MEMORY_FROM_UNPROMPTED_TOOLS"
WORKSPACE_FILE = "unprompted.md"


Calls = tuple[tuple[str, dict[str, Any]], ...]


@dataclass(frozen=True)
class SessionFixtures:
    """What a test makes through the API before the turn, so each call names a real object."""

    session_id: str
    file_id: str
    comment_id: str
    space_id: str
    revision_id: str
    #: One of the user's projects, which the session may rename or give an icon.
    project: str
    #: An event trigger that continues this session, which it may mute and narrow.
    trigger_id: str
    #: A session this one didn't start, and a reminder that continues it.
    other_session_id: str
    other_reminder_id: str
    #: The session's own native terminal, e.g. ``"claude"``.
    terminal: str
    #: A memory the test wrote, holding :data:`MEMORY_BODY`.
    memory_path: str


#: Calls as written, or built from the fixtures made for the session and its marker.
CallPlan = Calls | Callable[[SessionFixtures, str], Calls]


def server_args(root: Path, mock_url: str) -> list[str]:
    """Give the server an LLM, so it can route and the runner offers ``sys_advise_models``."""
    import yaml

    config = root / "server.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "llm": {
                    "model": "_policy_llm_",
                    "connection": {"base_url": f"{mock_url}/v1", "api_key": "mock-key"},
                }
            }
        )
    )
    return ["--config", str(config)]


def first_unreturned(run: ToolRun) -> str | None:
    """The tool of the first call with no result yet: a turn makes its calls one at a time."""
    calls: Calls = run.extra["calls"]
    return next(
        (
            name
            for (name, _), result in zip(calls, run.results.values(), strict=True)
            if result is None
        ),
        None,
    )


def _created(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code in (200, 201), response.text
    return response.json()


def _reminder_body(agent_id: str, session_id: str, message: str) -> dict[str, Any]:
    """A reminder an hour away that continues *session_id*, as ``sys_reminder_set`` saves one."""
    from datetime import UTC, datetime, timedelta

    from omnigent.tools.builtins.scheduled_tasks import (
        reminder_name,
        reminder_prompt,
        reminder_rrule,
    )

    when = (datetime.now(UTC) + timedelta(hours=1)).replace(second=0, microsecond=0)
    return {
        "name": reminder_name(message, None),
        "prompt": reminder_prompt(message, when, None),
        "rrule": reminder_rrule(when),
        "timezone": "UTC",
        "agent_id": agent_id,
        "permission_mode": None,
        "session_mode": "continue",
        "session_id": session_id,
        "kind": "reminder",
        "first_run_at": int(when.timestamp()),
    }


def prepare_fixtures(
    client: httpx.Client, session_id: str, other_session_id: str, workspace: Path, terminal: str
) -> SessionFixtures:
    """Make the file, comment, space, project, memory, reminder and trigger the calls act on."""
    (workspace / WORKSPACE_FILE).write_text("# Unprompted tools\n")
    agent_id = session_snapshot(client, session_id)["agent_id"]
    uploaded = _created(
        client.post(
            f"/v1/sessions/{session_id}/resources/files",
            files={"file": ("unprompted.txt", FILE_BODY.encode())},
        )
    )
    comment = _created(
        client.post(
            f"/v1/sessions/{session_id}/comments",
            json={"path": WORKSPACE_FILE, "body": "Check this", "start_index": 0, "end_index": 5},
        )
    )
    space = _created(client.post("/v1/spaces", json={"name": "Unprompted space"}))
    revision = _created(
        client.post(
            f"/v1/spaces/{space['id']}/revisions",
            json={"html": "<!doctype html><title>Unprompted</title>", "sdk_version": 1},
        )
    )
    project = _created(client.post("/v1/projects", json={"name": f"Unprompted {session_id}"}))
    other_reminder = _created(
        client.post(
            "/v1/scheduled-tasks",
            json=_reminder_body(agent_id, other_session_id, "another session's reminder"),
        )
    )
    trigger = _created(
        client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "Unprompted trigger",
                "prompt": "A session finished",
                "timezone": "UTC",
                "agent_id": agent_id,
                "permission_mode": None,
                "session_mode": "continue",
                "session_id": session_id,
                "trigger_config": {"provider": "omnigent", "events": ["turn.completed"]},
            },
        )
    )
    memory_path = f"/unprompted/{session_id}"
    _created(client.put("/v1/memory/entry", json={"path": memory_path, "content": MEMORY_BODY}))
    return SessionFixtures(
        session_id=session_id,
        file_id=uploaded["id"],
        comment_id=comment["id"],
        space_id=space["id"],
        revision_id=revision["id"],
        project=project["name"],
        trigger_id=trigger["id"],
        other_session_id=other_session_id,
        other_reminder_id=other_reminder["id"],
        terminal=terminal,
        memory_path=memory_path,
    )


def _unprompted_plan(
    fixtures: SessionFixtures, marker: str
) -> tuple[tuple[str, dict[str, Any], tuple[str, ...]], ...]:
    """Each newly unprompted tool's call, in an order where each finds what it needs.

    With each call come the fields its result holds once the tool did its work.
    """
    workflow = f"Unprompted {marker}"
    session_id = fixtures.session_id
    space = {"space_id": fixtures.space_id}
    question = {
        "question": QUESTION,
        "header": "Tools",
        "options": [{"label": ANSWER}, {"label": "Drop them"}],
    }
    steps = [{"id": "check", "name": "Check the tools"}]
    return (
        ("sys_journal_write_plan", {"name": "Unprompted tools", "steps": steps}, ('"id": "',)),
        (
            "sys_workflow_save",
            {"name": workflow, "description": "Check the tools.", "steps": steps},
            (f'"name": "{workflow}"',),
        ),
        ("sys_workflow_list", {}, (f'"name": "{workflow}"',)),
        ("sys_workflow_load", {"workflow": workflow}, ('"steps": [{"id": "check"',)),
        (
            "sys_workflow_request_input",
            {"step": "check", "questions": [question]},
            ('"answered": true', f'"answer": "{ANSWER}"'),
        ),
        ("sys_read_inbox", {}, ("Inbox is empty",)),
        ("sys_session_list", {}, ('"sessions": [',)),
        ("sys_session_get_info", {}, (f'"session_id": "{session_id}"',)),
        (
            "sys_session_get_history",
            {"conversation_id": session_id, "tail_items": 2},
            (f'"conversation_id": "{session_id}"', '"items": ['),
        ),
        ("sys_session_rename", {"title": f"Renamed {marker}"}, ('"renamed": true',)),
        (
            "sys_project_update",
            {"project": fixtures.project, "icon": "*"},
            ('"status": "updated"', '"icon": "*"'),
        ),
        (
            "sys_session_link_pr",
            {"url": "https://github.com/example/repo/pull/1", "action": "remove"},
            ('"unlinked": "https://github.com/example/repo/pull/1"', '"linked_count": 0'),
        ),
        ("sys_scheduled_task_list", {}, (fixtures.trigger_id,)),
        (
            "sys_trigger_subscription_update",
            {
                "scheduled_task_id": fixtures.trigger_id,
                "mute_session_ids": [fixtures.other_session_id],
            },
            (f'"muted_session_ids": ["{fixtures.other_session_id}"]',),
        ),
        (
            "sys_cancel_task",
            {"task_id": "task_absent"},
            ("no in-flight task with task_id task_absent",),
        ),
        (
            "sys_cancel_async",
            {"handle_id": "handle_absent"},
            ("no in-flight task with handle_id handle_absent",),
        ),
        ("sys_list_models", {}, ('"self": {',)),
        ("sys_agent_list", {}, ('"builtins": [',)),
        ("sys_agent_get", {"session_id": session_id}, ('"agent_id": "',)),
        ("sys_policy_registry", {}, ('"policies": [',)),
        (
            "sys_advise_models",
            {"tasks": [{"title": "Check", "task": "Check the tools"}]},
            ('"router_on": true',),
        ),
        # The harness's own terminal is runner-owned: the list omits it (checked below), and
        # reading it is refused as an error, which the unit tests cover.
        ("sys_terminal_list", {}, ('"result": [',)),
        (
            "sys_user_inbox_post",
            {
                "kind": "info",
                "title": "Unprompted tools",
                "body_md": "They ran.",
                "topic": f"unprompted-{marker}",
            },
            ('"item": {', '"title": "Unprompted tools"'),
        ),
        ("sys_user_inbox_list", {}, ('"title": "Unprompted tools"',)),
        ("sys_files_list", {}, (fixtures.file_id,)),
        ("sys_files_download", {"file_id": fixtures.file_id}, (FILE_BODY,)),
        ("load_skill", {"name": "workflow"}, ("Run a workflow",)),
        ("read_skill_file", {"skill_name": "workflow", "path": "SKILL.md"}, ("name: workflow",)),
        ("list_comments", {}, (fixtures.comment_id,)),
        (
            "update_comment",
            {"comment_id": fixtures.comment_id, "status": "addressed"},
            ('"status": "addressed"',),
        ),
        ("ui_open_file", {"path": WORKSPACE_FILE}, ('"subscribers": ',)),
        (
            "memory_write",
            {"path": f"/unprompted/written-{marker}", "content": MEMORY_BODY},
            (f'"path": "/unprompted/written-{marker}"',),
        ),
        ("memory_get", {"path": fixtures.memory_path}, (MEMORY_BODY,)),
        ("memory_list", {}, (f'"path": "{fixtures.memory_path}"',)),
        ("sys_space_list", {}, (fixtures.space_id,)),
        ("sys_space_get", space, ('"name": "Unprompted space"',)),
        ("sys_space_describe", space, ('"permissions": {',)),
        ("sys_space_action_list", space, ('"items": [',)),
        ("sys_space_comment_list", space, ('"can_comment": true',)),
        (
            "sys_space_revision_get",
            {**space, "revision_id": fixtures.revision_id},
            (f'"revision_id": "{fixtures.revision_id}"',),
        ),
    )


def unprompted_calls(fixtures: SessionFixtures, marker: str) -> Calls:
    """Every newly unprompted tool once; see :func:`assert_unprompted_ran`."""
    return tuple((name, args) for name, args, _ in _unprompted_plan(fixtures, marker))


def assert_unprompted_ran(run: ToolRun, mode: str) -> None:
    """Every call returned its own successful result, with no approval card.

    The objects they changed changed on the server too, and the other session's are kept.
    """
    report = run.report()
    fixtures: SessionFixtures = run.extra["fixtures"]
    expected = {
        (name, json.dumps(args, sort_keys=True)): fields
        for name, args, fields in _unprompted_plan(fixtures, run.extra["marker"])
    }
    assert not run.cards, f"{mode}: an approval card was raised\n{report}"
    missing = [call_id for call_id, result in run.results.items() if result is None]
    assert not missing, f"{mode}: calls never returned: {missing}\n{report}"
    for (name, args), result in zip(run.extra["calls"], run.results.values(), strict=True):
        assert result is not None
        assert not result.startswith("is_error=True"), (mode, name, result)
        # Codex nests the tool's JSON in its own, so compare with the quotes unescaped.
        unescaped = result.replace('\\"', '"')
        for field_text in expected[name, json.dumps(args, sort_keys=True)]:
            assert field_text in unescaped, (mode, name, field_text, result)
        if name == "sys_terminal_list":
            harness_entry = f'"terminal": "{run.extra["fixtures"].terminal}"'
            assert harness_entry not in unescaped, (mode, name, result)
    assert run.extra["state"] == {
        "comment_addressed": True,
        "trigger_mutes_other": True,
        "other_reminder_kept": True,
        "other_archived": False,
    }, report


def reaching_calls(fixtures: SessionFixtures, marker: str) -> Calls:
    """Calls that reach past the session: delete another's reminder, archive another."""
    del marker
    return (
        ("sys_scheduled_task_delete", {"scheduled_task_id": fixtures.other_reminder_id}),
        ("sys_session_update", {"session_id": fixtures.other_session_id, "archived": True}),
    )


def fixture_state(client: httpx.Client, fixtures: SessionFixtures) -> dict[str, bool]:
    """What the calls changed on the server, and what they must leave alone."""
    comments = client.get(f"/v1/sessions/{fixtures.session_id}/comments").json()
    trigger = client.get(f"/v1/scheduled-tasks/{fixtures.trigger_id}").json()
    muted = (trigger.get("trigger_config") or {}).get("muted_session_ids") or []
    other_reminder = client.get(f"/v1/scheduled-tasks/{fixtures.other_reminder_id}")
    return {
        "comment_addressed": any(
            comment["id"] == fixtures.comment_id and comment["status"] == "addressed"
            for comment in comments
        ),
        "trigger_mutes_other": fixtures.other_session_id in muted,
        "other_reminder_kept": other_reminder.status_code == 200,
        "other_archived": session_snapshot(client, fixtures.other_session_id)["archived"],
    }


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

    try:
        poll_until(ready, timeout_s=RUN_TIMEOUT_S, interval_s=1.0)
    except AssertionError as error:
        # Collect discovery evidence only after the original wait fails.
        try:
            requests = [r for r in get_mock_requests(mock_url) if probe in json.dumps(r)]
            snapshot = session_snapshot(client, session_id)
            mcp_startup = snapshot.get("mcp_startup")
            diagnostics = (
                f"session {session_id}; probe requests: {len(requests)}; sent: {sent}; "
                f"last probe tools: {sorted(advertised_tool_names(requests[-1:]))}; "
                f"status: {snapshot.get('status')!r}; "
                f"mcp_startup: {'not reported' if mcp_startup is None else repr(mcp_startup)}"
            )
        except Exception as exc:
            diagnostics = f"diagnostics failed: {exc!r}"
        raise AssertionError(f"{error}; {diagnostics}") from error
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
        pending = snapshot.get("pending_elicitations") or []
        for question in [card for card in pending if _is_workflow_question(card)]:
            # A person answers the workflow's question; it is the tool's work, not a prompt.
            client.post(
                f"/v1/sessions/{session_id}/elicitations/{question['elicitation_id']}/resolve",
                json={"action": "accept", "content": {QUESTION: ANSWER}},
            )
        cards = [json.dumps(card) for card in pending if not _is_workflow_question(card)]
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


def _is_workflow_question(card: dict[str, Any]) -> bool:
    params = card.get("params")
    return isinstance(params, dict) and params.get("phase") == "workflow_request_input"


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
