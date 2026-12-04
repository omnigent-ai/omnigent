"""Project ticket notifications for the current main conversation."""

from __future__ import annotations

import json
from typing import Any

from omnigent.runtime.project_ticket_instructions import FINAL_UPDATE_REMINDER


def _enters_completed_stage(event: dict[str, Any]) -> bool:
    stage = event["payload"].get("stage")
    return (
        event["kind"] == "updated" and isinstance(stage, dict) and bool(stage.get("is_complete"))
    )


def _event_section(
    event: dict[str, Any], *, finalized: set[str], worker_reply_seconds: float | None
) -> str:
    note = ""
    if event.get("escalated"):
        minutes = round((worker_reply_seconds or 0) / 60)
        note = (
            f"\n\nNo worker linked to this ticket replied to this person's comment within "
            f"{minutes} minute{'' if minutes == 1 else 's'}. Answer it or hand it on."
        )
    elif _enters_completed_stage(event) and event["ticket_id"] not in finalized:
        note = f"\n\n{FINAL_UPDATE_REMINDER}"
    person = (
        f" · by {event['user_id']}"
        if event.get("session_id") is None
        and event.get("agent_id") is None
        and event.get("user_id")
        and event.get("user_id") != event.get("project_owner")
        else ""
    )
    return (
        f"Ticket {event['ticket_id']} · {event['kind']}{person}\n"
        + json.dumps(event["payload"], ensure_ascii=False)
        + note
    )


def ticket_update_message(project_id: str, event: dict[str, Any]) -> str:
    return (
        f"Automatic ticket update for project {project_id}. "
        "Use the orchestrator skill to handle it.\n\n"
        + _event_section(event, finalized=set(), worker_reply_seconds=None)
    )


# A person's comment on a finished ticket may ask for more work; it must not stay hidden there.
_COMPLETED_TICKET_COMMENT = (
    " This ticket is in its completed stage. If the comment asks for more work on its "
    "outcome, move the ticket back to the unfinished stage that fits with sys_ticket_update "
    "(stage_id plus a comment saying why), or file a follow-up with sys_ticket_create, link it "
    "with sys_ticket_link and say so in your reply here. A thank-you or a question that needs "
    "no work leaves the ticket where it is."
)


def _person(event: dict[str, Any]) -> str:
    """Who made a person's event, as a turn names them, so the agent never has to guess."""
    person = event.get("person") or event.get("user_id")
    return str(person) if person else "A person"


def ticket_comment_for_worker_message(
    project_id: str, event: dict[str, Any], *, completed: bool = False
) -> str:
    """A worker's turn for a person's comment on a ticket it is linked to.

    :param completed: The ticket is in its completed stage, so the turn also says how
        to reopen it or file a follow-up when the comment asks for more work.
    """
    title = event.get("ticket_title") or ""
    return (
        f'{_person(event)} commented on ticket {event["ticket_id"]} "{title}" in project '
        f"{project_id}, which you are linked to:\n\n"
        f"{event['payload'].get('text', '')}\n\n"
        "You are the one agent asked to answer it; the ticket's other agents were not woken. "
        "Reply on the ticket yourself with sys_ticket_comment; while this comment is open your "
        "reply is shown to them as a human-facing comment, so write it in plain language. Then "
        "act on it if it asks for work. The orchestrator is only told in its digest once you "
        "reply. If it is meant for another agent, say so on the ticket and @mention that "
        "identity or message your coordinator."
        + (
            " Their comment cleared the ticket's needs-human label. If it does not resolve "
            "your question, add needs-human back with sys_ticket_update, keeping the other "
            "labels, and ask again exactly."
            if event["payload"].get("cleared_needs_human")
            else ""
        )
        + (_COMPLETED_TICKET_COMMENT if completed else "")
    )


def _gate_labels_text(event: dict[str, Any]) -> str:
    return ", ".join(f"`{key}`" for key in event["payload"].get("gate_labels_added") or [])


def ticket_gate_label_for_worker_message(project_id: str, event: dict[str, Any]) -> str:
    """A worker's turn when a person adds a sign-off label, such as ``risk-ok``."""
    title = event.get("ticket_title") or ""
    cleared = (
        " That answered the ticket's needs-human ask, so the label was cleared; if it doesn't "
        "resolve your question, add needs-human back with sys_ticket_update, keeping the other "
        "labels, and ask again exactly."
        if event["payload"].get("answered_ask")
        else ""
    )
    return (
        f"{_person(event)} added {_gate_labels_text(event)} on ticket {event['ticket_id']} "
        f'"{title}" '
        f"in project {project_id}, which you are linked to.{cleared}\n\n"
        "Carry on with the step that waited on it: for example, hand the approved SHA to "
        "whoever lands it, or retry the gate check. You are the one agent woken for it. "
        "Note what you did on the ticket with sys_ticket_comment."
    )


