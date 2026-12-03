"""Independent review: route a ticket in Review between its worker and the Reviewer persona.

The review stage is the project's own (see
:func:`omnigent.entities.project_ticket.review_stage_id`), whatever its ID or name.
Traffic goes through server-delivered ticket turns, never agent-to-agent messages.
Approval is bound to one commit: only a reviewer persona's session may set ``approved``
(the persona named Reviewer, or those the owner lists; see
:mod:`omnigent.server.reviewer_identities`), and a new head from anyone else clears it
until the approved commit has landed. A ticket with commits in other repositories
approves each of those under its own key, such as ``approved-docs``, so reporting one
of them doesn't replace ``approved``.
"""

from __future__ import annotations

import re
import time
from collections import deque
from collections.abc import Iterable
from typing import Any

from omnigent.entities.project import PROJECT_IDENTITY_LABEL_KEY
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.github_pr_intake import OWNER_OK_LABEL, is_outside_requester
from omnigent.server.persona_mentions import Mention
from omnigent.server.product_approval import KIND_LABEL, KINDS, PRODUCT_OK_LABEL, ticket_kind
from omnigent.server.reviewer_identities import approving_persona_ids

REVIEWER_NAME = "Reviewer"
APPROVED_LABEL = "approved"
# Approves a commit in a repository other than the ticket's main one, e.g. ``approved-docs``.
REPOSITORY_APPROVAL_PREFIX = f"{APPROVED_LABEL}-"
RISK_LABEL = "risk"
# Rounds after which the Reviewer is reminded to escalate instead of iterating.
ESCALATE_AFTER_ROUNDS = 3
# Routed turns per ticket per window, so a confused pair can't loop unbounded.
ROUTE_LIMIT = 30
ROUTE_WINDOW_SECONDS = 3600.0
_SHA = re.compile(r"(?<![0-9a-fA-F])[0-9a-f]{40}(?![0-9a-fA-F])")
_EXCERPT_CHARS = 3000


def find_reviewer(personas: Iterable[Mention]) -> Mention | None:
    """The project's Reviewer identity, matched by name."""
    return next(
        (persona for persona in personas if persona.name.casefold() == REVIEWER_NAME.casefold()),
        None,
    )


def approving_reviewer_ids(config: dict[str, Any] | None, personas: Iterable[Mention]) -> set[str]:
    """The personas whose sessions may approve: the owner's list, else the Reviewer."""
    personas = list(personas)
    reviewer = find_reviewer(personas)
    return approving_persona_ids(config, personas, {reviewer.id} if reviewer else set())


def label_value(labels: Iterable[dict[str, Any]] | None, key: str) -> str | None:
    for label in labels or ():
        if label.get("key") == key:
            value = label.get("value")
            return value if isinstance(value, str) else ""
    return None


def is_approval_label(key: Any) -> bool:
    """Whether *key* is ``approved`` or another repository's, such as ``approved-docs``."""
    return key == APPROVED_LABEL or (
        isinstance(key, str)
        and key.startswith(REPOSITORY_APPROVAL_PREFIX)
        and len(key) > len(REPOSITORY_APPROVAL_PREFIX)
    )


def approval_keys(*label_lists: Iterable[dict[str, Any]] | None) -> list[str]:
    """The approval label keys in any of *label_lists*, sorted."""
    return sorted(
        {
            label["key"]
            for labels in label_lists
            for label in labels or ()
            if is_approval_label(label.get("key"))
        }
    )


def other_repository_approvals(labels: Iterable[dict[str, Any]] | None) -> set[str]:
    """The commits the ticket approves in other repositories, from ``approved-<repo>`` labels."""
    return {
        value
        for label in labels or ()
        if label.get("key") != APPROVED_LABEL
        and is_approval_label(label.get("key"))
        and isinstance(value := label.get("value"), str)
        and _SHA.fullmatch(value)
    }


