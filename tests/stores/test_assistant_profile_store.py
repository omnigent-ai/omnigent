"""The assistant_profiles store: one claim per person, bound once, seen only forward."""

from __future__ import annotations

import secrets
from collections.abc import Callable

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.assistant_profile_store import (
    PROVISIONING_LEASE_S,
    AssistantClaim,
    AssistantProfileStore,
)

_SESSION = "0" * 31 + "1"
_OTHER_SESSION = "0" * 31 + "2"


class _Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


@pytest.fixture
def clock() -> _Clock:
    return _Clock(1_000)


@pytest.fixture
def profiles(db_uri: str, clock: Callable[[], int]) -> AssistantProfileStore:
    return AssistantProfileStore(db_uri, clock=clock)


def test_the_first_claim_creates_the_binding_and_later_claims_wait(
    profiles: AssistantProfileStore,
) -> None:
    assert profiles.claim("alice@example.com") == AssistantClaim(session_id=None, claimed=True)

    assert profiles.claim("alice@example.com") == AssistantClaim(session_id=None, claimed=False)
    profile = profiles.get("alice@example.com")
    assert profile is not None
    assert (profile.session_id, profile.enabled, profile.last_seen_position) == (None, True, 0)


def test_the_bound_session_is_recorded_once_and_later_binds_report_the_winner(
    profiles: AssistantProfileStore,
) -> None:
    profiles.claim("alice@example.com")

    assert profiles.bind("alice@example.com", _SESSION) == _SESSION
    assert profiles.bind("alice@example.com", _OTHER_SESSION) == _SESSION
    assert profiles.claim("alice@example.com") == AssistantClaim(
        session_id=_SESSION, claimed=False
    )


def test_a_claim_still_fresh_is_not_taken_over_but_a_stale_one_is(
    profiles: AssistantProfileStore, clock: _Clock
) -> None:
    profiles.claim("alice@example.com")
    clock.now += PROVISIONING_LEASE_S - 1
    assert profiles.claim("alice@example.com").claimed is False

    clock.now += 2
    assert profiles.claim("alice@example.com").claimed is True


def test_a_released_claim_is_taken_at_once(profiles: AssistantProfileStore) -> None:
    profiles.claim("alice@example.com")

    profiles.release("alice@example.com")

    assert profiles.claim("alice@example.com").claimed is True


def test_creation_time_is_set_once_and_never_reset(
    profiles: AssistantProfileStore, clock: _Clock
) -> None:
    profiles.claim("alice@example.com")
    created = profiles.get("alice@example.com")
    assert created is not None
    clock.now += 10_000

    profiles.claim("alice@example.com")
    profiles.bind("alice@example.com", _SESSION)
    profiles.advance_last_seen("alice@example.com", 4)
    profiles.release("alice@example.com")
    profiles.claim("alice@example.com")

    later = profiles.get("alice@example.com")
    assert later is not None
    assert later.created_at == created.created_at == 1_000


def test_seen_position_only_moves_forward(profiles: AssistantProfileStore) -> None:
    profiles.claim("alice@example.com")

    profiles.advance_last_seen("alice@example.com", 5)
    profiles.advance_last_seen("alice@example.com", 3)
    profiles.advance_last_seen("alice@example.com", 5)
    profiles.advance_last_seen("alice@example.com", 9)

    profile = profiles.get("alice@example.com")
    assert profile is not None
    assert profile.last_seen_position == 9


def test_each_person_has_their_own_binding(profiles: AssistantProfileStore) -> None:
    profiles.claim("alice@example.com")
    profiles.bind("alice@example.com", _SESSION)

    assert profiles.get("bob@example.com") is None
    assert profiles.claim("bob@example.com") == AssistantClaim(session_id=None, claimed=True)
    alice = profiles.get("alice@example.com")
    assert alice is not None and alice.session_id == _SESSION


def test_settings_are_empty_until_written_and_then_round_trip(
    profiles: AssistantProfileStore,
) -> None:
    assert profiles.get_settings("alice@example.com") == {}

    written = profiles.update_settings(
        "alice@example.com",
        lambda settings: {**settings, "flags": [{"id": "flagged:project:p1"}]},
    )

    assert written == {"flags": [{"id": "flagged:project:p1"}]}
    assert profiles.get_settings("alice@example.com") == written


def test_a_settings_write_before_the_first_open_still_lets_the_first_open_provision(
    profiles: AssistantProfileStore,
) -> None:
    profiles.update_settings("alice@example.com", lambda settings: {**settings, "sound": True})

    # The row exists with no session, but its lease is already expired, so the open claims it.
    assert profiles.claim("alice@example.com") == AssistantClaim(session_id=None, claimed=True)
    assert profiles.get_settings("alice@example.com") == {"sound": True}


def test_settings_are_read_and_replaced_under_the_same_change(
    profiles: AssistantProfileStore,
) -> None:
    profiles.update_settings("alice@example.com", lambda settings: {**settings, "count": 1})

    profiles.update_settings(
        "alice@example.com",
        lambda settings: {**settings, "count": settings["count"] + 1},
    )

    assert profiles.get_settings("alice@example.com") == {"count": 2}


def test_a_document_past_the_column_bound_is_refused_and_nothing_is_written(
    profiles: AssistantProfileStore,
) -> None:
    profiles.update_settings("alice@example.com", lambda settings: {**settings, "small": 1})
    # Random hex does not compress, so the stored form is past the column's bound.
    oversized = {"blob": secrets.token_hex(8_000)}

    with pytest.raises(OmnigentError) as raised:
        profiles.update_settings("alice@example.com", lambda settings: oversized)

    assert raised.value.code == ErrorCode.CONFLICT
    assert profiles.get_settings("alice@example.com") == {"small": 1}
