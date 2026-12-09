"""Notice when a Slack link's channel watcher stops calling in while posts wait.

The watcher runs on the automation service with the owner's own Databricks login. When it
can't use that login, each run stops before calling the factory and says so only inside
its own session. The link then looks ``active`` while nothing goes out. This module flags
such a link in the outbox status and Sources, and puts one card in the owner's Inbox per
quiet spell. The watcher's next call clears both.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from omnigent.stores.project_slack_relay_store import OutboxItem
from omnigent.stores.project_slack_store import (
    WATCHER_QUIET_CARD_KEY,
    WATCHER_SEEN_KEY,
    SlackBinding,
)

_logger = logging.getLogger(__name__)

QUIET_AFTER_ENV = "OMNIGENT_SLACK_WATCHER_QUIET_S"
# A working watcher calls every ten minutes or sooner, so half an hour is three missed runs.
DEFAULT_QUIET_AFTER_S = 30 * 60
_MIN_QUIET_AFTER_S = 30
# Items the watcher still has to post; failed and cancelled ones need no watcher.
_WAITING_STATES = frozenset({"pending", "claimed", "uncertain"})
RELOGIN_COMMAND = "databricks auth login --profile oss"


def quiet_after_s() -> int:
    """How long a link may wait on its watcher before it counts as quiet."""
    raw = os.environ.get(QUIET_AFTER_ENV, "")
    try:
        value = int(raw) if raw else DEFAULT_QUIET_AFTER_S
    except ValueError:
        value = DEFAULT_QUIET_AFTER_S
    return max(_MIN_QUIET_AFTER_S, value)


@dataclass(frozen=True)
class WatcherHealth:
    """Whether a link's watcher is calling in, for items that wait on it.

    :param checking_in: False when items have waited ``quiet_after_s()`` with no call.
    :param last_call_at: The watcher's last relay call, in Unix seconds, if recorded.
    :param waiting: How many posts and replies wait for it.
    :param waiting_since: When the oldest of them was queued.
    """

    checking_in: bool
    last_call_at: int | None
    waiting: int
    waiting_since: int | None

    def note(self) -> str | None:
        """What a person reads when the watcher is quiet."""
        if self.checking_in:
            return None
        since = (
            f"since {_clock(self.last_call_at)} UTC"
            if self.last_call_at is not None
            else "since this server started tracking it"
        )
        items = (
            "1 post or reply waits"
            if self.waiting == 1
            else f"{self.waiting} posts or replies wait"
        )
        return (
            f"The channel watcher hasn't checked in {since}, and {items} for it. It runs with "
            "the owner's Databricks login, so the usual fix is to run "
            f"`{RELOGIN_COMMAND}` where the watcher runs. It picks up again on its next run."
        )

    def as_json(self) -> dict[str, Any]:
        return {
            "checking_in": self.checking_in,
            "last_call_at": self.last_call_at,
            "waiting": self.waiting,
            "waiting_since": self.waiting_since,
            "note": self.note(),
        }


def _clock(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M")


def last_call_at(binding: SlackBinding) -> int | None:
    seen = binding.destination.get(WATCHER_SEEN_KEY)
    return seen if isinstance(seen, int) and not isinstance(seen, bool) else None


def watcher_health(
    binding: SlackBinding,
    items: Iterable[OutboxItem],
    *,
    now: float,
    quiet_after: int | None = None,
) -> WatcherHealth:
    """Whether *binding*'s watcher is calling in for the *items* that wait on it.

    It's quiet when the oldest waiting item and the last call are both at least
    *quiet_after* old, or there's no recorded call.
    """
    threshold = quiet_after_s() if quiet_after is None else quiet_after
    waiting = [item for item in items if item.state in _WAITING_STATES]
    seen = last_call_at(binding)
    if not waiting or binding.state != "active":
        return WatcherHealth(True, seen, len(waiting), None)
    oldest = min(item.created_at for item in waiting)
    quiet = now - oldest >= threshold and (seen is None or now - seen >= threshold)
    return WatcherHealth(not quiet, seen, len(waiting), oldest)


class WatcherHealthLoop:
    """Puts one owner Inbox card per quiet spell of each active link's watcher."""

    def __init__(
        self, app: Any, *, projects: Any, conversations: Any, interval_s: float | None = None
    ) -> None:
        self.app = app
        self.projects = projects
        self.conversations = conversations
        self.interval_s = interval_s if interval_s is not None else max(30.0, quiet_after_s() / 6)
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        async def run() -> None:
            while True:
                await asyncio.sleep(self.interval_s)
                try:
                    await self.check_all()
                except Exception:
                    _logger.exception("Slack watcher check failed")

        self._task = asyncio.create_task(run(), name="slack-watcher-health")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def check_all(self, now: float | None = None) -> list[str]:
        """Card each newly quiet link's owner once.

        :returns: The links whose owner was carded this pass.
        """
        slack_store = getattr(self.app.state, "project_slack_store", None)
        relay_store = getattr(self.app.state, "project_slack_relay_store", None)
        if slack_store is None or relay_store is None:
            return []
        moment = time.time() if now is None else now
        carded = []
        for binding in await asyncio.to_thread(slack_store.active):
            if binding.destination.get(WATCHER_QUIET_CARD_KEY):
                continue
            items = await asyncio.to_thread(relay_store.unsent, binding.id)
            health = watcher_health(binding, items, now=moment)
            if health.checking_in:
                continue
            card = await self._tell_owner(binding, health)
            if card is not None and await asyncio.to_thread(
                slack_store.set_watcher_quiet_card,
                binding.id,
                card,
                seen_at=health.last_call_at,
            ):
                carded.append(binding.id)
        return carded

    async def _tell_owner(self, binding: SlackBinding, health: WatcherHealth) -> str | None:
        """Post the owner's card, or find the one already posted; ``None`` if there's no Inbox."""
        from omnigent.errors import OmnigentError
        from omnigent.server.inbox_dedupe import DedupeInputs, normalize_topic, server_card_key
        from omnigent.stores.inbox_item_store import DuplicateInboxItemError, NewInboxItem

        state = self.app.state
        inbox = getattr(state, "inbox_item_store", None)
        projects, conversations = self.projects, self.conversations
        enabled = getattr(state, "inbox_items_enabled_for", None)
        owner = binding.owner_user_id
        if inbox is None or projects is None or conversations is None:
            return None
        if enabled is not None and not enabled(owner):
            return None
        project = await asyncio.to_thread(projects.get, binding.project_id, user_id=owner)
        lead = (
            await asyncio.to_thread(conversations.get_conversation, project.main_session_id)
            if project is not None and project.main_session_id
            else None
        )
        if project is None or lead is None or lead.agent_id is None:
            _logger.warning("No Lead session to card the owner about link %s", binding.id)
            return None
        channel = f"#{binding.channel_name}" if binding.channel_name else binding.channel_id
        inputs = DedupeInputs(
            kind="info",
            primary_link=None,
            topic=normalize_topic(
                f"slack watcher quiet {binding.id} {health.last_call_at or 'never'}"
            ),
        )
        key = server_card_key(inputs)
        item = NewInboxItem(
            user_id=owner,
            source_session_id=lead.id,
            agent_id=lead.agent_id,
            kind="info",
            title=f"{project.name}'s Slack watcher for {channel} has stopped checking in",
            body_md=(
                f"{health.note()}\n\nUntil then, nothing queued for {channel} goes out. "
                "This card clears itself once the watcher calls in again."
            ),
            links=[],
            actions=[],
            media=[],
            primary_link=None,
            topic=inputs.topic,
            dedupe_key=key,
        )
        try:
            return (await asyncio.to_thread(inbox.create, item)).id
        except DuplicateInboxItemError:
            existing = await asyncio.to_thread(inbox.get_by_dedupe_key, owner, key)
            return existing.id if existing is not None else None
        except OmnigentError:
            _logger.info("Quiet-watcher card for link %s not posted", binding.id, exc_info=True)
            return None


async def resolve_quiet_card(app: Any, owner_user_id: str, card_id: str) -> None:
    """Mark the owner's quiet-watcher card done, now that the watcher called in; best effort."""
    inbox = getattr(app.state, "inbox_item_store", None)
    if inbox is None:
        return
    try:
        await asyncio.to_thread(
            lambda: inbox.update(
                card_id,
                owner_user_id,
                status="done",
                resolution="already_done",
                now=int(time.time()),
            )
        )
    except Exception:
        _logger.info("Quiet-watcher card %s not resolved", card_id, exc_info=True)
