"""Tests for :class:`SessionPullRequestStore` against a migrated SQLite database."""

from __future__ import annotations

import base64
import json
import secrets
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
import sqlalchemy as sa
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Session

from omnigent.db import compression
from omnigent.db import utils as db_utils
from omnigent.db.db_models import SqlConversationLabel, current_workspace_id, workspace_scope
from omnigent.db.query_context import current_query_name
from omnigent.server.feature_flags import Feature
from omnigent.stores import session_pull_request_store
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.session_pull_request_store import (
    FetchedState,
    PullRequestReport,
    SessionPullRequestLimitError,
    SessionPullRequestStore,
    UnreadablePullRequestsError,
)
from omnigent.util.uuid import InvalidUuidError
from tests._helpers.import_host_harness import serving_features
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


def _fetch(
    url: str,
    state: str = "OPEN",
    *,
    number: int | None = None,
    is_draft: bool = False,
    title: str | None = None,
) -> FetchedState:
    if number is None:
        number = int(url.rsplit("/", 1)[1])
    return FetchedState(url=url, number=number, state=state, is_draft=is_draft, title=title)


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
    assert summaries[SESSION].additional_numbers == (42, 1, 2)
    assert summaries[OTHER].additional_numbers == ()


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
    conversations.set_labels(
        SESSION,
        {SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "a" * 32, SCHEDULED_TASK_RUN_LABEL_KEY: "b" * 32},
    )
    conversations.set_labels(OTHER, {SCHEDULED_TASK_RUN_LABEL_KEY: "c" * 32})
    for enabled in (False, True):
        with serving_features({Feature.BOUNDED_STORE_READS_P1} if enabled else set()):
            assert store.initial_run_ids([SESSION, OTHER, MISSING]) == {SESSION: "a" * 32}
            with recorded_statements(engines=[sa.Engine], own_work_only=True) as statements:
                assert store.initial_run_ids([]) == {}
            assert statements == []


def _seed_labels(
    engine: sa.Engine, values: dict[str, str], key: str = SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY
) -> None:
    with engine.begin() as conn:
        conn.execute(
            sa.insert(SqlConversationLabel),
            [
                {"conversation_id": cid, "key": key, "value": value, "updated_at": 1}
                for cid, value in values.items()
            ],
        )


@contextmanager
def _initial_run_reads(engine: sa.Engine) -> Iterator[list[tuple[str, Any, str]]]:
    """Keep driver binds for EXPLAIN and compile the same SELECT for MySQL on SQLite CI."""
    reads: list[tuple[str, Any, str]] = []

    def record(_conn: Any, _cursor: Any, sql: str, params: Any, context: Any, _many: bool) -> None:
        if sql.lstrip().upper().startswith("SELECT"):
            assert (
                current_query_name()
                == "omnigent.session_pull_request_store.list_session_initial_runs"
            )
            reads.append(
                (sql, params, str(context.compiled.statement.compile(dialect=mysql.dialect())))
            )

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        yield reads
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize(
    ("size", "chunks"),
    [
        (1, [1]),
        (199, [199]),
        (200, [200]),
        (201, [200, 1]),
        (400, [200, 200]),
        (401, [200, 200, 1]),
        (510, [200, 200, 110]),
    ],
)
def test_initial_run_ids_chunk_boundaries_and_pk_lookup(
    store: SessionPullRequestStore, size: int, chunks: list[int]
) -> None:
    engine = store._label_engine
    ids = [f"{i + 1:032x}" for i in range(size)]
    expected = {cid: f"run-{cid}" for cid in ids[::4]}
    _seed_labels(engine, expected | dict.fromkeys(ids[1::4], ""))
    # Every fourth id is unknown. A different label must neither mask nor supply a run.
    _seed_labels(engine, dict.fromkeys(ids[::2], "later"), SCHEDULED_TASK_RUN_LABEL_KEY)

    with serving_features(set()) as active:
        with (
            recorded_statements(engines=[sa.Engine], own_work_only=True) as statements,
            _initial_run_reads(engine) as legacy,
        ):
            off = store.initial_run_ids(ids)
        assert off == expected
        # Only SQLite's managed-session setup falls outside the operation's budget.
        setup = {"PRAGMA foreign_keys = ON", "PRAGMA busy_timeout = 20000"}
        queries = [s for s in statements if s not in setup]
        assert len(queries) == 1 and queries[0].lstrip().upper().startswith("SELECT")
        assert all("FORCE INDEX" not in sql for sql in statements)
        assert len(legacy) == 1 and "FORCE INDEX" not in legacy[0][2]

        active.add(Feature.BOUNDED_STORE_READS_P1)
        with _initial_run_reads(engine) as reads:
            assert store.initial_run_ids(ids) == off

    assert [len(params) - 2 for _, params, _ in reads] == chunks
    for sql, params, mysql_sql in reads:
        assert "conversation_labels.conversation_id IN (" in sql
        assert "FROM conversation_labels FORCE INDEX (PRIMARY)" in mysql_sql
        if engine.dialect.name == "mysql":
            assert "FORCE INDEX (PRIMARY)" in sql
        else:
            assert "FORCE INDEX" not in sql
        if engine.dialect.name == "sqlite":
            with engine.connect() as conn:
                plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).scalars(3).all()
            assert any(
                "SEARCH conversation_labels USING INDEX sqlite_autoindex_conversation_labels_"
                in step
                and "workspace_id=? AND conversation_id=? AND key=?" in step
                for step in plan
            ), plan