def ticket_gate_label_for_merger_message(
    project_id: str, event: dict[str, Any], approved: str
) -> str:
    """The Merger's turn when a person's sign-off unblocks a ticket's approved commit."""
    title = event.get("ticket_title") or ""
    return (
        f"{_person(event)} added {_gate_labels_text(event)} on ticket {event['ticket_id']} "
        f'"{title}" '
        f"in project {project_id}. Its approved commit is `{approved}`. If it is waiting in "
        "your landing stack on that sign-off, check every gate again and continue landing it."
    )


_SNIPPET_CHARS = 140


def _snippet(text: Any) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= _SNIPPET_CHARS else flat[: _SNIPPET_CHARS - 1] + "…"


def _person_who_acted(event: dict[str, Any]) -> str | None:
    """Who made a person's event, as the digest names them; ``None`` for an agent's."""
    if event.get("session_id") is not None or event.get("agent_id") is not None:
        return None
    user_id = event.get("user_id")
    owner = event.get("project_owner")
    return "the owner" if not user_id or user_id == owner else str(user_id)


def _digest_part(event: dict[str, Any]) -> str:
    part = _digest_action(event)
    who = _person_who_acted(event)
    # A person's edit can need a follow-up, so it never reads as agent chatter.
    return f"{part} by {who}" if who and event["kind"] != "comment" else part


def _digest_action(event: dict[str, Any]) -> str:
    kind, payload = event["kind"], event["payload"]
    if kind == "comment" and event.get("session_id") is None and event.get("agent_id") is None:
        return "person's comment, answered by its worker"
    if kind == "comment":
        return "agent note"
    if kind == "execution":
        return "execution note"
    if kind == "output":
        return "output"
    if kind == "created":
        return "created"
    changes = payload.get("changes")
    if isinstance(changes, dict):
        return "edited " + "/".join(sorted(changes)) if changes else "edited"
    if "related_ticket_id" in payload:
        return "related ticket " + ("linked" if payload.get("action") == "attach" else "unlinked")
    if "session_id" in payload:
        return "session " + str(payload.get("action", "linked"))
    return kind


def _digest_detail(event: dict[str, Any]) -> str | None:
    payload = event["payload"]
    if event["kind"] in ("comment", "execution") and payload.get("text"):
        return _snippet(payload["text"])
    if event["kind"] == "output" and payload.get("url"):
        return f"{payload.get('type', 'link')} {payload['url']}"
    return None


def ticket_digest_lines(events: list[dict[str, Any]]) -> list[str]:
    """One line per ticket: what changed, with counts, plus its latest note or output."""
    by_ticket: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        by_ticket.setdefault(event["ticket_id"], []).append(event)
    lines = []
    for ticket_id, ticket_events in by_ticket.items():
        counts: dict[str, int] = {}
        for event in ticket_events:
            part = _digest_part(event)
            counts[part] = counts.get(part, 0) + 1
        summary = ", ".join(
            f"{part} ×{count}" if count > 1 else part for part, count in counts.items()
        )
        title = ticket_events[-1].get("ticket_title") or ""
        latest = next(
            (detail for event in reversed(ticket_events) if (detail := _digest_detail(event))),
            None,
        )
        lines.append(
            f'- {ticket_id} "{_snippet(title)}": {summary}'
            + (f" — latest: {latest}" if latest else "")
        )
    return lines


def ticket_batch_message(
    project_id: str, events: list[dict[str, Any]], *, worker_reply_seconds: float | None = None
) -> str:
    """One orchestrator turn: urgent events in full, then a digest of the batched rest."""
    urgent = [event for event in events if event.get("urgent", True)]
    batched = [event for event in events if not event.get("urgent", True)]
    # A worker that posted its own final update in this batch needs no reminder.
    finalized = {
        event["ticket_id"]
        for event in events
        if event["kind"] in ("comment", "execution") and event["payload"].get("final") is True
    }
    sections = [
        _event_section(event, finalized=finalized, worker_reply_seconds=worker_reply_seconds)
        for event in urgent
    ]
    if len(sections) == 1 and not batched:
        return (
            f"Automatic ticket update for project {project_id}. "
            "Use the orchestrator skill to handle it.\n\n" + sections[0]
        )
    if batched:
        plural = "" if len(batched) == 1 else "s"
        by_people = any(
            _person_who_acted(event) and event["kind"] != "comment" for event in batched
        )
        sections.append(
            (
                f"Digest of {len(batched)} update{plural}, including edits people made "
                '(marked "by …"; check whether any needs you to act). Unmarked lines are '
                "agent notes, outputs and edits. Read a ticket only if a line needs action:\n"
                if by_people
                else f"Digest of {len(batched)} background update{plural} (agent notes, "
                "outputs and edits). Read a ticket only if a line needs action:\n"
            )
            + "\n".join(ticket_digest_lines(batched))
        )
    header = (
        f"Automatic ticket update for project {project_id}. "
        "Use the orchestrator skill to handle it."
        if urgent
        else f"Ticket update digest for project {project_id}. "
        "Nothing here asked to wake you; act only where the orchestrator skill says to."
    )
    return header + "\n\n" + "\n\n".join(sections)