def is_reviewer_session(conversation: Any, reviewer: Mention | None) -> bool:
    """Whether a session works for the Reviewer persona (by its server-owned label)."""
    if reviewer is None:
        return False
    return is_approver_session(conversation, {reviewer.id})


def is_approver_session(conversation: Any, approver_ids: set[str]) -> bool:
    """Whether a session works for one of *approver_ids* (by its server-owned label)."""
    if conversation is None:
        return False
    return (getattr(conversation, "labels", None) or {}).get(
        PROJECT_IDENTITY_LABEL_KEY
    ) in approver_ids


def check_approval_change(
    before: str | None,
    after: str | None,
    *,
    author_session_id: str | None,
    author_is_reviewer: bool,
) -> None:
    """Refuse setting or changing ``approved`` from anyone but a reviewer persona or the owner.

    :param author_is_reviewer: Whether the session works for a persona that may approve,
        see :func:`approving_reviewer_ids`.
    :raises OmnigentError: ``FORBIDDEN`` for another session, ``INVALID_INPUT``
        unless the value is a full 40-character lowercase commit SHA.
    """
    if after is None or after == before:
        return
    if author_session_id is not None and not author_is_reviewer:
        raise OmnigentError(
            "Only a Reviewer persona's session can approve a change: the persona named "
            "Reviewer, or those the project owner lists under Reviewers in project settings",
            code=ErrorCode.FORBIDDEN,
        )
    if not _SHA.fullmatch(after):
        raise OmnigentError(
            "approved must be the full 40-character lowercase commit SHA",
            code=ErrorCode.INVALID_INPUT,
        )


def superseding_sha(
    text: str | None, approved: str | None, other_approvals: Iterable[str] = ()
) -> str | None:
    """The branch head a worker's text reports, when it differs from the approved SHA.

    The first full SHA is the head; later ones are usually the base or history,
    and restating the approved SHA keeps the approval. So does naming a commit the
    ticket approves in another repository (*other_approvals*), such as landing it.
    The server can't tell an unapproved commit's repository, so any other SHA counts.
    Landing still checks the tip.
    """
    if not text or not approved:
        return None
    match = _SHA.search(text)
    if match is None or match.group(0) == approved or match.group(0) in set(other_approvals):
        return None
    return match.group(0)


def approval_can_be_superseded(
    stage_id: str | None, stage_ids: list[str], review_stage: str | None
) -> bool:
    """Whether a ticket at *stage_id* is still before landing, so a new head clears ``approved``.

    That is the review stage *review_stage* or any earlier one; without a review stage, any
    stage before the last two (landed and complete). An approval that has landed is a
    record, never superseded.
    """
    if stage_id is None or stage_id not in stage_ids:
        return False
    position = stage_ids.index(stage_id)
    if review_stage is not None and review_stage in stage_ids:
        return position <= stage_ids.index(review_stage)
    return position < len(stage_ids) - 2


class RouteLimiter:
    """Sliding-window cap on routed review turns per ticket."""

    def __init__(self, limit: int = ROUTE_LIMIT, window: float = ROUTE_WINDOW_SECONDS) -> None:
        self.limit = limit
        self.window = window
        self._turns: dict[str, deque[float]] = {}

    def allow(self, ticket_id: str) -> bool:
        now = time.monotonic()
        turns = self._turns.setdefault(ticket_id, deque())
        while turns and now - turns[0] >= self.window:
            turns.popleft()
        if len(turns) >= self.limit:
            return False
        turns.append(now)
        return True


def _quote(text: str) -> str:
    excerpt = text if len(text) <= _EXCERPT_CHARS else text[:_EXCERPT_CHARS] + "…"
    return "\n".join(f"> {line}" for line in excerpt.splitlines() or [""])


_ROUTING_NOTE = (
    "Your ticket comments on it are delivered to the other side automatically while it is "
    "in Review; reply with sys_ticket_comment and don't use sys_session_message."
)