def test_initial_run_ids_aliases_and_short_uuid_binds(store: SessionPullRequestStore) -> None:
    engine = store._label_engine
    third = "a" * 32
    expected = {SESSION: "first", OTHER: "second", third: "third"}
    _seed_labels(engine, expected)
    aliases = [SESSION.upper(), str(uuid.UUID(OTHER)), f"conv_{third}"]
    malformed = [" " * 32, " " * 30 + "ab"]
    # Aliases on opposite sides of the boundary must count once before chunking.
    padding = [f"{i:032x}" for i in range(197)]
    canonical = sorted(expected)
    cases = [
        (malformed, {}, [2], malformed),
        (aliases + malformed, expected, [5], canonical + malformed),
        (aliases + padding + canonical + aliases, expected, [200], padding + canonical),
        (
            aliases + padding + malformed + aliases,
            expected,
            [200, 2],
            padding + canonical + malformed,
        ),
    ]
    for ids, wanted, chunks, bound_ids in cases:
        with serving_features(set()) as active:
            off = store.initial_run_ids(ids)
            active.add(Feature.BOUNDED_STORE_READS_P1)
            with _initial_run_reads(engine) as reads:
                assert store.initial_run_ids(ids) == off == wanted
        assert [len(params) - 2 for _, params, _ in reads] == chunks
        if engine.dialect.name == "sqlite":
            bound = [bytes(v) for _, params, _ in reads for v in params[1:-1]]
            assert bound == [bytes.fromhex(cid) for cid in bound_ids]


@pytest.mark.parametrize("size", [0, 200])
def test_initial_run_ids_invalid_uuid_raises_in_either_mode(
    store: SessionPullRequestStore, size: int
) -> None:
    ids = [f"{i:032x}" for i in range(size)] + ["not-a-uuid"]
    with serving_features(set()) as active:
        with pytest.raises(sa.exc.StatementError) as off:
            store.initial_run_ids(ids)
        active.add(Feature.BOUNDED_STORE_READS_P1)
        with pytest.raises(sa.exc.StatementError) as on:
            store.initial_run_ids(ids)
    assert type(on.value.orig) is type(off.value.orig) is InvalidUuidError
    assert str(on.value.orig) == str(off.value.orig)


def test_initial_run_ids_isolate_workspaces_across_chunks(store: SessionPullRequestStore) -> None:
    ws = current_workspace_id()
    ids = [f"{i:032x}" for i in range(201)]
    local = {ids[0]: "local", ids[1]: "only-here", ids[-1]: "last"}
    other = {ids[0]: "other", ids[2]: "only-there", ids[-1]: "other-last"}
    _seed_labels(store._label_engine, local)
    with workspace_scope(ws + 1):
        _seed_labels(store._label_engine, other)
    for workspace, expected in [(ws, local), (ws + 1, other)]:
        with workspace_scope(workspace), serving_features(set()) as active:
            off = store.initial_run_ids(ids)
            active.add(Feature.BOUNDED_STORE_READS_P1)
            assert store.initial_run_ids(ids) == off == expected


