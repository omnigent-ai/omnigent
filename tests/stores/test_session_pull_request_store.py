"""Tests for :class:`SessionPullRequestStore` against a migrated SQLite database."""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from omnigent.db import compression
from omnigent.stores import session_pull_request_store
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_pull_request_store import (
    FetchedState,
    PullRequestReport,
    SessionPullRequestLimitError,
    SessionPullRequestStore,
    UnreadablePullRequestsError,
)
from tests._helpers.statements import recorded_statements

SESSION = "4e92b5a0c0ee6db3f874f9c4a3f855a5"
OTHER = "5d29bee4350489d66feafecfebd94a97"
MISSING = "f" * 32
A = "https://github.com/example/one/pull/42"
B = "https://github.com/example/two/pull/7"
MINUTE = 60.0


def _report(url: str, **overrides: object) -> PullRequestReport:
    repository, number = url.removeprefix("https://github.com/").split("/pull/")
    fields: dict[str, object] = {
        "url": url,
        "provider": "github",
        "host": "github.com",
        "repository": repository,
        "number": int(number),
        "relationship": "worked_on",
        "first_seen_at": 100.0,
        "last_seen_at": 100.0,
    }
    return PullRequestReport(**{**fields, **overrides})  # type: ignore[arg-type]


def _fetch(url: str, state: str = "OPEN", **overrides: object) -> FetchedState:
    number = int(url.rsplit("/", 1)[1])
    return FetchedState(
        **{"url": url, "number": number, "state": state, "is_draft": False, **overrides}
    )  # type: ignore[arg-type]


def _urls(store: SessionPullRequestStore, session: str = SESSION) -> list[str]:
    stored = store.read(session)
    return [] if stored is None else [entry.url for entry in stored.entries]


def _stored_document(db_uri: str, session: str = SESSION) -> bytes | None:
    with sa.create_engine(db_uri).connect() as conn:
        return conn.execute(
            sa.text("SELECT pull_requests FROM omnigent_conversation_metadata WHERE id = :id"),
            {"id": bytes.fromhex(session)},
        ).scalar_one()


@pytest.fixture()
def conversation_db_uri(request: pytest.FixtureRequest, tmp_path) -> str | None:
    """The conversation database; ``separate`` keeps it apart from the PR database."""
    if getattr(request, "param", "shared") == "shared":
        return None
    return f"sqlite:///{tmp_path / 'conversations.db'}"


# Run labels live in the conversation database, which deployments may keep separate.
conversation_databases = pytest.mark.parametrize(
    "conversation_db_uri", ["shared", "separate"], indirect=True
)


@pytest.fixture()
def conversations(db_uri: str, conversation_db_uri: str | None) -> SqlAlchemyConversationStore:
    conversations = SqlAlchemyConversationStore(
        db_uri, conversation_storage_location=conversation_db_uri
    )
    for session in (SESSION, OTHER):
        conversations.create_conversation(conversation_id=session)
    return conversations


@pytest.fixture()
def store(
    db_uri: str, conversation_db_uri: str | None, conversations: SqlAlchemyConversationStore
) -> SessionPullRequestStore:
    return SessionPullRequestStore(db_uri, conversation_db_uri)


