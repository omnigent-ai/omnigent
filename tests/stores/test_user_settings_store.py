"""Tests for per-user settings the server applies on a user's behalf."""

from __future__ import annotations

import threading
import uuid
from types import SimpleNamespace

import pytest
import zstandard
from sqlalchemy import column, insert, table

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.server.server_config import SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
from omnigent.stores.user_settings_store import (
    MAIN_SESSION_ID_KEY,
    SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
    UserSettingsStore,
    open_user_settings_store,
    session_owner_title_instructions,
)

ALICE = "alice@example.com"
BOB = "bob@example.com"


@pytest.fixture()
def store(db_uri: str) -> UserSettingsStore:
    return UserSettingsStore(db_uri)


def _write_raw_value(
    db_uri: str,
    user_id: str,
    value: bytes,
    key: str = SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
) -> None:
    with get_or_create_engine(db_uri).begin() as connection:
        # Untyped columns skip the value codec while letting each dialect quote ``key``.
        raw_preferences = table(
            "preferences",
            column("workspace_id"),
            column("user_id"),
            column("key"),
            column("value"),
        )
        connection.execute(
            insert(raw_preferences).values(
                workspace_id=0,
                user_id=user_id,
                key=key,
                value=value,
            )
        )


def test_session_list_cursor_slots_are_private_scoped_and_expire(
    store: UserSettingsStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy import select

    from omnigent.db.db_models import SqlPreference
    from omnigent.stores.preference_store.sqlalchemy_store import SqlAlchemyPreferenceStore
    from omnigent.stores.user_settings_store import is_private_session_list_cursor

    clock = [1000]
    monkeypatch.setattr("omnigent.stores.user_settings_store.time.time", lambda: clock[0])
    before, after = store.save_session_list_cursors(
        user_id=ALICE, query="query-a", before="hidden-first", after="hidden-last"
    )
    assert before and after
    assert is_private_session_list_cursor(before)
    assert is_private_session_list_cursor(after.upper())
    assert is_private_session_list_cursor(str(uuid.UUID(after)))
    assert not is_private_session_list_cursor(after[:-1] + ("0" if after[-1] != "0" else "1"))
    assert not is_private_session_list_cursor("00000000000000000000000000000000")
    assert not is_private_session_list_cursor("00000000000040008000000000000000")
    assert not is_private_session_list_cursor("not-a-cursor")
    other_replica = UserSettingsStore(db_uri)
    assert (
        other_replica.resolve_session_list_cursor(
            after, user_id=ALICE, query="query-a", direction="after"
        )
        == "hidden-last"
    )
    assert (
        store.resolve_session_list_cursor(
            before, user_id=ALICE, query="query-a", direction="before"
        )
        == "hidden-first"
    )
    assert (
        store.resolve_session_list_cursor(
            after, user_id=ALICE, query="query-a", direction="before"
        )
        is None
    )
    assert (
        store.resolve_session_list_cursor(after, user_id=BOB, query="query-a", direction="after")
        is None
    )
    assert (
        store.resolve_session_list_cursor(after, user_id=ALICE, query="query-b", direction="after")
        is None
    )
    checked_positions = []

    def query_for_position(position: str) -> str:
        checked_positions.append(position)
        return "query-a"

    assert (
        store.resolve_session_list_cursor(
            after, user_id=ALICE, query=query_for_position, direction="after"
        )
        == "hidden-last"
    )
    assert checked_positions == ["hidden-last"]
    assert (
        store.resolve_session_list_cursor(
            after, user_id=BOB, query=query_for_position, direction="after"
        )
        is None
    )
    assert checked_positions == ["hidden-last"]
    assert (
        store.resolve_session_list_cursor(
            after, user_id=ALICE, query=lambda _position: None, direction="after"
        )
        is None
    )
    with workspace_scope(101):
        assert (
            store.resolve_session_list_cursor(
                after, user_id=ALICE, query="query-a", direction="after"
            )
            is None
        )
    with get_or_create_engine(db_uri).connect() as conn:
        values = (
            conn.execute(select(SqlPreference.value).where(SqlPreference.user_id == ALICE))
            .scalars()
            .all()
        )
    assert all(after not in value and before not in value for value in values)
    shared = SqlAlchemyPreferenceStore(db_uri, authority_id="test-authority")
    public_page = shared.read(user_id=ALICE, limit=20)
    assert "hidden-first" not in public_page.model_dump_json()
    assert "hidden-last" not in public_page.model_dump_json()
    clock[0] += 900
    assert (
        store.resolve_session_list_cursor(after, user_id=ALICE, query="query-a", direction="after")
        is None
    )


def test_session_list_cursor_slots_serialize_and_evict_oldest(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from omnigent.stores.user_settings_store import is_private_session_list_cursor

    clock = [1000]
    monkeypatch.setattr("omnigent.stores.user_settings_store.time.time", lambda: clock[0])
    store = UserSettingsStore(db_uri)
    occupied = []
    for index in range(64):
        _, cursor = store.save_session_list_cursors(
            user_id=ALICE, query="q", before=None, after=f"occupied-{index}"
        )
        assert cursor is not None
        occupied.append(cursor)
        clock[0] += 1
    barrier = threading.Barrier(2)

    def save(position: str) -> str:
        barrier.wait()
        _, cursor = UserSettingsStore(db_uri).save_session_list_cursors(
            user_id=ALICE, query="q", before=None, after=position
        )
        assert cursor is not None
        return cursor

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(save, "first")
        second = pool.submit(save, "second")
        cursors = [first.result(), second.result()]
    assert {
        store.resolve_session_list_cursor(token, user_id=ALICE, query="q", direction="after")
        for token in cursors
    } == {"first", "second"}
    assert [
        store.resolve_session_list_cursor(token, user_id=ALICE, query="q", direction="after")
        for token in occupied
    ] == [None, None, *(f"occupied-{index}" for index in range(2, 64))]
    assert all(is_private_session_list_cursor(token) for token in occupied[:2])
    clock[0] += 900
    assert all(is_private_session_list_cursor(token) for token in occupied[:2])


def test_save_round_trips_stripped_instructions(store: UserSettingsStore) -> None:
    saved = store.save_session_title_instructions("  Start with an emoji.  ", user_id=ALICE)

    assert saved == "Start with an emoji."
    assert store.get_session_title_instructions(user_id=ALICE) == "Start with an emoji."


def test_save_replaces_previous_instructions(store: UserSettingsStore) -> None:
    store.save_session_title_instructions("First rule.", user_id=ALICE)
    store.save_session_title_instructions("Second rule.", user_id=ALICE)

    assert store.get_session_title_instructions(user_id=ALICE) == "Second rule."


@pytest.mark.parametrize("cleared", [None, "", "   \n"])
def test_blank_save_clears_instructions(store: UserSettingsStore, cleared: str | None) -> None:
    store.save_session_title_instructions("Start with an emoji.", user_id=ALICE)

    assert store.save_session_title_instructions(cleared, user_id=ALICE) is None
    assert store.get_session_title_instructions(user_id=ALICE) is None


def test_instructions_are_isolated_per_user(store: UserSettingsStore) -> None:
    store.save_session_title_instructions("Alice rule.", user_id=ALICE)
    store.save_session_title_instructions("Local rule.", user_id=None)

    assert store.get_session_title_instructions(user_id=ALICE) == "Alice rule."
    assert store.get_session_title_instructions(user_id=BOB) is None
    assert store.get_session_title_instructions(user_id=None) == "Local rule."


def test_instructions_are_isolated_per_workspace(store: UserSettingsStore) -> None:
    with workspace_scope(101):
        store.save_session_title_instructions("Workspace one rule.", user_id=ALICE)
    with workspace_scope(102):
        assert store.get_session_title_instructions(user_id=ALICE) is None
        store.save_session_title_instructions("Workspace two rule.", user_id=ALICE)
    with workspace_scope(101):
        assert store.get_session_title_instructions(user_id=ALICE) == "Workspace one rule."
    with workspace_scope(102):
        store.save_session_title_instructions(None, user_id=ALICE)
        assert store.get_session_title_instructions(user_id=ALICE) is None
    with workspace_scope(101):
        assert store.get_session_title_instructions(user_id=ALICE) == "Workspace one rule."


@pytest.mark.parametrize(
    "character",
    [pytest.param("x", id="ascii"), pytest.param("\N{ROCKET}", id="four-byte")],
)
def test_save_accepts_limit_and_rejects_longer(store: UserSettingsStore, character: str) -> None:
    at_limit = character * SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
    assert store.save_session_title_instructions(at_limit, user_id=ALICE) == at_limit
    assert store.get_session_title_instructions(user_id=ALICE) == at_limit

    with pytest.raises(ValueError, match="exceed 4000 characters"):
        store.save_session_title_instructions(at_limit + character, user_id=ALICE)
    assert store.get_session_title_instructions(user_id=ALICE) == at_limit


@pytest.mark.parametrize(
    "stored",
    [
        pytest.param(b"\x00\x07unknown codec", id="unknown-codec"),
        pytest.param(b"\x00\x01not a zstd frame", id="corrupt-zstd"),
        pytest.param(b"\xff\xfe not utf-8", id="invalid-utf8"),
        pytest.param(b"x" * (SESSION_TITLE_INSTRUCTIONS_MAX_CHARS + 1), id="over-limit"),
        pytest.param(b"   ", id="blank"),
    ],
)
def test_invalid_stored_value_falls_back_to_default(
    store: UserSettingsStore, db_uri: str, stored: bytes
) -> None:
    _write_raw_value(db_uri, ALICE, stored)

    assert store.get_session_title_instructions(user_id=ALICE) is None


def test_open_store_requires_sql_storage(db_uri: str) -> None:
    assert open_user_settings_store(object()) is None
    first = open_user_settings_store(SimpleNamespace(storage_location=db_uri))
    assert first is not None
    assert open_user_settings_store(SimpleNamespace(storage_location=db_uri)) is first


def test_owner_resolver_reads_session_owner(store: UserSettingsStore) -> None:
    store.save_session_title_instructions("Alice rule.", user_id=ALICE)
    owners = {"conv_alice": ALICE, "conv_bob": BOB}
    calls: list[tuple[str, bool]] = []

    def get_session_owner(session_id: str, *, owner_only: bool = False) -> str | None:
        calls.append((session_id, owner_only))
        return owners.get(session_id)

    resolve = session_owner_title_instructions(
        store, SimpleNamespace(get_session_owner=get_session_owner), single_user=False
    )

    assert resolve("conv_alice") == "Alice rule."
    assert resolve("conv_bob") is None
    assert resolve("conv_unowned") is None
    assert calls == [("conv_alice", True), ("conv_bob", True), ("conv_unowned", True)]


def test_single_user_resolver_reads_local_user(store: UserSettingsStore) -> None:
    store.save_session_title_instructions("Local rule.", user_id=None)

    def unexpected_owner_lookup(*_args: object, **_kwargs: object) -> str:
        raise AssertionError("single-user mode has one owner")

    resolve = session_owner_title_instructions(
        store, SimpleNamespace(get_session_owner=unexpected_owner_lookup), single_user=True
    )

    assert resolve("conv_any") == "Local rule."


def test_main_session_is_replaced_only_while_it_is_still_the_expected_one(
    store: UserSettingsStore,
) -> None:
    assert store.read_main_session(user_id=ALICE) is None

    assert store.replace_main_session("conv_first", expected=None, user_id=ALICE) is None
    # A request that read the old value loses to the one that already moved it.
    assert store.replace_main_session("conv_second", expected=None, user_id=ALICE) == (
        "conv_first"
    )
    assert store.replace_main_session("conv_second", expected="conv_first", user_id=ALICE) is None
    assert store.read_main_session(user_id=ALICE) == "conv_second"
    assert store.read_main_session(user_id=BOB) is None


def test_an_unreadable_main_session_id_reads_as_none(
    store: UserSettingsStore, db_uri: str
) -> None:
    _write_raw_value(db_uri, ALICE, b"not json", key=MAIN_SESSION_ID_KEY)

    assert store.read_main_session(user_id=ALICE) is None
    # It can be replaced from there.
    assert store.replace_main_session("conv_new", expected=None, user_id=ALICE) is None
    assert store.read_main_session(user_id=ALICE) == "conv_new"


@pytest.mark.parametrize("previous", [None, "conv_archived"], ids=["first-choice", "replacement"])
def test_concurrent_choices_leave_exactly_one_main_session(
    db_uri: str, previous: str | None
) -> None:
    """Two requests that saw the same Main session (or none) race to replace it; one wins.

    A first choice inserts the row; a replacement relies on its row lock.
    """
    stores = [UserSettingsStore(db_uri), UserSettingsStore(db_uri)]
    if previous is not None:
        assert stores[0].replace_main_session(previous, expected=None, user_id=ALICE) is None
    barrier = threading.Barrier(2)
    results: dict[str, str | None] = {}

    def choose(store: UserSettingsStore, session_id: str) -> None:
        barrier.wait()
        results[session_id] = store.replace_main_session(
            session_id, expected=previous, user_id=ALICE
        )

    threads = [
        threading.Thread(target=choose, args=(store, session_id))
        for store, session_id in zip(stores, ("conv_tab_one", "conv_tab_two"), strict=True)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    winners = [session_id for session_id, moved in results.items() if moved is None]
    assert len(winners) == 1, results
    (winner,) = winners
    (loser,) = set(results) - {winner}
    # The loser is told what won, and the stored id is the winner's.
    assert results[loser] == winner
    assert stores[0].read_main_session(user_id=ALICE) == winner


def test_codex_hook_choice_is_private_and_defaults_off(store: UserSettingsStore) -> None:
    assert store.get_codex_auto_approve_hooks(user_id=ALICE) is False
    assert store.save_codex_auto_approve_hooks(True, user_id=ALICE) is True
    assert store.get_codex_auto_approve_hooks(user_id=ALICE) is True
    assert store.get_codex_auto_approve_hooks(user_id=BOB) is False
    assert store.get_codex_auto_approve_hooks(user_id=None) is False
    assert store.save_codex_auto_approve_hooks(True, user_id=None) is True
    assert store.save_codex_auto_approve_hooks(False, user_id=ALICE) is False
    assert store.get_codex_auto_approve_hooks(user_id=None) is True
    with workspace_scope(101):
        assert store.get_codex_auto_approve_hooks(user_id=None) is False
        assert store.get_codex_auto_approve_hooks(user_id=ALICE) is False
        store.save_codex_auto_approve_hooks(True, user_id=ALICE)
    assert store.get_codex_auto_approve_hooks(user_id=ALICE) is False
    with workspace_scope(101):
        assert store.get_codex_auto_approve_hooks(user_id=ALICE) is True


@pytest.mark.parametrize("stored", [b"yes", b"TRUE", b"1", b"\xff\xfe", b"\x00\x01bad"])
def test_unreadable_codex_hook_choice_fails_closed(
    store: UserSettingsStore, db_uri: str, stored: bytes
) -> None:
    from omnigent.stores.user_settings_store import CODEX_AUTO_APPROVE_HOOKS_PREFERENCE_KEY

    _write_raw_value(db_uri, ALICE, stored, key=CODEX_AUTO_APPROVE_HOOKS_PREFERENCE_KEY)
    assert store.get_codex_auto_approve_hooks(user_id=ALICE) is False
    with pytest.raises((ValueError, zstandard.ZstdError)):
        store.get_codex_auto_approve_hooks(user_id=ALICE, strict=True)