@contextmanager
def _store_with_label_engine(
    db_uri: str, label_uri: str, engine: sa.Engine
) -> Iterator[SessionPullRequestStore]:
    previous = db_utils._engine_cache.get(label_uri)
    db_utils._engine_cache[label_uri] = engine
    try:
        store = SessionPullRequestStore(db_uri, conversation_storage_location=label_uri)
        assert store._label_engine is engine and store._engine is not engine
        yield store
    finally:
        if previous is None:
            db_utils._engine_cache.pop(label_uri)
        else:
            db_utils._engine_cache[label_uri] = previous
        engine.dispose()


def test_initial_run_ids_release_only_the_split_label_pool(db_uri: str, tmp_path: Path) -> None:
    label_uri = f"sqlite:///{tmp_path / 'finite_labels.db'}"
    labels = db_utils.create_small_pool_engine(label_uri, pool_size=1, pool_timeout=1)
    # The pool factory also opens a migration engine for this test's private file.
    db_utils._engine_cache.pop(label_uri).dispose()
    with _store_with_label_engine(db_uri, label_uri, labels) as store, ExitStack() as cleanup:
        ids = [f"{i:032x}" for i in range(401)]
        expected = {cid: f"run-{cid}" for cid in ids}
        _seed_labels(labels, expected)
        events: list[str] = []

        def observe(engine: sa.Engine, event: str, name: str) -> None:
            def record(*_args: Any) -> None:
                events.append(name)

            sa.event.listen(engine, event, record)
            cleanup.callback(sa.event.remove, engine, event, record)

        observe(labels, "checkout", "label checkout")
        observe(labels, "checkin", "label return")
        observe(store._engine, "checkout", "PR checkout")
        observe(store._engine, "checkin", "PR return")
        with serving_features(set()) as active, db_utils.shared_read_scope():
            # Both checkouts must be live when the multi-chunk read starts.
            store.read(SESSION)
            off = store.initial_run_ids(ids)
            assert off == expected
            assert events == ["PR checkout", "label checkout"]
            events.clear()
            active.add(Feature.BOUNDED_STORE_READS_P1)
            assert store.initial_run_ids(ids[:1]) == {ids[0]: expected[ids[0]]}
            assert events == []
            with (
                _initial_run_reads(labels) as reads,
                recorded_statements(engines=[store._engine]) as pr_sql,
            ):
                assert store.initial_run_ids(ids) == off
            assert pr_sql == []
            assert [len(params) - 2 for _, params, _ in reads] == [200, 200, 1]
            assert events == ["label return"] + ["label checkout", "label return"] * 3
            events.clear()
            store.read(SESSION)
            assert store.initial_run_ids(ids[-1:]) == {ids[-1]: expected[ids[-1]]}
            assert events == ["label checkout"]
        assert events.count("PR return") == events.count("label return") == 1