def _forbid_writes(store: SessionPullRequestStore, monkeypatch: pytest.MonkeyPatch) -> None:
    def write_session(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("opened a write transaction")

    monkeypatch.setattr(store, "_session_immediate", write_session)


@pytest.mark.parametrize("reverse", [False, True], ids=["forward", "reversed"])
def test_reports_and_fetches_converge_in_either_order(
    store: SessionPullRequestStore, reverse: bool
) -> None:
    """Strongest relationship, widest seen window, and the newest fetch's state and title."""
    reports = [
        _report(A, relationship="created", first_seen_at=50.0, last_seen_at=60.0),
        _report(A, relationship="inferred", first_seen_at=70.0, last_seen_at=60.0 + 2 * MINUTE),
    ]
    fetches = [
        (_fetch(A, is_draft=True, title="Draft"), 1_000.0),
        (_fetch(A, "MERGED", title="Shipped"), 2_000.0),
    ]
    for report, (fetched, requested_at) in zip(
        reversed(reports) if reverse else reports,
        reversed(fetches) if reverse else fetches,
        strict=True,
    ):
        store.apply_report(SESSION, [report], fetched=fetched, requested_at=requested_at)

    [entry] = store.read(SESSION).entries  # type: ignore[union-attr]
    assert entry.relationship == "created"
    assert (entry.first_seen_at, entry.last_seen_at) == (50.0, 60.0 + 2 * MINUTE)
    assert (entry.state, entry.is_draft, entry.title) == ("MERGED", False, "Shipped")
    assert entry.state_checked_at == 2_000.0
    # A registry title from a request made before that fetch is older than it.
    store.apply_report(SESSION, [_report(A, title="Old")], requested_at=1_500.0)
    assert store.read(SESSION).entries[0].title == "Shipped"  # type: ignore[union-attr]


def test_a_fetch_older_than_an_unwritten_newer_one_is_ignored(
    store: SessionPullRequestStore,
) -> None:
    """The newer OPEN fetch skips its write, but still outranks a delayed CLOSED one."""
    store.apply_report(SESSION, [_report(A)], fetched=_fetch(A), requested_at=1_000.0)
    store.apply_report(SESSION, [_report(A)], fetched=_fetch(A), requested_at=1_004.0)
    store.apply_report(SESSION, [_report(A)], fetched=_fetch(A, "CLOSED"), requested_at=1_002.0)
    [entry] = store.read(SESSION).entries  # type: ignore[union-attr]
    assert (entry.state, entry.state_checked_at) == ("OPEN", 1_000.0)
    # A branch PR the request did not name does not take its state.
    store.apply_report(SESSION, [], fetched=_fetch(A, "MERGED", number=99), requested_at=1_100.0)
    assert store.read(SESSION).entries[0].state == "OPEN"  # type: ignore[union-attr]


def test_repeated_reports_and_fetches_do_not_write(
    store: SessionPullRequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.apply_report(
        SESSION,
        [_report(A, title="Title")],
        fetched=_fetch(A, title="Title"),
        requested_at=1_000.0,
    )
    _forbid_writes(store, monkeypatch)

    # Seen again within a minute, and fetched again unchanged within a minute.
    store.apply_report(
        SESSION,
        [_report(A, title="Title", last_seen_at=130.0)],
        fetched=_fetch(A, title="Title"),
        requested_at=1_030.0,
    )
    # Sessions without a metadata row store nothing.
    assert store.apply_report(MISSING, [_report(A)]) is None
    assert store.read(MISSING) is None


def test_the_run_label_is_read_only_for_a_pr_a_report_first_stores(
    store: SessionPullRequestStore, db_uri: str
) -> None:
    from omnigent.db.utils import get_or_create_engine

    store.apply_report(SESSION, [_report(A)])
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(statement)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        store.apply_report(SESSION, [_report(A, last_seen_at=300.0)])
        assert not any("conversation_labels" in statement for statement in statements)
        statements.clear()
        store.apply_report(SESSION, [_report(B)])
        assert sum("conversation_labels" in statement for statement in statements) == 1
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert _urls(store) == [A, B]


def test_a_run_label_read_for_a_pr_the_locked_document_adds_is_outside_the_write(
    store: SessionPullRequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locked re-read lists a PR the outside read did not show as new."""
    store.apply_report(SESSION, [_report(A), _report(B)])
    writing = False
    open_write = store._session_immediate

    class TrackedWrites:
        """The write session maker, flagging the calls made while a write is open."""

        engine = open_write.engine
        query_name_prefix = open_write.query_name_prefix

        @contextmanager
        def __call__(self, operation: str) -> Iterator[Session]:
            nonlocal writing
            writing = True
            try:
                with open_write(operation) as session:
                    yield session
            finally:
                writing = False

    reads_during_write: list[bool] = []
    read_run = store._current_run_id

    def tracked_run_read(conversation_id: str) -> str | None:
        reads_during_write.append(writing)
        return read_run(conversation_id)

    load = store._load

    def locked_load(session: Session, conversation_id: str, *, lock: bool) -> Any:
        document = load(session, conversation_id, lock=lock)
        if not lock or document is None:
            return document
        # The locked document no longer lists B, as if an unlink was forgotten meanwhile.
        return replace(document, prs=tuple(pr for pr in document.prs if pr.url != B))

    monkeypatch.setattr(store, "_session_immediate", TrackedWrites())
    monkeypatch.setattr(store, "_current_run_id", tracked_run_read)
    monkeypatch.setattr(store, "_load", locked_load)
    store.apply_report(SESSION, [_report(A, last_seen_at=300.0), _report(B)])

    assert reads_during_write == [False]
    assert _urls(store) == [A, B]


def test_titles_are_trimmed_capped_and_kept_when_a_lookup_fails(
    store: SessionPullRequestStore,
) -> None:
    store.apply_report(SESSION, [_report(A, title="  First  ")])
    assert store.read(SESSION).entries[0].title == "First"  # type: ignore[union-attr]
    store.apply_report(SESSION, [_report(A, title="x" * 2000)])
    assert store.read(SESSION).entries[0].title == "x" * 256  # type: ignore[union-attr]
    # A host whose title lookup failed reports no title.
    store.apply_report(SESSION, [_report(A, title=None)])
    assert store.read(SESSION).entries[0].title == "x" * 256  # type: ignore[union-attr]


def test_unlinks_ignore_reports_until_the_user_links_the_pr_again(
    store: SessionPullRequestStore,
) -> None:
    store.apply_report(SESSION, [_report(A), _report(B)])
    assert store.remove(SESSION, A)
    assert not store.remove(SESSION, A)
    assert _urls(store) == [B]

    # A replayed report or fetch must not undo the user's unlink.
    store.apply_report(
        SESSION,
        [_report(A, relationship="created", last_seen_at=500.0)],
        fetched=_fetch(A),
        requested_at=1.0,
    )
    assert _urls(store) == [B]

    store.attach(SESSION, _report(A, last_seen_at=600.0))
    assert [(entry.url, entry.relationship) for entry in store.read(SESSION).entries] == [  # type: ignore[union-attr]
        (A, "attached"),
        (B, "worked_on"),
    ]


def test_sessions_cap_links_and_forget_their_oldest_unlinks(
    store: SessionPullRequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_pull_request_store, "MAX_PRS_PER_SESSION", 2)
    monkeypatch.setattr(session_pull_request_store, "MAX_UNLINKS_PER_SESSION", 2)
    third = "https://github.com/example/three/pull/1"
    store.apply_report(SESSION, [_report(A, last_seen_at=200.0), _report(B), _report(third)])
    assert _urls(store) == [A, B]
    store.check_room(SESSION, A)
    with pytest.raises(SessionPullRequestLimitError):
        store.check_room(SESSION, third)
    with pytest.raises(SessionPullRequestLimitError):
        store.attach(SESSION, _report(third))

    clock = iter(range(1_000_000, 10_000_000, 1_000_000))
    monkeypatch.setattr(session_pull_request_store, "now_epoch_us", lambda: next(clock))
    for url in (A, B, third):
        store.remove(SESSION, url)
    # A, the oldest unlink, was forgotten: a report links it again.
    store.apply_report(SESSION, [_report(A), _report(B), _report(third)])
    assert _urls(store) == [A]


def test_refreshing_details_never_removes_a_link(
    store: SessionPullRequestStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the byte budget, titles and states give way; the linked PRs never change."""
    monkeypatch.setattr(session_pull_request_store, "_MAX_STORED_BYTES", 1_400)
    monkeypatch.setattr(session_pull_request_store, "_MAX_MEMBERSHIP_BYTES", 900)
    # Random repositories don't compress, so membership reaches its budget first.
    reports = [
        _report(
            f"https://github.com/example/{secrets.token_hex(12)}/pull/{index}",
            last_seen_at=1_000.0 - index,
        )
        for index in range(1, 40)
    ]
    store.apply_report(SESSION, reports)
    linked = _urls(store)
    # Membership has its own budget, checked as each PR is added; the rest are ignored.
    assert 0 < len(linked) < len(reports)
    assert linked == [report.url for report in reports if report.url in linked]

    for index, url in enumerate(linked):
        # Random titles don't compress, so they quickly fill the budget.
        store.apply_report(
            SESSION,
            [_report(url, title=secrets.token_hex(100))],
            fetched=_fetch(url, title=secrets.token_hex(100)),
            requested_at=2_000.0 + index,
        )
        assert _urls(store) == linked
    stored = _stored_document(db_uri)
    assert stored is not None and len(stored) <= 1_400
    assert store.read(SESSION).entries[0].title is not None  # type: ignore[union-attr]
    # Re-reporting details that never fit does not rewrite the document.
    _forbid_writes(store, monkeypatch)
    store.apply_report(SESSION, [_report(linked[-1], title=secrets.token_hex(100))])


def test_display_order_pages_and_summaries(store: SessionPullRequestStore) -> None:
    """Explicit PRs come first, most recent first; inferred ones follow, oldest first."""
    inferred_old = "https://github.com/example/three/pull/1"
    inferred_new = "https://github.com/example/three/pull/2"
    store.apply_report(
        SESSION,
        [
            _report(inferred_new, relationship="inferred", first_seen_at=300.0),
            _report(inferred_old, relationship="inferred", first_seen_at=200.0),
            _report(A, last_seen_at=100.0),
            _report(B, last_seen_at=400.0),
        ],
        complete=True,
    )
    assert _urls(store) == [B, A, inferred_old, inferred_new]

    first = store.list_page(SESSION, limit=3)
    assert ([entry.url for entry in first.entries], first.has_more, first.synced) == (
        [B, A, inferred_old],
        True,
        True,
    )
    rest = store.list_page(SESSION, limit=3, after_url=inferred_old)
    assert ([entry.url for entry in rest.entries], rest.has_more) == ([inferred_new], False)
    with pytest.raises(LookupError):
        store.list_page(SESSION, limit=3, after_url="https://github.com/example/none/pull/1")

    # Reports alone don't mark a session synced; only the host's whole list does.
    store.apply_report(OTHER, [_report(A, relationship="inferred")])
    summaries = store.summaries([SESSION, OTHER, MISSING])
    assert {
        session: (summary.primary.url if summary.primary else None, summary.synced)
        for session, summary in summaries.items()
    } == {SESSION: (B, True), OTHER: (A, False)}


def test_an_unreadable_document_is_left_alone(store: SessionPullRequestStore, db_uri: str) -> None:
    store.apply_report(SESSION, [_report(A)], complete=True)
    with sa.create_engine(db_uri).begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE omnigent_conversation_metadata SET pull_requests = :doc WHERE id = :id"
            ),
            {"doc": compression.encode('{"prs": "not a list"}'), "id": bytes.fromhex(SESSION)},
        )
    before = _stored_document(db_uri)

    # Reads see a session the server hasn't imported, so the host's list decides.
    stored = store.read(SESSION)
    assert stored is not None and (stored.entries, stored.synced) == ([], False)
    assert not store.summaries([SESSION])[SESSION].synced
    fallback = store.read_many([SESSION])[SESSION]
    assert (fallback.entries, fallback.synced) == ([], False)
    with pytest.raises(UnreadablePullRequestsError):
        store.read_many([SESSION], strict=True)
    with pytest.raises(UnreadablePullRequestsError):
        store.apply_report(SESSION, [_report(B)])
    with pytest.raises(UnreadablePullRequestsError):
        store.remove(SESSION, A)
    assert _stored_document(db_uri) == before


def test_relationships_from_newer_servers_read_as_worked_on(
    store: SessionPullRequestStore, db_uri: str
) -> None:
    store.apply_report(SESSION, [_report(A, relationship="created")])
    document = json.loads(compression.decode(_stored_document(db_uri)) or "{}")
    document["prs"][0]["relationship"] = "reviewed"
    with sa.create_engine(db_uri).begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE omnigent_conversation_metadata SET pull_requests = :doc WHERE id = :id"
            ),
            {"doc": compression.encode(json.dumps(document)), "id": bytes.fromhex(SESSION)},
        )
    assert store.read(SESSION).entries[0].relationship == "worked_on"  # type: ignore[union-attr]


