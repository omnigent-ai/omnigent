"""A safety net for tickets people file that nobody picks up.

A ticket is untriaged while it sits in its project's first stage with no
``assignee``, no open ``needs-human`` ask and no ``waiting`` wake-up still to come
(see :meth:`omnigent.stores.project_ticket_store.ProjectTicketStore.untriaged`).
Only tickets a person filed count, in projects that have a router (their Lead): an
agent that files a ticket triages it itself. The first stage fires no wake-ups, so
a parked ticket counts as untriaged again from its ``waiting`` time.

Two steps, each a server setting in seconds, where 0 turns the step off:

- ``OMNIGENT_TICKET_TRIAGE_WAKE_SECONDS`` (default 5 minutes): the reliability
  loop wakes the router once per ticket, naming every such ticket in one turn
  (see :mod:`omnigent.server.project_reliability`). The loop saves which tickets
  it woke the router for, so a restart doesn't repeat it.
- ``OMNIGENT_TICKET_TRIAGE_INBOX_SECONDS`` (default 15 minutes): each such ticket
  shows in the project owner's Inbox as "Needs triage" (reason ``triage`` in
  ``GET /v1/inbox/ticket-requests``). It is read from the board on every request,
  so it clears once the ticket gets an assignee, a ``waiting`` wake-up or an ask,
  or leaves the first stage, and it needs no state to survive a restart.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Sequence
from typing import Any

_logger = logging.getLogger(__name__)

WAKE_SECONDS_ENV = "OMNIGENT_TICKET_TRIAGE_WAKE_SECONDS"
DEFAULT_WAKE_SECONDS = 300.0
INBOX_SECONDS_ENV = "OMNIGENT_TICKET_TRIAGE_INBOX_SECONDS"
DEFAULT_INBOX_SECONDS = 900.0
# The router's turn names at most this many tickets and counts the rest.
WAKE_NAMES_MAX = 10


def _seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        _logger.warning("Ignoring invalid %s=%r", name, raw)
        return default


def wake_seconds() -> float:
    """How long a person's ticket waits untriaged before the router is woken; 0 is off."""
    return _seconds(WAKE_SECONDS_ENV, DEFAULT_WAKE_SECONDS)


def inbox_seconds() -> float:
    """How long it waits before it shows in the owner's Inbox; 0 is off."""
    return _seconds(INBOX_SECONDS_ENV, DEFAULT_INBOX_SECONDS)


def inbox_cutoff(now: float | None = None) -> int | None:
    """Tickets untriaged since this epoch second or earlier are Inbox items; ``None`` when off."""
    seconds = inbox_seconds()
    if seconds <= 0:
        return None
    return int((time.time() if now is None else now) - seconds)


def _minutes(seconds: float) -> int:
    return max(1, int(seconds // 60))


def wake_message(
    prefix: str, tickets: Sequence[dict[str, Any]], stage_name: str, now: float
) -> str:
    """The router's turn naming the tickets still untriaged in *stage_name*."""
    count = len(tickets)
    lines = []
    for ticket in tickets[:WAKE_NAMES_MAX]:
        keys = {label.get("key") for label in ticket.get("labels") or []}
        missing = "no assignee" + ("" if "kind" in keys else " and no kind")
        created_at = ticket.get("created_at")
        filed = _minutes(now - (now if created_at is None else int(created_at)))
        title = (ticket.get("title") or "")[:80]
        lines.append(f'- "{title}" (`{ticket["id"]}`), filed {filed} min ago: {missing}')
    if count > WAKE_NAMES_MAX:
        lines.append(f"- and {count - WAKE_NAMES_MAX} more")
    inbox = inbox_seconds()
    owner = (
        f" After {_minutes(inbox)} min untriaged, a ticket shows in the owner's Inbox as "
        "Needs triage."
        if inbox > 0
        else ""
    )
    noun = "ticket a person filed is" if count == 1 else "tickets people filed are"
    return (
        f"[{prefix}] {count} {noun} still untriaged in {stage_name}, with no assignee:\n"
        + "\n".join(lines)
        + "\nTriage each now: set `kind` and `assignee` and open that role's session, or "
        "move it on. To park one on purpose, label it `waiting` = `<ISO-8601 time with "
        "offset> <what to do then>`; you hear about it again after that time." + owner
    )