def reviewer_handoff_message(
    ticket: dict[str, Any], move_comment: str | None, worker_session_id: str | None
) -> str:
    """The Reviewer's turn when a ticket enters Review."""
    worker = f"session `{worker_session_id}`" if worker_session_id else "the project owner"
    handoff = _quote(move_comment) if move_comment else "> (no handoff comment)"
    description = _quote(ticket.get("description") or "")
    requester = ticket.get("requested_by")
    outside = (
        f"This change comes from an outside pull request by `{requester}`. Read the whole diff "
        "from its merge base, including CI, git-hook, build and script changes, before anyone "
        "runs it; say in your findings when it is safe to run. It lands only after your "
        f"approval plus the owner's `{OWNER_OK_LABEL}` for the same SHA.\n\n"
        if is_outside_requester(requester)
        else ""
    )
    kind = ticket_kind(ticket.get("labels"))
    kind_note = (
        f"Confirm the ticket's `{KIND_LABEL}` label (now "
        f"{f'`{kind}`' if kind else 'unset'}; one of {', '.join(KINDS)}) and correct it with "
        "sys_ticket_update, keeping other labels: `feature` is net-new capability; `fix`, "
        "`perf` and `ux` (ease of use) are not. A feature requested by someone other than the "
        f"owner (requester `{requester or 'unknown'}`) also needs `{PRODUCT_OK_LABEL}` from a "
        "product approver before it lands.\n\n"
    )
    return (
        f'Review requested on ticket "{ticket["title"]}" (`{ticket["id"]}`) by {worker}.\n\n'
        f"{outside}{kind_note}"
        f"Handoff (branch, SHA, base and tests):\n{handoff}\n\n"
        f"Done-when and context, from the description:\n{description}\n\n"
        "Review it under your persona's rules. Post findings as one ticket comment, each "
        "marked blocking or non-blocking. When nothing blocks, set the label "
        f"`{APPROVED_LABEL}` = the full SHA you reviewed with sys_ticket_update, keeping other "
        f"labels. Approve a commit in a repository other than the ticket's main one as "
        f"`{REPOSITORY_APPROVAL_PREFIX}<repo>` instead, so it doesn't replace that approval. "
        f"Add `{RISK_LABEL}` = <area> for auth or permissions, who can approve or sign "
        "off, deleting user data, the Mandate or review rules, or another major security issue. "
        f"Migrations and performance work alone don't need it. {_ROUTING_NOTE}"
    )


def to_reviewer_message(
    ticket: dict[str, Any], text: str, author_session_id: str | None, rounds: int
) -> str:
    """The Reviewer's turn when the worker replies during Review."""
    escalate = (
        f"\n\nThis is round {rounds} without approval. Per your rules, if you still disagree, "
        "escalate: post one comment with audience human that states the disagreement and your "
        "recommendation, then stop iterating."
        if rounds >= ESCALATE_AFTER_ROUNDS
        else ""
    )
    return (
        f'The worker (session `{author_session_id}`) replied on ticket "{ticket["title"]}" '
        f"(`{ticket['id']}`), in Review:\n\n{_quote(text)}\n\n"
        "Re-review only what changed since your last round, plus anything it affects, and "
        f"approve the new SHA if nothing blocks. {_ROUTING_NOTE}{escalate}"
    )


def to_worker_message(ticket: dict[str, Any], text: str) -> str:
    """A ticket worker's turn when the Reviewer posts during Review."""
    return (
        f'The Reviewer commented on your ticket "{ticket["title"]}" (`{ticket["id"]}`), in '
        f"Review:\n\n{_quote(text)}\n\n"
        "Fix blocking findings, or answer with a reason, and rebase to a fast-forward on the "
        "tip. Then post one ticket comment that starts with the new full SHA and says what "
        f"changed; a new head SHA clears any earlier approval. {_ROUTING_NOTE}"
    )