async def test_deleting_the_session_drops_its_pull_requests(
    store: SessionPullRequestStore, conversations: SqlAlchemyConversationStore
) -> None:
    store.apply_report(SESSION, [_report(A)])
    store.remove(SESSION, B)
    store.apply_report(OTHER, [_report(A)])

    assert await conversations.delete_conversation(SESSION)
    assert store.read(SESSION) is None
    assert _urls(store, OTHER) == [A]


def test_one_report_stores_every_fetched_state_each_ordered_on_its_own(
    store: SessionPullRequestStore,
) -> None:
    """A title refresh's states land together, each ordered against its own PR's fetches."""
    store.apply_report(SESSION, [_report(A), _report(B)])
    store.apply_report(SESSION, [], fetched=[_fetch(A, "MERGED")], requested_at=2_000.0)
    store.apply_report(
        SESSION,
        [],
        fetched=[_fetch(A, "OPEN"), _fetch(B, "CLOSED", title="Abandoned")],
        requested_at=1_000.0,
    )
    stored = store.read(SESSION)
    assert stored is not None
    states = {entry.url: (entry.state, entry.state_checked_at) for entry in stored.entries}
    assert states == {A: ("MERGED", 2_000.0), B: ("CLOSED", 1_000.0)}
    assert stored.get(B).title == "Abandoned"  # type: ignore[union-attr]


