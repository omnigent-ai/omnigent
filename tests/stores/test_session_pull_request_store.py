"""Tests for :class:`SessionPullRequestStore` against a migrated SQLite database."""

from __future__ import annotations

import json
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


def test_bounded_summaries_chunks_pk_lookups_and_isolates_transactions(
    store: SessionPullRequestStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Bounded summaries chunks PK IN lists at 200, pins PRIMARY, and bounds transactions."""
    import uuid

    from sqlalchemy import event, insert
    from sqlalchemy.exc import StatementError

    from omnigent.db import utils as db_utils
    from omnigent.db.db_models import (
        SqlConversationMetadata,
        current_workspace_id,
        workspace_scope,
    )
    from omnigent.db.utils import (
        create_small_pool_engine,
        get_or_create_engine,
        shared_read_scope,
    )
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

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


@pytest.mark.parametrize(
    ("count", "chunks"),
    [(0, []), (1, [1]), (199, [199]), (200, [200]), (201, [200, 1]), (450, [200, 200, 50])],
)
def test_read_many_p2_chunk_boundaries_and_sql_budget(
    store: SessionPullRequestStore, count: int, chunks: list[int]
) -> None:
    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.session_pull_request_store import (
        SessionPullRequests,
        _Document,
        _encode,
        _new_entry,
    )
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    ids = [f"{index + 1:032x}" for index in range(count)]
    expected = {}
    rows = []
    for index, cid in enumerate(ids):
        entries = [
            _new_entry(_report(f"https://github.com/example/repo/pull/{2 * index + offset + 1}"))
            for offset in range((index + 2) % 3)
        ]
        synced = index % 2 == 0
        expected[cid] = SessionPullRequests(entries=entries, synced=synced)
        doc = _Document(prs=tuple(entries), synced_at=100.0 if synced else None)
        rows.append({"id": cid, "pull_requests": _encode(doc) if entries or synced else None})
    if rows:
        with store._engine.begin() as conn:
            conn.execute(sa.insert(SqlConversationMetadata), rows)

    bound_ids: list[list[str]] = []

    def capture(_conn: Any, _cursor: Any, sql: str, params: Any, *_args: Any) -> None:
        if "FROM omnigent_conversation_metadata" in sql:
            assert "omnigent_conversation_metadata.id IN (" in sql
            values = list(params.values()) if isinstance(params, dict) else params
            assert current_workspace_id() in values
            bound_ids.append(
                [
                    bytes(getattr(value, "obj", value)).hex()
                    for value in values
                    if not isinstance(value, int)
                ]
            )

    requested = ids[::-1]
    with serving_features(set()) as active:
        with recorded_statements(engines=[sa.Engine], own_work_only=True) as off_sql:
            legacy = store.read_many(requested)
        assert legacy == expected
        assert all("FORCE INDEX" not in sql.upper() for sql in off_sql)
        # Managed SQLite sessions also issue connection setup PRAGMAs.
        reads = [sql for sql in off_sql if not sql.lstrip().upper().startswith("PRAGMA")]
        assert len(reads) == int(bool(ids))
        if ids:
            assert reads[0].lstrip().upper().startswith("SELECT")
            assert "FROM omnigent_conversation_metadata" in reads[0]

        active.add(Feature.BOUNDED_STORE_READS_P2)
        sa.event.listen(store._engine, "before_cursor_execute", capture)
        try:
            with recorded_statements(engines=[sa.Engine], own_work_only=True) as on_sql:
                assert store.read_many(requested) == legacy
        finally:
            sa.event.remove(store._engine, "before_cursor_execute", capture)
    if not ids:
        assert off_sql == on_sql == []
    assert [len(batch) for batch in bound_ids] == chunks
    assert [cid for batch in bound_ids for cid in batch] == ids


def test_read_many_p2_aliases_and_workspace_isolation(store: SessionPullRequestStore) -> None:
    from uuid import UUID

    from omnigent.db.db_models import (
        SqlConversationMetadata,
        current_workspace_id,
        workspace_scope,
    )
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    workspace = current_workspace_id()
    with store._engine.begin() as conn:
        conn.execute(
            sa.insert(SqlConversationMetadata),
            [{"workspace_id": workspace + 1, "id": cid} for cid in (SESSION, MISSING)],
        )
    store.apply_report(SESSION, [_report(A)], complete=True)
    with workspace_scope(workspace + 1):
        store.apply_report(SESSION, [_report(B)])

    # Exactly 200 distinct keys. Alternate spellings straddle the raw input boundary.
    unknown = [f"{index:032x}" for index in range(197)]
    ids = [
        SESSION.upper(),
        str(UUID(OTHER)).upper(),
        *unknown,
        MISSING,
        SESSION,
        f"conv_{SESSION}",
        str(UUID(SESSION)),
        SESSION.upper(),
    ]
    with serving_features(set()) as active:
        for ws, second, url in [(workspace, OTHER, A), (workspace + 1, MISSING, B)]:
            with workspace_scope(ws):
                active.discard(Feature.BOUNDED_STORE_READS_P2)
                legacy = store.read_many(ids)
                assert set(legacy) == {SESSION, second}
                assert [entry.url for entry in legacy[SESSION].entries] == [url]
                assert legacy[second].entries == []
                active.add(Feature.BOUNDED_STORE_READS_P2)
                with recorded_statements(engines=[store._engine]) as statements:
                    assert store.read_many(ids) == legacy
                selects = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
                assert len(selects) == 1


def test_read_many_p2_malformed_ids_and_strict_decoding(store: SessionPullRequestStore) -> None:
    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.session_pull_request_store import SessionPullRequests
    from omnigent.util.uuid import InvalidUuidError
    from tests._helpers.import_host_harness import serving_features
    from tests._helpers.statements import recorded_statements

    store.apply_report(SESSION, [_report(A)])
    with store._engine.begin() as conn:
        conn.execute(
            sa.update(SqlConversationMetadata)
            .where(
                SqlConversationMetadata.workspace_id == current_workspace_id(),
                SqlConversationMetadata.id == OTHER,
            )
            .values(pull_requests='{"prs": "unreadable"}')
        )
    # Short binary values accepted by bytes.fromhex must remain misses, not UUIDs.
    whitespace = [" " * 32, " " * 30 + "ab"]
    first_chunk = [f"{index:032x}" for index in range(199)] + [SESSION]
    expected = {SESSION: store.read(SESSION), OTHER: SessionPullRequests(entries=[], synced=False)}
    with serving_features(set()) as active:
        for enabled in (False, True):
            if enabled:
                active.add(Feature.BOUNDED_STORE_READS_P2)
            with recorded_statements(engines=[store._engine]) as statements:
                assert store.read_many(whitespace) == {}
            assert any("omnigent_conversation_metadata.id IN (" in sql for sql in statements)
            assert store.read_many([*first_chunk, OTHER, *whitespace]) == expected
            with pytest.raises(UnreadablePullRequestsError):
                store.read_many([*first_chunk, OTHER], strict=True)
            for ids in (["not-a-uuid"], [*first_chunk, "not-a-uuid"]):
                with pytest.raises(sa.exc.StatementError) as error:
                    store.read_many(ids)
                assert isinstance(error.value.orig, InvalidUuidError)


def test_read_many_p2_releases_warmed_single_connection_pool(
    db_uri: str, store: SessionPullRequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db import utils as db_utils
    from omnigent.db.utils import create_small_pool_engine, shared_read_scope
    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    store.apply_report(SESSION, [_report(A)])
    store.apply_report(OTHER, [_report(B)])
    ids = [SESSION, *(f"5{index:031x}" for index in range(399)), OTHER]
    engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
    try:
        with monkeypatch.context() as patch:
            patch.setitem(db_utils._engine_cache, db_utils.normalize_database_url(db_uri), engine)
            reader = SessionPullRequestStore(db_uri)
        assert reader._engine is engine
        events: list[str] = []
        sa.event.listen(engine, "checkout", lambda *_: events.append("checkout"))
        sa.event.listen(engine, "checkin", lambda *_: events.append("checkin"))
        with serving_features(set()) as active, shared_read_scope():
            assert reader.read(SESSION) is not None
            legacy = reader.read_many(ids)
            assert set(legacy) == {SESSION, OTHER}
            assert events == ["checkout"]
            active.add(Feature.BOUNDED_STORE_READS_P2)
            assert reader.read_many(ids) == legacy
            assert events == ["checkout", "checkin"] * 4
            assert reader.read(OTHER) == legacy[OTHER]
        assert events == ["checkout", "checkin"] * 5
    finally:
        engine.dispose()


def test_read_many_p2_mysql_hint_and_sqlite_primary_key_plan(
    store: SessionPullRequestStore,
) -> None:
    from sqlalchemy.dialects import mysql

    from omnigent.server.feature_flags import Feature
    from tests._helpers.import_host_harness import serving_features

    queries: list[tuple[str, Any, str]] = []

    def capture(_conn: Any, _cur: Any, sql: str, params: Any, context: Any, _many: bool) -> None:
        if "FROM omnigent_conversation_metadata" in sql:
            mysql_sql = str(context.compiled.statement.compile(dialect=mysql.dialect()))
            queries.append((sql, params, mysql_sql))

    ids = [SESSION, *(f"{index:032x}" for index in range(200))]
    sa.event.listen(store._engine, "before_cursor_execute", capture)
    try:
        with serving_features(set()) as active:
            legacy = store.read_many(ids)
            assert len(queries) == 1
            assert "FORCE INDEX" not in queries.pop()[2]
            active.add(Feature.BOUNDED_STORE_READS_P2)
            assert store.read_many(ids) == legacy
    finally:
        sa.event.remove(store._engine, "before_cursor_execute", capture)

    assert len(queries) == 2
    with store._engine.connect() as conn:
        for sql, params, mysql_sql in queries:
            assert "FROM omnigent_conversation_metadata FORCE INDEX (PRIMARY)" in mysql_sql
            if conn.dialect.name == "sqlite":
                assert "FORCE INDEX" not in sql
                plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params).scalars(-1).all()
                assert len(plan) == 1
                assert "SEARCH omnigent_conversation_metadata USING INDEX" in plan[0]
                assert "sqlite_autoindex_omnigent_conversation_metadata_" in plan[0]
                assert "(workspace_id=? AND id=?)" in plan[0]


def test_read_many_p2_d1_raw_bind_budget(
    store: SessionPullRequestStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3
    from base64 import b64encode
    from contextlib import closing

    import httpx
    import respx
    from sqlalchemy_cloudflare_d1.dialect import CloudflareD1Dialect

    from omnigent.db import utils as db_utils
    from omnigent.db.db_models import SqlConversationMetadata, current_workspace_id
    from omnigent.server.feature_flags import Feature
    from omnigent.stores.session_pull_request_store import _Document, _encode, _new_entry
    from tests._helpers.import_host_harness import serving_features

    ids = [f"{index + 1:032x}" for index in range(105)]
    documents = {
        ids[98]: _encode(_Document(prs=(_new_entry(_report(A)),))),
        ids[99]: _encode(_Document(prs=(_new_entry(_report(B)),), synced_at=100.0)),
    }
    with store._engine.begin() as conn:
        conn.execute(
            sa.insert(SqlConversationMetadata),
            [{"id": cid, "pull_requests": documents.get(cid)} for cid in ids],
        )
    with serving_features(set()):
        legacy = store.read_many(ids)
    assert set(legacy) == set(ids)

    # Use the unbounded baseline above so even the first D1 request respects the bind cap.
    base_url = "http://d1.test/db"
    monkeypatch.setenv("CF_D1_BASE_URL", base_url)
    uri = "cloudflare_d1://acct:token@db"
    workspace = current_workspace_id()
    batches: list[list[Any]] = []
    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
    ):
        backing.execute(
            "CREATE TABLE omnigent_conversation_metadata "
            "(workspace_id INTEGER, id TEXT, pull_requests TEXT, PRIMARY KEY (workspace_id, id))"
        )
        # The D1 dialect sends binary UUIDs and compressed PR documents as base64 text.
        rows = []
        for cid in ids:
            doc = compression.encode(documents.get(cid))
            rows.append(
                (
                    workspace,
                    b64encode(bytes.fromhex(cid)).decode("ascii"),
                    b64encode(doc).decode("ascii") if doc is not None else None,
                )
            )
        backing.executemany("INSERT INTO omnigent_conversation_metadata VALUES (?, ?, ?)", rows)

        def raw(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            params = body.get("params", [])
            assert len(params) <= 100
            batches.append(params)
            cursor = backing.execute(body["sql"], params)
            results = {
                "columns": [col[0] for col in cursor.description],
                "rows": cursor.fetchall(),
            }
            return httpx.Response(
                200, json={"success": True, "result": [{"success": True, "results": results}]}
            )

        router.post(f"{base_url}/raw").mock(side_effect=raw)
        engine = sa.create_engine(uri)
        try:
            assert isinstance(engine.dialect, CloudflareD1Dialect)
            with monkeypatch.context() as patch:
                patch.setitem(db_utils._engine_cache, uri, engine)
                reader = SessionPullRequestStore(uri)
            with serving_features({Feature.BOUNDED_STORE_READS_P2}):
                assert reader.read_many(ids) == legacy
        finally:
            engine.dispose()
    assert [len(params) for params in batches] == [100, 7]
    assert all(params[0] == workspace for params in batches)
    assert [len(params[1:]) for params in batches] == [99, 6]