def test_initial_run_ids_d1_raw_bind_limit(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    base = "http://d1.test/db"
    monkeypatch.setenv("CF_D1_BASE_URL", base)
    label_uri = "cloudflare_d1://acct:token@db"
    ids = [f"{i:032x}" for i in range(105)]
    expected = {cid: f"run-{cid}" for cid in ids}
    ws = current_workspace_id()
    key = SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY
    encoded = [base64.b64encode(bytes.fromhex(cid)).decode("ascii") for cid in ids]
    requests: list[list[Any]] = []

    def raw(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        params = body["params"]
        assert len(params) <= 100
        requests.append(params)
        cursor = backing.execute(body["sql"], params)
        results = {"columns": [col[0] for col in cursor.description], "rows": cursor.fetchall()}
        result = {"success": True, "results": results, "meta": {}}
        return httpx.Response(200, json={"success": True, "result": [result]})

    with closing(sqlite3.connect(":memory:")) as backing, respx.mock() as router:
        # Seed D1's wire representation directly so every HTTP request is a store read.
        table = SqlConversationLabel.__table__
        assert isinstance(table, sa.Table)
        backing.execute(str(sa.schema.CreateTable(table)))
        backing.executemany(
            "INSERT INTO conversation_labels "
            "(workspace_id, conversation_id, key, value, updated_at) VALUES (?, ?, ?, ?, 1)",
            [(ws, wire_id, key, expected[cid]) for cid, wire_id in zip(ids, encoded, strict=True)],
        )
        router.post(f"{base}/raw").mock(side_effect=raw)
        engine = sa.create_engine(label_uri)
        with (
            _store_with_label_engine(db_uri, label_uri, engine) as store,
            serving_features(set()) as active,
        ):
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            # The unbounded path can only serve as an oracle in D1-sized batches.
            off = store.initial_run_ids(ids[:98]) | store.initial_run_ids(ids[98:])
            assert off == expected
            requests.clear()
            active.add(Feature.BOUNDED_STORE_READS_P1)
            assert store.initial_run_ids(ids) == off
        assert [len(params) for params in requests] == [100, 9]
        assert [len(params[1:-1]) for params in requests] == [98, 7]
        assert requests == [[ws, *encoded[:98], key], [ws, *encoded[98:], key]]


def test_bounded_summaries_chunks_pk_lookups_and_isolates_transactions(
    store: SessionPullRequestStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Bounded summaries chunks PK IN lists at 200, pins PRIMARY, and bounds transactions."""
    from sqlalchemy import event, insert
    from sqlalchemy.exc import StatementError

    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.db.utils import (
        create_small_pool_engine,
        get_or_create_engine,
        shared_read_scope,
    )

    engine = get_or_create_engine(db_uri)
    ws = current_workspace_id()

    def _doc(idx: int) -> str | None:
        kind = idx % 5
        if kind == 0:
            return None
        if kind == 1:
            return '{"prs": "corrupt"}'
        entry1 = session_pull_request_store._new_entry(
            _report(f"https://github.com/example/r/pull/{idx + 1}", last_seen_at=200.0)
        )
        entry2 = session_pull_request_store._new_entry(
            _report(f"https://github.com/example/r/pull/{idx + 1001}", last_seen_at=100.0)
        )
        return session_pull_request_store._encode(
            session_pull_request_store._Document(
                synced_at=10.0 if kind in (2, 4) else None,
                prs=() if kind == 2 else (entry1, entry2),
            )
        )

    known_ids = [f"{idx + 1:032x}" for idx in range(450)]
    missing_ids = [f"{idx + 1:032x}" for idx in range(450, 510)]
    meta_rows = [
        {"workspace_id": ws, "id": cid, "kind": 1, "pull_requests": _doc(idx)}
        for idx, cid in enumerate(known_ids)
    ] + [
        {"workspace_id": ws + 1, "id": cid, "kind": 1, "pull_requests": _doc(4)}
        for cid in known_ids[:15]
    ]
    with engine.begin() as conn:
        conn.execute(insert(SqlConversationMetadata), meta_rows)

    def _capture(fn: Any) -> tuple[dict[str, Any], list[tuple[str, Any]], list[str]]:
        stmts: list[tuple[str, Any]] = []
        txns: list[str] = []

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            if "FROM omnigent_conversation_metadata" in stmt:
                stmts.append((stmt, params))

        def _on_begin(_conn: Any) -> None:
            txns.append("begin")

        def _on_end(_conn: Any) -> None:
            txns.append("end")

        event.listen(engine, "before_cursor_execute", _on_exec)
        event.listen(engine, "begin", _on_begin)
        event.listen(engine, "rollback", _on_end)
        event.listen(engine, "commit", _on_end)
        try:
            res = fn()
        finally:
            event.remove(engine, "before_cursor_execute", _on_exec)
            event.remove(engine, "begin", _on_begin)
            event.remove(engine, "rollback", _on_end)
            event.remove(engine, "commit", _on_end)
        return res, stmts, txns

    def _in_count(sql: str, params: Any) -> int:
        assert "omnigent_conversation_metadata.id IN (" in sql, sql
        return len(params) - 1

    alias_ids = [
        str(uuid.UUID(known_ids[3])),
        f"conv_{known_ids[4]}",
        known_ids[3],
        known_ids[4],
    ]
    whitespace_malformed = [" " * 32, " " * 30 + "ab"]
    cases = [
        ("empty", []),
        ("one", known_ids[:1]),
        ("exact_200", known_ids[:200]),
        ("over_200", known_ids[:201]),
        ("510_with_missing", known_ids + missing_ids),
        ("duplicates_and_aliases", known_ids + known_ids[:100] + alias_ids),
        ("whitespace_malformed_alone", whitespace_malformed),
        ("whitespace_malformed_mixed", [known_ids[3], *whitespace_malformed]),
    ]

    def _bound_id_hex(params: Any) -> list[str]:
        vals = params.values() if isinstance(params, dict) else params
        out: list[str] = []
        for v in vals:
            raw = getattr(v, "obj", v)
            if isinstance(raw, (bytes, bytearray, memoryview)):
                out.append(bytes(raw).hex())
            elif isinstance(raw, uuid.UUID):
                out.append(raw.hex)
            elif isinstance(raw, str):
                out.append(raw.replace("-", "").lower())
        return out

    with serving_features(set()) as active:
        for label, ids in cases:
            active.discard(Feature.BOUNDED_STORE_READS)
            off_res, off_stmts, _ = _capture(lambda ids=ids: store.summaries(ids))
            active.add(Feature.BOUNDED_STORE_READS)
            on_res, on_stmts, _ = _capture(lambda ids=ids: store.summaries(ids))
            assert on_res == off_res, label
            if not ids:
                assert off_stmts == [] and on_stmts == []
                continue
            assert len(off_stmts) == 1 and "FORCE INDEX" not in off_stmts[0][0]
            assert all(_in_count(s, p) <= 200 for s, p in on_stmts), label
            if label == "duplicates_and_aliases":
                assert [_in_count(s, p) for s, p in on_stmts] == [200, 200, 50]
                all_bound = [h for _, p in on_stmts for h in _bound_id_hex(p)]
                assert len(all_bound) == 450
                assert all_bound == sorted(set(all_bound))
            if engine.dialect.name == "mysql":
                assert all("FORCE INDEX (PRIMARY)" in s for s, _ in on_stmts), label

        # Ordinary invalid non-UUID string raises identically with flag off and on.
        active.discard(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError):
            store.summaries(["not-a-uuid"])
        active.add(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError):
            store.summaries(["not-a-uuid"])

        # Workspace isolation parity.
        with workspace_scope(ws + 1):
            active.add(Feature.BOUNDED_STORE_READS)
            other_ws = store.summaries(known_ids[:30])
            assert set(other_ws) == set(known_ids[:15])

        # Multi-chunk call inside warmed shared_read_scope() releases ambient checkout first
        # and executes each 200-key chunk in its own strictly sequential DB transaction.
        active.add(Feature.BOUNDED_STORE_READS)
        with shared_read_scope():
            assert store.read(known_ids[0]) is not None
            _, multi_stmts, multi_txns = _capture(lambda: store.summaries(known_ids + missing_ids))
            assert store.read(known_ids[0]) is not None
        assert len(multi_stmts) == 3
        assert [_in_count(s, p) for s, p in multi_stmts] == [200, 200, 110]
        assert multi_txns == ["end"] + ["begin", "end"] * 3

        # Cloudflare D1 caps single-statement binds at 100 (workspace_id + <=99 ids).
        if engine.dialect.name == "sqlite":
            with monkeypatch.context() as d1_mp:
                d1_mp.setattr(engine.dialect, "name", "cloudflare_d1")
                d1_res, d1_stmts, _ = _capture(lambda: store.summaries(known_ids[:150]))
            assert len(d1_stmts) == 2
            assert all(len(p) <= 100 for _, p in d1_stmts)
            assert len(d1_res) == 150

        # Finite-pool regression: register a real 1-connection pool in the engine cache so
        # SessionPullRequestStore constructs through the real get_or_create_engine path untouched.
        finite_uri = f"sqlite:///{tmp_path / 'finite_pr_summaries.db'}"
        finite_engine = create_small_pool_engine(finite_uri, pool_size=1, pool_timeout=1)
        prev_engine = db_utils._engine_cache.get(finite_uri)
        db_utils._engine_cache[finite_uri] = finite_engine
        try:
            finite_store = SessionPullRequestStore(finite_uri)
            with finite_engine.begin() as conn:
                conn.execute(insert(SqlConversationMetadata), meta_rows[:205])
            with shared_read_scope():
                assert finite_store.read(known_ids[0]) is not None
                f_res = finite_store.summaries(known_ids[:205])
                assert len(f_res) == 205
                assert finite_store.read(known_ids[0]) is not None
        finally:
            if prev_engine is None:
                db_utils._engine_cache.pop(finite_uri, None)
            else:
                db_utils._engine_cache[finite_uri] = prev_engine
            finite_engine.dispose()