@pytest.mark.parametrize("strict", [False, True])
def test_read_many_reads_each_session_in_one_query(
    store: SessionPullRequestStore, db_uri: str, strict: bool
) -> None:
    from omnigent.db.utils import get_or_create_engine

    store.apply_report(SESSION, [_report(A)], fetched=_fetch(A), requested_at=1_000.0)
    store.apply_report(OTHER, [_report(B)], complete=True)
    statements: list[str] = []

    def record(_conn: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(statement)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        read = store.read_many([SESSION, OTHER, MISSING, SESSION], strict=strict)
        assert store.read_many([], strict=strict) == {}
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert len([s for s in statements if s.lstrip().upper().startswith("SELECT")]) == 1
    assert set(read) == {SESSION, OTHER}
    assert [entry.url for entry in read[SESSION].entries] == [A]
    assert read[SESSION].entries[0].state == "OPEN"
    assert (read[OTHER].synced, read[SESSION].synced) == (True, False)


@conversation_databases
def test_a_pr_keeps_the_run_its_session_served_when_the_server_first_stored_it(
    store: SessionPullRequestStore, conversations: SqlAlchemyConversationStore
) -> None:
    """The run label at first sight sticks; later runs, chat and user links add none."""
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY

    C = "https://github.com/example/three/pull/3"
    D = "https://github.com/example/four/pull/4"
    first_run, second_run = "a" * 32, "b" * 32
    conversations.set_labels(SESSION, {SCHEDULED_TASK_RUN_LABEL_KEY: first_run})
    store.apply_report(SESSION, [_report(A)])
    conversations.set_labels(SESSION, {SCHEDULED_TASK_RUN_LABEL_KEY: second_run})
    store.apply_report(SESSION, [_report(A, relationship="created"), _report(B)])
    # The user writing to the session ends the run's turn.
    assert conversations.clear_scheduled_run_label(SESSION, second_run)
    store.apply_report(SESSION, [_report(C)])
    conversations.set_labels(SESSION, {SCHEDULED_TASK_RUN_LABEL_KEY: first_run})
    store.attach(SESSION, _report(D))
    stored = store.read(SESSION)
    assert stored is not None
    assert {entry.url: (entry.run_id, entry.run_recorded) for entry in stored.entries} == {
        A: (first_run, True),
        B: (second_run, True),
        # First seen outside any run, unlike a PR the user linked.
        C: (None, True),
        D: (None, False),
    }
    # Another session's run doesn't leak in.
    store.apply_report(OTHER, [_report(A)])
    assert store.read(OTHER).entries[0].run_id is None  # type: ignore[union-attr]


@conversation_databases
def test_a_persons_message_ends_the_runs_pr_attribution_until_another_run(
    store: SessionPullRequestStore, conversations: SqlAlchemyConversationStore
) -> None:
    """For a session the automation created, whose run label stays for its journal."""
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY

    C = "https://github.com/example/three/pull/3"
    run, next_run = "a" * 32, "b" * 32
    conversations.update_scheduled_run_label(SESSION, run, action="begin")
    store.apply_report(SESSION, [_report(A)])
    # A prompt still being dispatched keeps its run until the run finishes.
    assert not store.end_run_turn(SESSION, run)
    assert store.end_run_turn(SESSION, run, run_finished=True)
    store.apply_report(SESSION, [_report(B)])
    conversations.set_labels(SESSION, {SCHEDULED_TASK_RUN_LABEL_KEY: next_run})
    store.apply_report(SESSION, [_report(C)])
    stored = store.read(SESSION)
    assert stored is not None
    assert {entry.url: entry.run_id for entry in stored.entries} == {A: run, B: None, C: next_run}


@conversation_databases
def test_initial_run_ids_read_only_the_sessions_a_run_created(
    store: SessionPullRequestStore, conversations: SqlAlchemyConversationStore
) -> None:
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        SCHEDULED_TASK_RUN_LABEL_KEY,
    )

    conversations.set_labels(
        SESSION,
        {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "a" * 32, SCHEDULED_TASK_RUN_LABEL_KEY: "b" * 32},
    )
    conversations.set_labels(OTHER, {SCHEDULED_TASK_RUN_LABEL_KEY: "c" * 32})
    assert store.initial_run_ids([SESSION, OTHER, MISSING]) == {SESSION: "a" * 32}
    assert store.initial_run_ids([]) == {}


