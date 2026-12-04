"""Project Slack links: one channel per project and one project per channel."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from omnigent.errors import OmnigentError
from omnigent.stores.project_slack_store import ChannelTakenError, ProjectSlackStore


def _claim(
    store: ProjectSlackStore, project_id: str, channel_id: str = "C0001", team: str = "T01"
):
    return store.claim(
        project_id,
        slack_team_id=team,
        channel_id=channel_id,
        channel_name="eng",
        destination={},
        owner_user_id="owner@example.com",
        actor_user_id="owner@example.com",
    )


def test_claim_is_unique_on_channel_and_project(db_uri: str) -> None:
    store = ProjectSlackStore(db_uri)
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    binding = _claim(store, first)
    assert binding.state == "claimed"
    with pytest.raises(ChannelTakenError) as taken:
        _claim(store, second)
    assert taken.value.project_id == first
    # Channel IDs are unique across Slack, so naming another workspace doesn't help.
    with pytest.raises(ChannelTakenError):
        _claim(store, second, team="T02")
    # A link without a workspace ID still claims the channel; the watcher fills it in.
    third = store.claim(
        uuid.uuid4().hex,
        slack_team_id=None,
        channel_id="C0009",
        channel_name=None,
        destination={},
        owner_user_id="owner@example.com",
        actor_user_id="owner@example.com",
    )
    assert third.slack_team_id is None
    store.learn_team_id(third.id, "T09")
    store.learn_team_id(third.id, "T99")  # only the first report counts
    assert store.get(third.project_id).slack_team_id == "T09"


def test_relink_moves_the_one_binding_and_resets_state(db_uri: str) -> None:
    store = ProjectSlackStore(db_uri)
    project = uuid.uuid4().hex
    original = _claim(store, project)
    store.set_state(project, "active", actor_user_id="owner@example.com", automation_id="a-1")
    moved = _claim(store, project, channel_id="C0002")
    assert moved.id == original.id
    assert moved.state == "claimed"
    assert store.holder_of("C0001") is None
    assert store.holder_of("C0002") == project


def test_disable_keeps_the_claim_and_release_frees_it(db_uri: str) -> None:
    store = ProjectSlackStore(db_uri)
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    _claim(store, first)
    store.set_state(first, "disabled", actor_user_id="owner@example.com")
    with pytest.raises(ChannelTakenError):
        _claim(store, second)
    assert store.release(first, actor_user_id="owner@example.com") is not None
    assert store.get(first) is None
    assert _claim(store, second).project_id == second
    actions = [entry.action for entry in store.audit(first)]
    assert {"linked", "disabled", "unlinked"} <= set(actions)


def test_set_state_without_link_is_not_found(db_uri: str) -> None:
    with pytest.raises(OmnigentError):
        ProjectSlackStore(db_uri).set_state(uuid.uuid4().hex, "active", actor_user_id=None)


def test_bot_identity_survives_settings_retry_but_not_a_channel_change(db_uri: str) -> None:
    store = ProjectSlackStore(db_uri)
    project = uuid.uuid4().hex
    binding = _claim(store, project)
    store.set_state(project, "active", actor_user_id=None)
    arguments = {"channel_id": "C0001", "slack_team_id": "T01", "bot_user_id": "U0BOT"}
    assert store.pin_bot_identity(binding.id, **arguments).bot_user_id == "U0BOT"
    assert ProjectSlackStore(db_uri).get(project).bot_user_id == "U0BOT"
    assert _claim(store, project).bot_user_id == "U0BOT"
    for change in ({"slack_team_id": "T02"}, {"bot_user_id": "U0OTHER"}, {"channel_id": "C0009"}):
        with pytest.raises(OmnigentError):
            store.pin_bot_identity(binding.id, **{**arguments, **change})
    assert _claim(store, project, team="T02").bot_user_id is None
    assert _claim(store, project, channel_id="C0002").bot_user_id is None


def test_concurrent_bot_identities_cannot_replace_each_other(db_uri: str) -> None:
    store = ProjectSlackStore(db_uri)
    binding = _claim(store, uuid.uuid4().hex)
    store.set_state(binding.project_id, "active", actor_user_id=None)

    def pin(bot: str) -> str | None:
        try:
            return store.pin_bot_identity(
                binding.id,
                channel_id="C0001",
                slack_team_id="T01",
                bot_user_id=bot,
            ).bot_user_id
        except OmnigentError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(pin, ["U0FIRST", "U0SECOND"]))
    accepted = [value for value in outcomes if value is not None]
    assert len(accepted) == 1
    assert store.get(binding.project_id).bot_user_id == accepted[0]
