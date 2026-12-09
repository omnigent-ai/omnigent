"""The owner's Inbox card for a mandate change an agent proposed.

A proposal waits for the owner or a product approver, so the owner gets one card per
proposal that links straight to it. Accepting or dismissing the proposal marks the card
done. Both steps are best effort: a missing Inbox or a failed write never fails the
proposal itself.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any
from urllib.parse import quote

from omnigent.entities.project import MandateProposal, Project
from omnigent.server.auth import RESERVED_USER_LOCAL

_logger = logging.getLogger(__name__)
# Enough of the proposed text to tell proposals apart in the Inbox.
_EXCERPT_CHARS = 280


def mandate_review_path(project_id: str) -> str:
    """The app path that opens the project's pending mandate proposals for review."""
    return f"/projects/{quote(project_id, safe='')}?tab=rules&section=mandate&review=1"


def _card_key(proposal_id: str) -> tuple[str, str]:
    """The topic and duplicate key of a proposal's card, so its resolution can find it."""
    from omnigent.server.inbox_dedupe import DedupeInputs, dedupe_key, normalize_topic

    inputs = DedupeInputs(
        kind="followup",
        primary_link=None,
        topic=normalize_topic(f"mandate proposal {proposal_id}"),
    )
    return inputs.topic, dedupe_key(inputs)


def _excerpt(text: str) -> str:
    """The proposal's text as a one-line quote, headings as plain words; cut near the limit."""
    lines = (line.strip().lstrip("#").strip() for line in text.splitlines())
    flat = " · ".join(" ".join(line.split()) for line in lines if line)
    if len(flat) > _EXCERPT_CHARS:
        flat = flat[:_EXCERPT_CHARS].rsplit(" ", 1)[0] + "…"
    return f"> {flat}"


async def post_proposal_card(
    app_state: Any,
    project: Project,
    proposal: MandateProposal,
    *,
    proposer: str | None,
    source_session_id: str | None,
    conversation_store: Any,
) -> None:
    """Put a card in the owner's Inbox for *proposal*.

    :param app_state: The app's state, holding the Inbox store.
    :param project: The project after the proposal was queued.
    :param proposal: The queued proposal.
    :param proposer: Who proposed it, e.g. "Your Lead"; ``None`` when a person did.
    :param source_session_id: The proposing session, or ``None`` to credit the Lead's.
    :param conversation_store: Looks up the crediting session's agent.
    """
    from omnigent.errors import OmnigentError
    from omnigent.stores.inbox_item_store import DuplicateInboxItemError, NewInboxItem

    inbox = getattr(app_state, "inbox_item_store", None)
    enabled = getattr(app_state, "inbox_items_enabled_for", None)
    # A server without sign-in keeps its projects under the local user.
    owner = project.user_id or RESERVED_USER_LOCAL
    if inbox is None or conversation_store is None:
        return
    if enabled is not None and not enabled(owner):
        return
    session_id = source_session_id or project.main_session_id
    session = (
        await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if session_id
        else None
    )
    if session is None or session.agent_id is None:
        _logger.info("No session to credit the mandate proposal card in %s", project.id)
        return
    topic, key = _card_key(proposal.id)
    item = NewInboxItem(
        user_id=owner,
        source_session_id=session.id,
        agent_id=session.agent_id,
        kind="followup",
        title=(
            f"{proposer} proposed a change to {project.name}'s mandate"
            if proposer
            else f"A change to {project.name}'s mandate is waiting for you"
        ),
        body_md=(
            f"{_excerpt(proposal.text)}\n\n"
            "Nothing changes until you accept it. "
            f"[Review the proposal]({mandate_review_path(project.id)})\n\n"
            "This card goes away once the proposal is accepted or dismissed. "
            "Hiding it leaves the proposal waiting."
        ),
        links=[],
        actions=[],
        media=[],
        primary_link=None,
        topic=topic,
        dedupe_key=key,
    )
    try:
        await asyncio.to_thread(inbox.create, item)
    except (DuplicateInboxItemError, OmnigentError):
        _logger.info("Mandate proposal card for %s not posted", proposal.id, exc_info=True)


async def resolve_proposal_card(
    app_state: Any, owner_user_id: str | None, proposal_id: str
) -> None:
    """Mark the owner's card for *proposal_id* done, now that it was accepted or dismissed."""
    inbox = getattr(app_state, "inbox_item_store", None)
    if inbox is None:
        return
    owner = owner_user_id or RESERVED_USER_LOCAL
    _topic, key = _card_key(proposal_id)
    try:
        card = await asyncio.to_thread(inbox.get_by_dedupe_key, owner, key)
        if card is None or card.status in ("done", "dismissed"):
            return
        await asyncio.to_thread(
            lambda: inbox.update(
                card.id,
                owner,
                status="done",
                resolution="already_done",
                now=int(time.time()),
            )
        )
    except Exception:
        _logger.info("Mandate proposal card for %s not resolved", proposal_id, exc_info=True)