def test_every_write_clears_the_pull_request_summary(
    store: SessionPullRequestStore, db_uri: str
) -> None:
    """A summary stored beside the document is cleared, so it never describes an older one."""
    store.apply_report(SESSION, [_report(A)])
    engine = sa.create_engine(db_uri)
    with engine.begin() as conn:
        for session in (SESSION, OTHER):
            conn.execute(
                sa.text(
                    "UPDATE omnigent_conversation_metadata "
                    "SET pull_request_summary = :summary WHERE id = :id"
                ),
                {"summary": compression.encode('{"synced": true}'), "id": bytes.fromhex(session)},
            )

    store.remove(SESSION, A)

    with engine.connect() as conn:
        rows = {
            bytes(session_id): summary
            for session_id, summary in conn.execute(
                sa.text("SELECT id, pull_request_summary FROM omnigent_conversation_metadata")
            )
        }
    assert rows[bytes.fromhex(SESSION)] is None
    # A session that wasn't written keeps its value.
    assert rows[bytes.fromhex(OTHER)] is not None
    engine.dispose()


def _stored_summary(db_uri: str, session: str = SESSION) -> bytes | None:
    with sa.create_engine(db_uri).connect() as conn:
        return conn.execute(
            sa.text(
                "SELECT pull_request_summary FROM omnigent_conversation_metadata WHERE id = :id"
            ),
            {"id": bytes.fromhex(session)},
        ).scalar_one()


