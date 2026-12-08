"""When a Slack link's watcher counts as quiet, and how its last call is kept."""

from __future__ import annotations

import uuid

import pytest

from omnigent.server.slack_watcher_health import watcher_health
from omnigent.stores.project_slack_relay_store import OutboxItem
from omnigent.stores.project_slack_store import (
    WATCHER_QUIET_CARD_KEY,
    WATCHER_SEEN_KEY,
    ProjectSlackStore,
    SlackBinding,
)

NOW = 1_800_000_000
HALF_HOUR = 30 * 60


def _link(seen: int | None, state: str = "active") -> SlackBinding:
    destination = {} if seen is None else {WATCHER_SEEN_KEY: seen}
    return SlackBinding(
        id="b" * 32,
        project_id="p" * 32,
        slack_team_id="T01",
        channel_id="C0001",
        channel_name="eng",
        state=state,
        destination=destination,
        owner_user_id="owner@example.com",
    )


def _item(state: str, queued: int) -> OutboxItem:
    return OutboxItem(
        id=uuid.uuid4().hex,
        thread_ts="top",
        state=state,
        attempts=0,
        slack_ts=None,
        last_error=None,
        created_at=queued,
        updated_at=queued,
    )


@pytest.mark.parametrize(
    ("seen", "items", "state", "checking_in"),
    [
        pytest.param(None, [], "active", True, id="nothing-waits"),
        pytest.param(None, [("pending", NOW - 60)], "active", True, id="just-queued"),
        pytest.param(NOW - 120, [("pending", NOW - 3600)], "active", True, id="called-lately"),
        pytest.param(NOW - 3600, [("claimed", NOW - 3600)], "active", False, id="both-old"),
        pytest.param(None, [("pending", NOW - 3600)], "active", False, id="never-called"),
        # Failed items are done with the watcher; a paused link has no watcher to wait on.
        pytest.param(NOW - 3600, [("failed", NOW - 3600)], "active", True, id="only-failed"),
        pytest.param(NOW - 3600, [("pending", NOW - 3600)], "disabled", True, id="paused"),
    ],
)
def test_a_watcher_is_quiet_only_when_items_and_its_last_call_are_both_old(
    seen, items, state, checking_in
):
    health = watcher_health(
        _link(seen, state),
        [_item(item_state, queued) for item_state, queued in items],
        now=NOW,
        quiet_after=HALF_HOUR,
    )
    assert health.checking_in is checking_in
    assert (health.note() is None) is checking_in


def test_a_watchers_calls_are_kept_throttled_and_survive_a_resave_but_not_a_persons_edit(
    db_uri: str,
):
    store = ProjectSlackStore(db_uri)
    project_id = uuid.uuid4().hex

    def claim(destination: dict, channel: str = "C0001") -> SlackBinding:
        return store.claim(
            project_id,
            slack_team_id="T01",
            channel_id=channel,
            channel_name="eng",
            destination=destination,
            owner_user_id="owner@example.com",
            actor_user_id="owner@example.com",
        )

    link = claim({})
    assert store.note_watcher_call(link, NOW) is None
    # A second call within the minute writes nothing.
    store.note_watcher_call(store.get(project_id), NOW + 30)
    assert store.get(project_id).destination[WATCHER_SEEN_KEY] == NOW
    assert store.set_watcher_quiet_card(link.id, "card-1", seen_at=NOW) is True
    # A card recorded against an older call is refused: the watcher came back since.
    assert store.set_watcher_quiet_card(link.id, "card-2", seen_at=NOW - 1) is False

    # A person can't plant the server's keys, and re-saving the same channel keeps them.
    resaved = claim({"model": "m", WATCHER_SEEN_KEY: 1, WATCHER_QUIET_CARD_KEY: "forged"})
    assert resaved.destination[WATCHER_SEEN_KEY] == NOW
    assert resaved.destination[WATCHER_QUIET_CARD_KEY] == "card-1"
    # The next call clears the card and reports it so it can be resolved.
    assert store.note_watcher_call(resaved, NOW + 30) == "card-1"
    assert WATCHER_QUIET_CARD_KEY not in store.get(project_id).destination
    # A new channel gets a new watcher, with nothing carried over.
    moved = claim({}, channel="C0002")
    assert WATCHER_SEEN_KEY not in moved.destination