def _set_column(db_uri: str, column: str, value: bytes | None, session: str = SESSION) -> None:
    with sa.create_engine(db_uri).begin() as conn:
        conn.execute(
            sa.text(f"UPDATE omnigent_conversation_metadata SET {column} = :value WHERE id = :id"),
            {"value": value, "id": bytes.fromhex(session)},
        )


@pytest.fixture()
def summarizing_store(
    db_uri: str, conversation_db_uri: str | None, conversations: SqlAlchemyConversationStore
) -> SessionPullRequestStore:
    """A store with summaries on, over the same database as ``store``, which has them off."""
    return SessionPullRequestStore(db_uri, conversation_db_uri, summaries_enabled=lambda: True)


def test_every_write_keeps_the_summary_equal_to_the_document(
    store: SessionPullRequestStore, summarizing_store: SessionPullRequestStore, db_uri: str
) -> None:
    """Reports, fetches, attaches, unlinks and ended run turns all rewrite the summary."""
    writes = [
        lambda: summarizing_store.apply_report(SESSION, [_report(A, title="First")]),
        lambda: summarizing_store.apply_report(
            SESSION, [_report(B, last_seen_at=400.0)], complete=True
        ),
        lambda: summarizing_store.apply_report(
            SESSION, [], fetched=_fetch(B, "MERGED", title="Merged"), requested_at=1_000.0
        ),
        lambda: summarizing_store.attach(SESSION, _report(A, last_seen_at=900.0)),
        lambda: summarizing_store.end_run_turn(SESSION, "a" * 32, run_finished=True),
        lambda: summarizing_store.remove(SESSION, A),
        lambda: summarizing_store.remove(SESSION, B),
    ]
    summaries: list[bytes | None] = []
    for write in writes:
        write()
        summaries.append(_stored_summary(db_uri))
        assert summaries[-1] is not None
        # ``store`` reads the document, so the two agree only if the summary is current.
        assert summarizing_store.summaries([SESSION]) == store.summaries([SESSION])
    # An ended run turn rewrites the document but leaves its summary as it was.
    assert summaries[4] == summaries[3]
    final = summarizing_store.summaries([SESSION])[SESSION]
    assert (final.primary, final.synced) == (None, True)


def test_a_write_without_summaries_never_leaves_a_stale_one(
    store: SessionPullRequestStore, summarizing_store: SessionPullRequestStore, db_uri: str
) -> None:
    """A server with summaries off clears them, so turning them on later reads current values.

    It covers servers running before the flag is on, and ones rolled back after it was.
    """
    # An unlink by the other server: the PR must not stay listed.
    summarizing_store.apply_report(SESSION, [_report(A)], complete=True)
    store.remove(SESSION, A)
    assert _stored_summary(db_uri) is None
    # A complete refresh that changes nothing writes nothing and still reads correctly.
    summarizing_store.apply_report(SESSION, [_report(A)], complete=True)
    assert summarizing_store.summaries([SESSION]) == store.summaries([SESSION])
    assert summarizing_store.summaries([SESSION])[SESSION].primary is None

    # An attach by the other server after a synced, empty summary: the PR must be listed.
    summarizing_store.apply_report(OTHER, [], complete=True)
    assert _stored_summary(db_uri, OTHER) is not None
    store.attach(OTHER, _report(B))
    assert _stored_summary(db_uri, OTHER) is None
    listed = summarizing_store.summaries([OTHER])[OTHER]
    assert listed.primary is not None and (listed.primary.url, listed.synced) == (B, True)


def test_summaries_follow_the_gate_on_every_call(db_uri: str, conversations: object) -> None:
    enabled = [False]
    gated = SessionPullRequestStore(db_uri, summaries_enabled=lambda: enabled[0])
    gated.apply_report(SESSION, [_report(A)])
    assert _stored_summary(db_uri) is None
    enabled[0] = True
    gated.apply_report(SESSION, [_report(B)])
    assert _stored_summary(db_uri) is not None
    with recorded_statements(db_uri) as statements:
        gated.summaries([SESSION])
    assert "pull_request_summary" in " ".join(statements)
    enabled[0] = False
    with recorded_statements(db_uri) as statements:
        gated.summaries([SESSION])
    assert "pull_request_summary" not in " ".join(statements)


def test_compact_summaries_read_the_document_without_a_summary(
    store: SessionPullRequestStore, summarizing_store: SessionPullRequestStore
) -> None:
    """Rows written before summaries were on, and rows never written, still summarize."""
    store.apply_report(SESSION, [_report(A, title="First")], fetched=_fetch(A), requested_at=1.0)

    compact = summarizing_store.summaries([SESSION, OTHER, MISSING])

    assert compact == store.summaries([SESSION, OTHER, MISSING])
    assert compact[SESSION].primary is not None
    assert (compact[SESSION].primary.url, compact[SESSION].primary.state) == (A, "OPEN")
    assert (compact[OTHER].primary, compact[OTHER].synced) == (None, False)
    assert MISSING not in compact


def test_compact_summaries_never_load_a_summarized_document(
    store: SessionPullRequestStore, summarizing_store: SessionPullRequestStore, db_uri: str
) -> None:
    """A summarized session's document isn't read, so even an unreadable one goes unnoticed."""
    summarizing_store.apply_report(SESSION, [_report(A, title="x" * 200)], complete=True)
    store.apply_report(OTHER, [_report(B)])
    _set_column(db_uri, "pull_requests", b"\x00\x01not a zstd frame")

    with recorded_statements(db_uri) as statements:
        summaries = summarizing_store.summaries([SESSION, OTHER])

    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert len(selects) == 1
    # The database returns the document only for a session without a summary.
    assert re.search(r"CASE\s+WHEN\s+\S*pull_request_summary IS NULL", selects[0])
    assert summaries[SESSION].primary is not None
    assert (summaries[SESSION].primary.url, summaries[SESSION].synced) == (A, True)
    # The unsummarized session still reads its document in the same query.
    assert summaries[OTHER].primary is not None and summaries[OTHER].primary.url == B


def test_an_oversized_summary_drops_the_title_then_defers_to_the_document(
    store: SessionPullRequestStore,
    summarizing_store: SessionPullRequestStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    summarizing_store.apply_report(SESSION, [_report(A, title=secrets.token_hex(64))])
    # Too small for any 128-character random title, whose compressed size varies by
    # a few bytes, yet large enough for the summary without it.
    limit = len(_stored_summary(db_uri) or b"") - 32
    monkeypatch.setattr(session_pull_request_store, "PULL_REQUEST_SUMMARY_MAX_STORED_BYTES", limit)

    summarizing_store.apply_report(SESSION, [_report(A, title=secrets.token_hex(64))])
    compact = summarizing_store.summaries([SESSION])[SESSION]
    assert compact.primary is not None and compact.primary.title is None
    primary = store.summaries([SESSION])[SESSION].primary
    assert primary is not None and primary.title is not None
    assert compact.primary == replace(primary, title=None)

    monkeypatch.setattr(session_pull_request_store, "PULL_REQUEST_SUMMARY_MAX_STORED_BYTES", 1)
    summarizing_store.apply_report(SESSION, [_report(A, title=secrets.token_hex(64))])
    assert _stored_summary(db_uri) is None
    assert summarizing_store.summaries([SESSION]) == store.summaries([SESSION])


@pytest.mark.parametrize(
    "column",
    ["pull_request_summary", "pull_requests"],
    ids=["summary", "unsummarized-document"],
)
@pytest.mark.parametrize(
    "stored",
    [
        # Fails both schemas: neither a summary's ``primary`` nor a document's ``prs``.
        compression.encode('{"primary": 5, "prs": 5}'),
        b"\x00",
        b"\x00\x01not a zstd frame",
        b"\x00\x00\xff\xfe",
        b"\x00\x07unknown codec",
    ],
    ids=["invalid-summary", "truncated-frame", "invalid-zstd", "invalid-utf8", "unknown-codec"],
)
def test_an_unreadable_value_reads_as_not_synced_for_that_session_only(
    summarizing_store: SessionPullRequestStore, db_uri: str, column: str, stored: bytes
) -> None:
    summarizing_store.apply_report(SESSION, [_report(A)], complete=True)
    summarizing_store.apply_report(OTHER, [_report(B)], complete=True)
    if column == "pull_requests":
        _set_column(db_uri, "pull_request_summary", None)
    _set_column(db_uri, column, stored)

    summaries = summarizing_store.summaries([SESSION, OTHER])

    assert (summaries[SESSION].primary, summaries[SESSION].synced) == (None, False)
    healthy = summaries[OTHER]
    assert healthy.primary is not None and (healthy.primary.url, healthy.synced) == (B, True)
