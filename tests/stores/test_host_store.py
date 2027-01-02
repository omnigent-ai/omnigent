"""Host registration and session cleanup preserve bindings across retries and replacement races."""

from __future__ import annotations

import asyncio
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import pytest
from sqlalchemy import delete as sql_delete
from sqlalchemy import event, insert, update
from sqlalchemy.engine import ExecutionContext
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import account_authority_scope
from omnigent.db.db_models import (
    SqlHost,
    SqlPreference,
    SqlUser,
    current_workspace_id,
    workspace_scope,
)
from omnigent.db.enum_codecs import encode_host_status
from omnigent.db.utils import get_or_create_engine, now_epoch, run_write_transaction
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.feature_flags import Feature
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import (
    HOST_LIVENESS_TTL_S,
    MANAGED_RESUME_LEASE,
    Host,
    HostNameConflictError,
    HostStore,
    host_is_live,
)
from tests._helpers.import_host_harness import serving_features


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["ordinary", "subtree", "legacy-store", "cancel-notify", "cancel-delete"]
)
async def test_delete_hooks_preserve_ordinary_sessions_and_committed_results(db_uri, scenario):
    # Real deletion pins SQL parity and cancellation after commits across database dialects.
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests._helpers.statements import recorded_statements

    class LegacyStore(SqlAlchemyConversationStore):
        def __init__(self):
            template = SqlAlchemyConversationStore(db_uri)
            self.__dict__.update(
                {key: value for key, value in vars(template).items() if key != "_delete_hooks"}
            )

    store = LegacyStore() if scenario == "legacy-store" else SqlAlchemyConversationStore(db_uri)
    if scenario == "cancel-notify":
        started, resume = threading.Event(), threading.Event()
        notified = []

        def hook(deleted):
            started.set()
            assert resume.wait(15)
            notified.extend(deleted)

        store.on_delete(hook)
        root = store.create_conversation(labels={PROJECT_IDENTITY_LABEL_KEY: "a" * 32})
        task = asyncio.create_task(store.delete_conversation(root.id))
        try:
            assert await asyncio.to_thread(started.wait, 15)
            assert store.get_conversation(root.id) is None
            task.cancel()
            resume.set()
            assert await task is True
            assert [item.id for item in notified] == [root.id]
        finally:
            resume.set()
            await asyncio.gather(task, return_exceptions=True)
        return
    if scenario == "cancel-delete":
        # Cancelled while the worker is still deleting: the delete completes and
        # its hooks run, and the caller gets the delete's result.
        started, resume = threading.Event(), threading.Event()
        notified = []
        store.on_delete(notified.extend)
        root = store.create_conversation(labels={PROJECT_IDENTITY_LABEL_KEY: "a" * 32})
        delete_journals = store._delete_session_journals

        def blocked_journal_delete(conversation_ids):
            started.set()
            assert resume.wait(15)
            delete_journals(conversation_ids)

        store._delete_session_journals = blocked_journal_delete
        task = asyncio.create_task(store.delete_conversation(root.id))
        try:
            assert await asyncio.to_thread(started.wait, 15)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            assert notified == []
            resume.set()
            assert await task is True
            assert store.get_conversation(root.id) is None
            assert [item.id for item in notified] == [root.id]
        finally:
            resume.set()
            await asyncio.gather(task, return_exceptions=True)
        return
    statements = []
    notified = []
    for hooked in (False, True):
        root = store.create_conversation()
        if scenario == "subtree":
            store.create_conversation(parent_conversation_id=root.id)
        unregister = store.on_delete(notified.extend) if hooked else lambda: None
        try:
            with recorded_statements(engines=[store._engine, store._conv_engine]) as sql:
                assert await store.delete_conversation(root.id)
        finally:
            unregister()
        statements.append(sql)
        await asyncio.sleep(0)
    assert not notified

    def normalized(sql):
        plain = sql.replace('"', "").replace("`", "")
        if plain.lstrip().upper().startswith("SELECT") and "conversation_labels.key" in plain:
            return "existing origin/role label capture"
        return sql

    assert list(map(normalized, statements[0])) == list(map(normalized, statements[1]))


@pytest.fixture()
def host_store(db_uri: str) -> HostStore:
    """
    Host store backed by the per-test SQLite database.

    :param db_uri: SQLite URI from the shared ``db_uri`` fixture.
    :returns: A :class:`HostStore` instance.
    """
    return HostStore(db_uri)


def _set_updated_at(db_uri: str, host_id: str, value: int) -> None:
    """Force a host row's ``updated_at`` to an exact epoch value.

    Lets a test stand a host's last-seen at a precise distance from
    ``now`` to probe the liveness freshness boundary, without sleeping.

    :param db_uri: SQLite URI shared with the store under test.
    :param host_id: Host whose timestamp to set.
    :param value: Unix epoch seconds to write into ``updated_at``.
    """
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.execute(update(SqlHost).where(SqlHost.host_id == host_id).values(updated_at=value))
        session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("archived", [False, True, "batches"])
@pytest.mark.parametrize("split_database", [False, True])
async def test_session_delete_keeps_shared_sandbox_until_last_binding(
    host_store: HostStore, db_uri: str, archived: bool | str, split_database, tmp_path, monkeypatch
) -> None:
    host_id = uuid.uuid4().hex
    host_store.register_managed_host(
        host_id=host_id,
        name="shared",
        user_id="alice",
        token="shared-token",
        provider="modal",
        sandbox_id="shared-sandbox",
        token_expires_at=now_epoch() + 1000,
    )
    ap_uri = f"sqlite:///{tmp_path / 'messages.db'}" if split_database else None
    conversations = SqlAlchemyConversationStore(db_uri, ap_uri)
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    captured = []
    conversations.on_delete(captured.extend)
    first = conversations.create_conversation(
        host_id=host_id,
        workspace="/work",
        labels={PROJECT_IDENTITY_LABEL_KEY: "a" * 32, **{f"unrelated-{i}": "x" for i in range(7)}},
    )
    other = conversations.create_conversation(host_id=host_id, workspace="/work")
    if archived == "batches":
        # Metadata deletion commits each bounded batch separately.
        from omnigent.stores.conversation_store import sqlalchemy_store

        monkeypatch.setattr(sqlalchemy_store, "_DELETE_METADATA_BATCH_SIZE", 2)
        monkeypatch.setattr(sqlalchemy_store, "_DELETE_LABEL_BATCH_SIZE", 2)
        for _ in range(4):
            conversations.create_conversation(
                parent_conversation_id=first.id, host_id=host_id, workspace="/work"
            )
        committed, pending = [], {}
        capture_sizes = []

        def record_capture(_connection, _cursor, statement, _parameters, context, _many):
            plain = statement.replace('"', "").replace("`", "")
            if statement.startswith("SELECT") and "conversation_labels.key" in plain:
                capture_sizes.append(
                    sum(
                        name.startswith("conversation_id_")
                        for name in context.compiled_parameters[0]
                    )
                )

        def record_delete(connection, cursor, statement, *_args):
            if statement.startswith("DELETE FROM omnigent_conversation_metadata"):
                pending[connection] = pending.get(connection, 0) + cursor.rowcount

        def record_commit(connection):
            removed = pending.pop(connection, 0)
            if removed:
                committed.append(removed)

        event.listen(conversations._engine, "after_cursor_execute", record_delete)
        event.listen(conversations._engine, "commit", record_commit)
        event.listen(conversations._conv_engine, "before_cursor_execute", record_capture)
        try:
            assert await conversations.delete_conversation(first.id)
        finally:
            event.remove(conversations._engine, "after_cursor_execute", record_delete)
            event.remove(conversations._engine, "commit", record_commit)
            event.remove(conversations._conv_engine, "before_cursor_execute", record_capture)
        assert committed == [2, 2, 1]
        assert capture_sizes == [2, 2, 1]
        assert len(captured) == 5
        assert conversations.get_conversation(other.id) is not None
        return
    if archived:
        conversations.update_conversation(other.id, archived=True)
    snapshot = host_store.get_host(host_id)
    assert snapshot is not None
    assert host_store.delete_host(host_id, keep_if_bound=True, expected_host=snapshot) is None
    from tests._helpers.statements import recorded_statements

    with recorded_statements(engines=[conversations._conv_engine]) as statements:
        assert await conversations.delete_conversation(first.id)
    # Full conversation/key predicates bound capture despite unlimited unrelated labels.
    captures = [
        sql
        for sql in statements
        if "SELECT" in sql and "conversation_labels.key" in sql.replace("`", "").replace('"', "")
    ]
    assert captures and all(
        any(
            predicate in sql.replace("`", "").replace('"', "")
            for predicate in ("conversation_labels.key IN (", "conversation_labels.key =")
        )
        for sql in captures
    )
    assert len(captured) == 1 and captured[0].labels == {PROJECT_IDENTITY_LABEL_KEY: "a" * 32}
    assert host_store.get_host(host_id) is not None
    assert conversations.get_conversation(other.id).host_id == host_id
    assert await conversations.delete_conversation(other.id, preserve_host_binding=host_id)
    assert conversations.get_conversation(other.id) is None
    assert host_store.delete_host(host_id, keep_if_bound=True) is None
    with pytest.raises(OmnigentError, match="must reuse its host"):
        conversations.create_conversation(
            conversation_id=other.id, workspace="/wrong-host", labels={"rejected": "1"}
        )
    assert conversations.get_conversation(other.id) is None
    conversations.create_conversation(
        conversation_id=other.id, host_id=host_id, workspace="/replacement"
    )
    assert "rejected" not in conversations.get_conversation(other.id).labels
    assert host_store.resolve_launch_token(host_id, "shared-token") is not None
    assert await conversations.delete_conversation(other.id)
    assert host_store.get_host(host_id) is None
    pending = host_store.get_host(host_id, include_deleted=True)
    assert pending is not None and pending.deleted_at is not None
    assert pending.sandbox_id == "shared-sandbox"
    from omnigent.stores.conversation_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "_DELETE_LABEL_BATCH_SIZE", 2)
    deleted_labels = []

    def capture_cleanup(_connection, cursor, statement, _parameters, _context, _many):
        if statement.startswith("DELETE FROM conversation_labels"):
            deleted_labels.append(cursor.rowcount)

    event.listen(conversations._conv_engine, "after_cursor_execute", capture_cleanup)
    try:
        with pytest.raises(OmnigentError, match="being deleted"):
            conversations.create_conversation(
                conversation_id=first.id,
                host_id=host_id,
                workspace="/work",
                labels={f"label-{index}": "1" for index in range(7)},
            )
    finally:
        event.remove(conversations._conv_engine, "after_cursor_execute", capture_cleanup)
    assert deleted_labels == [2, 2, 2, 1]
    assert conversations.get_conversation(first.id) is None


@pytest.mark.parametrize("split_database", [False, True])
@pytest.mark.parametrize("uploaded_agent", [False, True])
def test_last_session_delete_races_new_binding(
    tmp_path, split_database, uploaded_agent, monkeypatch
):
    from omnigent.stores.conversation_store import sqlalchemy_store

    monkeypatch.setattr(sqlalchemy_store, "_DELETE_METADATA_BATCH_SIZE", 2)
    uri = f"sqlite:///{tmp_path / 'metadata.db'}"
    conversations = SqlAlchemyConversationStore(
        uri, f"sqlite:///{tmp_path / 'messages.db'}" if split_database else None
    )
    hosts = HostStore(uri)
    host_id = uuid.uuid4().hex
    hosts.register_managed_host(
        host_id=host_id,
        name="shared",
        user_id="alice",
        token="shared-token",
        provider="modal",
        sandbox_id="shared-sandbox",
        token_expires_at=now_epoch() + 1000,
    )
    first = conversations.create_conversation(host_id=host_id, workspace="/work")
    for _ in range(3):
        conversations.create_conversation(
            parent_conversation_id=first.id, host_id=host_id, workspace="/work"
        )
    barrier = threading.Barrier(2)
    batches = 0

    def observe_batches(maker, operation, write):
        nonlocal batches
        result = run_write_transaction(maker, operation, write)
        if operation == "delete_conversation_metadata":
            batches += 1
            if batches == 1:
                assert hosts.get_host(host_id) is not None
                barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(sqlalchemy_store, "run_write_transaction", observe_batches)

    def admit(*, race=True):
        if race:
            barrier.wait(timeout=5)
        try:
            if uploaded_agent:
                return conversations.create_session_with_agent(
                    agent_id=uuid.uuid4().hex,
                    agent_description=None,
                    agent_name="new",
                    agent_bundle_location="/tmp/test-bundle",
                    host_id=host_id,
                    workspace="/work",
                    labels={"test": "1"},
                ).conversation.id
            return conversations.create_conversation(
                host_id=host_id, workspace="/work", labels={"test": "1"}
            ).id
        except OmnigentError as exc:
            assert exc.code == ErrorCode.CONFLICT
            return None

    def remove():
        assert asyncio.run(conversations.delete_conversation(first.id))

    with ThreadPoolExecutor(max_workers=2) as pool:
        admitted = pool.submit(admit)
        removed = pool.submit(remove)
        survivor = admitted.result(timeout=15)
        removed.result(timeout=15)
    assert batches == 2
    remaining = conversations.list_conversations(limit=10).data
    assert [row.id for row in remaining] == ([survivor] if survivor else [])
    if survivor:
        assert hosts.get_host(host_id) is not None
        assert hosts.resolve_launch_token(host_id, "shared-token") is not None
        assert asyncio.run(conversations.delete_conversation(survivor))
    assert hosts.get_host(host_id) is None
    assert admit(race=False) is None
    assert conversations.list_conversations(limit=10).data == []


def test_mysql_teardown_observes_binding_committed_after_snapshot(db_uri: str) -> None:
    engine = get_or_create_engine(db_uri)
    if engine.dialect.name != "mysql":
        pytest.skip("Requires MySQL REPEATABLE READ snapshots")
    hosts = HostStore(db_uri)
    host_id = uuid.uuid4().hex
    hosts.register_managed_host(
        host_id=host_id,
        name="shared",
        user_id="alice",
        token="shared-token",
        provider="modal",
        sandbox_id="shared-sandbox",
        token_expires_at=now_epoch() + 1000,
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    first = conversations.create_conversation(host_id=host_id, workspace="/work")
    admitted = []

    def admit_after_snapshot(connection, cursor, statement, parameters, context, executemany):
        if "SELECT DISTINCT omnigent_conversation_metadata.host_id" in statement and not admitted:
            assert connection.get_isolation_level() == "REPEATABLE READ"
            admitted.append(conversations.create_conversation(host_id=host_id, workspace="/work"))

    event.listen(engine, "after_cursor_execute", admit_after_snapshot)
    try:
        assert asyncio.run(conversations.delete_conversation(first.id))
    finally:
        event.remove(engine, "after_cursor_execute", admit_after_snapshot)
    assert len(admitted) == 1
    assert conversations.get_conversation(admitted[0].id).host_id == host_id
    assert hosts.get_host(host_id).sandbox_id == "shared-sandbox"
    assert hosts.resolve_launch_token(host_id, "shared-token") is not None


def test_automatic_cleanup_cannot_delete_replacement_generation(
    host_store: HostStore,
) -> None:
    host_id = uuid.uuid4().hex
    stale = host_store.register_managed_host(
        host_id=host_id,
        name="shared",
        user_id="alice",
        token="old-token",
        provider="modal",
        sandbox_id="old",
        token_expires_at=now_epoch() + 1000,
    )
    host_store.replace_managed_host_sandbox(
        host_id=host_id,
        user_id="alice",
        token="replacement-token",
        provider="modal",
        sandbox_id="replacement",
        token_expires_at=now_epoch() + 1000,
    )
    assert host_store.delete_host(host_id, keep_if_bound=True, expected_host=stale) is None
    assert host_store.get_host(host_id).sandbox_id == "replacement"


@pytest.mark.parametrize("provider", [None, "kubernetes", "agent_sandbox", "modal", "lakebox"])
@pytest.mark.parametrize("saved_profile", [False, True])
@pytest.mark.parametrize("binding", ["unbound", "same-host", "transfer"])
def test_launch_admission_keeps_saved_profiles_on_managed_hosts(
    host_store: HostStore, db_uri: str, provider: str | None, saved_profile: bool, binding: str
) -> None:
    host_id, source_id = uuid.uuid4().hex, uuid.uuid4().hex
    if provider is None:
        host_store.upsert_on_connect(host_id, "laptop", "alice")
    else:
        host_store.register_managed_host(
            host_id=host_id,
            name="sandbox",
            user_id="alice",
            token="test-launch-token",
            provider=provider,
            sandbox_id="test-sandbox",
            token_expires_at=now_epoch() + 100,
        )
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(
        inference_snapshot={"runtime_config": {}} if saved_profile else None
    )
    if binding != "unbound":
        conversations.set_host_id(
            conv.id, host_id if binding == "same-host" else source_id, workspace="/tmp"
        )

    def admit() -> None:
        host_store.admit_launch(
            host_id,
            conv.id,
            "alice",
            None,
            allow_unbound=binding == "unbound",
            transfer_from_host_id=source_id if binding == "transfer" else None,
        )

    if saved_profile and provider is None:
        with pytest.raises(OmnigentError, match="saved sandbox inference profile") as error:
            admit()
        assert error.value.code == ErrorCode.INVALID_INPUT
    else:
        admit()


def test_upsert_creates_host_on_first_connect(
    host_store: HostStore,
) -> None:
    """
    Verify that upsert_on_connect inserts a new row when the host_id
    has never been seen before.

    If the host is missing from the DB after upsert, the INSERT path
    in upsert_on_connect is broken.
    """
    host = host_store.upsert_on_connect(
        host_id="bdda8ba7e34130318b54dd872eb160af",
        name="test-laptop",
        user_id="alice@example.com",
    )

    # Upsert returns the entity with all fields populated.
    assert host.host_id == "bdda8ba7e34130318b54dd872eb160af"
    assert host.name == "test-laptop"
    assert host.user_id == "alice@example.com"
    # New host is marked online immediately.
    assert host.status == "online"
    assert host.created_at > 0
    assert host.updated_at == host.created_at

    # Verify the row survives a fresh get.
    fetched = host_store.get_host("bdda8ba7e34130318b54dd872eb160af")
    assert fetched is not None
    assert fetched.host_id == "bdda8ba7e34130318b54dd872eb160af"
    assert fetched.name == "test-laptop"
    assert fetched.status == "online"


def test_upsert_updates_existing_host_on_reconnect(
    host_store: HostStore,
) -> None:
    """
    Verify that upsert_on_connect updates host_id, status, and
    updated_at when the same (owner, name) reconnects with a new
    host_id (user regenerated config.yaml).

    If the host_id is stale after the second upsert, the UPDATE
    path is broken.
    """
    host_store.upsert_on_connect(
        host_id="74d106ce261c29485a5dfb880a2cb15f",
        name="laptop",
        user_id="bob@example.com",
    )
    host_store.set_offline("74d106ce261c29485a5dfb880a2cb15f")
    updated = host_store.upsert_on_connect(
        host_id="ebfb0eac338c147444dc6dbf3f0503fc",
        name="laptop",
        user_id="bob@example.com",
    )

    assert updated.host_id == "ebfb0eac338c147444dc6dbf3f0503fc"
    assert updated.status == "online"


def test_known_host_rename_rejects_live_name_and_keeps_existing_row(host_store: HostStore) -> None:
    first_id, second_id = uuid.uuid4().hex, uuid.uuid4().hex
    host_store.upsert_on_connect(first_id, "desk", "alice@example.test")
    original = host_store.upsert_on_connect(second_id, "laptop", "alice@example.test")

    with pytest.raises(HostNameConflictError, match="already used by another host"):
        host_store.upsert_on_connect(second_id, "desk", "alice@example.test")

    assert host_store.get_host(second_id) == original
    assert host_store.get_host(first_id).name == "desk"
    renamed = host_store.upsert_on_connect(second_id, "tablet", "alice@example.test")
    assert renamed.name == "tablet"
    assert host_store.get_host(second_id).name == "tablet"


def test_known_host_reown_rejects_name_held_by_new_owner(host_store: HostStore) -> None:
    first_id, second_id = uuid.uuid4().hex, uuid.uuid4().hex
    host_store.upsert_on_connect(first_id, "desk", "alice@example.test")
    original = host_store.upsert_on_connect(second_id, "tablet", "bob@example.test")

    with pytest.raises(HostNameConflictError, match="already used by another host"):
        host_store.upsert_on_connect(
            second_id, "desk", "alice@example.test", allow_host_id_reown=True
        )

    assert host_store.get_host(second_id) == original


def test_new_host_rejects_name_held_by_tombstone(host_store: HostStore, db_uri: str) -> None:
    old_id, new_id = uuid.uuid4().hex, uuid.uuid4().hex
    host_store.upsert_on_connect(old_id, "retired", "alice@example.test")
    with Session(get_or_create_engine(db_uri)) as session:
        session.execute(
            update(SqlHost).where(SqlHost.host_id == old_id).values(deleted_at=now_epoch())
        )
        session.commit()

    with pytest.raises(HostNameConflictError, match="host being deleted"):
        host_store.upsert_on_connect(new_id, "retired", "alice@example.test")

    assert host_store.get_host(new_id) is None
    assert host_store.get_host(old_id, include_deleted=True).deleted_at is not None


def test_upsert_persists_configured_harnesses(host_store: HostStore) -> None:
    """
    Verify configured_harnesses is written on insert and read back
    with exact values through get_host.

    If the map doesn't survive the round trip, GET /v1/hosts serves
    no readiness data and the web picker never warns.
    """
    host_store.upsert_on_connect(
        host_id="e8d515c60f315ca35b4109564e238669",
        name="laptop",
        user_id="alice@example.com",
        configured_harnesses={"claude-sdk": True, "codex": "needs-auth"},
    )

    fetched = host_store.get_host("e8d515c60f315ca35b4109564e238669")
    assert fetched is not None
    # Exact equality: the False bit is the actionable "warn" value.
    assert fetched.configured_harnesses == {"claude-sdk": True, "codex": "needs-auth"}


def test_upsert_reconnect_overwrites_and_nulls_configured_harnesses(
    host_store: HostStore,
) -> None:
    """
    Verify a reconnect overwrites the stored map, and a reconnect
    without the map (older host build) resets it to None.

    If stale values survived a None reconnect, a host downgraded to a
    pre-readiness build would keep advertising obsolete bits forever.
    """
    host_store.upsert_on_connect(
        host_id="54e092213a38acc19cfd13ffb160a2b7",
        name="laptop2",
        user_id="alice@example.com",
        configured_harnesses={"codex": False},
    )
    # Reconnect with fresh values — the user ran `omnigent setup`.
    host_store.upsert_on_connect(
        host_id="54e092213a38acc19cfd13ffb160a2b7",
        name="laptop2",
        user_id="alice@example.com",
        configured_harnesses={"codex": True},
    )
    fetched = host_store.get_host("54e092213a38acc19cfd13ffb160a2b7")
    assert fetched is not None
    assert fetched.configured_harnesses == {"codex": True}

    # Reconnect without the map: back to unknown, not the stale value.
    host_store.upsert_on_connect(
        host_id="54e092213a38acc19cfd13ffb160a2b7",
        name="laptop2",
        user_id="alice@example.com",
    )
    fetched = host_store.get_host("54e092213a38acc19cfd13ffb160a2b7")
    assert fetched is not None
    assert fetched.configured_harnesses is None


def test_update_harness_readiness_replaces_live_map(host_store: HostStore) -> None:
    """A live tunnel refresh replaces readiness without reconnecting."""
    host_id = "6d86ee544f1d5b7068ac56f5927a5b5c"
    host_store.upsert_on_connect(
        host_id=host_id,
        name="laptop-live",
        user_id="alice@example.com",
        configured_harnesses={"pi": False},
    )

    host_store.update_harness_readiness(host_id, {"pi": True})

    fetched = host_store.get_host(host_id)
    assert fetched is not None
    assert fetched.configured_harnesses == {"pi": True}
    assert fetched.status == "online"


def test_malformed_configured_harnesses_column_reads_as_none(
    host_store: HostStore,
    db_uri: str,
) -> None:
    """
    Verify a corrupt configured_harnesses column value degrades to
    None instead of crashing host reads.

    Host listing must never 500 because of one bad advisory column —
    a JSONDecodeError here would take down GET /v1/hosts entirely.
    """
    host_store.upsert_on_connect(
        host_id="2da3abf4db79c0504dbda7b88dbf521d",
        name="laptop3",
        user_id="alice@example.com",
        configured_harnesses={"codex": True},
    )
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.execute(
            update(SqlHost)
            .where(SqlHost.host_id == "2da3abf4db79c0504dbda7b88dbf521d")
            .values(configured_harnesses="{not json")
        )
        session.commit()

    fetched = host_store.get_host("2da3abf4db79c0504dbda7b88dbf521d")
    assert fetched is not None
    assert fetched.configured_harnesses is None


def test_host_store_drops_unknown_harness_availability(
    host_store: HostStore,
    db_uri: str,
) -> None:
    """Persisted readiness maps retain only states supported by the wire contract."""
    host_id = "7c1e25b5bfa49cb0cfb4fb1ed86333fb"
    host_store.upsert_on_connect(
        host_id=host_id,
        name="laptop-readiness",
        user_id="alice@example.com",
        configured_harnesses={"codex": "needs-auth"},
    )
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.execute(
            update(SqlHost)
            .where(SqlHost.host_id == host_id)
            .values(configured_harnesses='{"codex":"needs-auth","pi":"future-state"}')
        )
        session.commit()

    fetched = host_store.get_host(host_id)

    assert fetched is not None
    assert fetched.configured_harnesses == {"codex": "needs-auth"}


def test_reconnect_with_rotated_host_id_repoints_bound_conversations(
    host_store: HostStore,
    db_uri: str,
) -> None:
    """A host_id rotation must not orphan or break conversations bound to it.

    Reproduces the production crash: the same machine ((owner, name) is
    the hosts PK) reconnects with a regenerated host_id while a
    conversation still references the OLD host_id via
    ``fk_conversations_host_id_hosts``. Renaming the unique ``host_id``
    column in place raises a ForeignKeyViolation (the FK has no
    ON UPDATE CASCADE), which crashed the host tunnel handler and sent
    the host into an endless reconnect loop with nothing in the UI.

    SQLite enforces FKs here (``PRAGMA foreign_keys=ON`` in
    ``_create_engine``), so this exercises the same constraint that
    fires on the hosted Postgres deploy. The fix must (a) not raise and
    (b) repoint the conversation to the new host_id so its binding
    survives the rotation.
    """
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    conversations = SqlAlchemyConversationStore(db_uri)

    host_store.upsert_on_connect(
        host_id="a1ed1ab71de2311e20488a989e61701c",
        name="dev-laptop",
        user_id="dana@example.com",
    )
    # Bind a conversation to the old host_id (workspace is required by
    # the ck_conversations_workspace_required_for_host check constraint).
    conv = conversations.create_conversation(
        host_id="a1ed1ab71de2311e20488a989e61701c",
        workspace="/Users/dana/proj",
    )

    # Same (owner, name), rotated host_id — this used to raise.
    updated = host_store.upsert_on_connect(
        host_id="b1b5efd7dfc33b5a6241f1866ffb00e6",
        name="dev-laptop",
        user_id="dana@example.com",
    )

    assert updated.host_id == "b1b5efd7dfc33b5a6241f1866ffb00e6"
    assert updated.status == "online"
    # The binding followed the rotation — the conversation now points at
    # the new host_id, not the old (dangling) one or NULL.
    rebound = conversations.get_conversation(conv.id)
    assert rebound is not None
    assert rebound.host_id == "b1b5efd7dfc33b5a6241f1866ffb00e6", (
        "conversation must be repointed to the rotated host_id so the "
        "session stays bound to the reconnected host"
    )


def _scheduled_task_store(db_uri: str) -> Any:
    """A scheduled-task store over the test database that accepts host pins."""
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    tasks.configure_dispatch(True)
    return tasks


def _create_pinned_task(
    tasks: Any, user_id: str | None, host_id: str, *, task_id: str | None = None, **fields: Any
) -> str:
    """Create a daily task owned by *user_id* and pinned to *host_id*; returns its id."""
    fields.setdefault("rrule", "FREQ=DAILY;BYHOUR=9;BYMINUTE=0")
    task = tasks.create(
        scheduled_task_id=task_id or uuid.uuid4().hex,
        name="Nightly triage",
        prompt="Triage the inbox",
        user_id=user_id,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
        host_id=host_id,
        **fields,
    )
    return task.id


def test_reconnect_with_rotated_host_id_repoints_pinned_scheduled_tasks(
    host_store: HostStore, db_uri: str
) -> None:
    """A machine that lost its identity file keeps its automations and timers on reconnect."""
    from omnigent.server.scheduled.fire import _require_pinned_host
    from omnigent.server.scheduled.schedule import timer_rule

    old_host_id, new_host_id = uuid.uuid4().hex, uuid.uuid4().hex
    owner = "dana@example.com"
    host_store.upsert_on_connect(host_id=old_host_id, name="dev-box", user_id=owner)
    conversation = SqlAlchemyConversationStore(db_uri).create_conversation(
        host_id=old_host_id, workspace="/work/proj"
    )
    tasks = _scheduled_task_store(db_uri)

    def pinned(user_id: str | None, **fields: Any) -> str:
        return _create_pinned_task(tasks, user_id, old_host_id, **fields)

    automation = pinned(owner)
    ownerless = pinned(None)
    first_run_at = now_epoch() + 600
    timer = pinned(
        owner,
        rrule=timer_rule(600, repeat=True),
        session_mode="continue",
        session_id=conversation.id,
        first_run_at=first_run_at,
        kind="timer",
        schedule_anchor=first_run_at - 600,
    )
    # Another owner's task could never run on this host, so the rotation leaves it alone.
    foreign = pinned("erin@example.com")

    with serving_features({Feature.ROTATION_MOVES_SCHEDULED_TASKS}):
        rotated = host_store.upsert_on_connect(host_id=new_host_id, name="dev-box", user_id=owner)

    assert rotated.host_id == new_host_id
    rebound = SqlAlchemyConversationStore(db_uri).get_conversation(conversation.id)
    assert rebound is not None and rebound.host_id == new_host_id
    for task_id in (automation, ownerless, timer):
        task = tasks.get(task_id)
        assert task is not None and task.host_id == new_host_id
        host = _require_pinned_host(
            host_store.get_host(task.host_id),
            task.user_id,
            task.account_generation,
            task.host_id,
        )
        assert host.host_id == new_host_id
    assert tasks.get(foreign).host_id == old_host_id


@pytest.mark.parametrize(("pinned_count", "moved"), [(3, 3), (5, 3)], ids=["at_limit", "over"])
def test_rotated_host_moves_at_most_its_pin_limit_in_one_bounded_read(
    host_store: HostStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    pinned_count: int,
    moved: int,
) -> None:
    """A rotation reads its pins once with a LIMIT, moves up to the limit by key, and warns."""
    from tests._helpers.statements import recorded_statements

    monkeypatch.setattr("omnigent.stores.host_store.HOST_PINNED_TASK_LIMIT", 3)
    old_host_id, other_host_id, new_host_id = (uuid.uuid4().hex for _ in range(3))
    owner = "dana@example.com"
    host_store.upsert_on_connect(host_id=old_host_id, name="dev-box", user_id=owner)
    tasks = _scheduled_task_store(db_uri)
    # Created with the flag off, so the pin limit doesn't stop the host passing it.
    owned = [_create_pinned_task(tasks, owner, old_host_id) for _ in range(pinned_count)]
    elsewhere = _create_pinned_task(tasks, owner, other_host_id)

    with (
        serving_features({Feature.ROTATION_MOVES_SCHEDULED_TASKS}),
        recorded_statements(engines=[host_store._engine]) as statements,
    ):
        host_store.upsert_on_connect(host_id=new_host_id, name="dev-box", user_id=owner)

    owned_hosts = [tasks.get(task_id).host_id for task_id in owned]
    assert owned_hosts.count(new_host_id) == moved
    assert owned_hosts.count(old_host_id) == pinned_count - moved
    assert tasks.get(elsewhere).host_id == other_host_id
    task_statements = [sql for sql in statements if "scheduled_tasks" in sql]
    [read] = [sql for sql in task_statements if sql.lstrip().startswith("SELECT")]
    assert "LIMIT" in read and "scheduled_tasks.host_id =" in read
    [write] = [sql for sql in task_statements if sql.lstrip().startswith("UPDATE")]
    assert re.search(r"scheduled_tasks\.id IN", write)
    warned = [record for record in caplog.records if "stay on the old host id" in record.message]
    assert bool(warned) is (pinned_count > moved)


def test_rotation_with_the_flag_off_leaves_pinned_tasks_and_reads_none(
    host_store: HostStore, db_uri: str
) -> None:
    """With the rotation flag off, a rotation neither reads nor moves scheduled tasks."""
    from tests._helpers.statements import recorded_statements

    old_host_id, new_host_id = uuid.uuid4().hex, uuid.uuid4().hex
    owner = "dana@example.com"
    host_store.upsert_on_connect(host_id=old_host_id, name="dev-box", user_id=owner)
    tasks = _scheduled_task_store(db_uri)
    pinned = [_create_pinned_task(tasks, user_id, old_host_id) for user_id in (owner, None)]

    with recorded_statements(engines=[host_store._engine]) as statements:
        rotated = host_store.upsert_on_connect(host_id=new_host_id, name="dev-box", user_id=owner)

    assert rotated.host_id == new_host_id
    assert [tasks.get(task_id).host_id for task_id in pinned] == [old_host_id, old_host_id]
    assert not [sql for sql in statements if "scheduled_tasks" in sql]


def test_reown_host_id_across_owner_change_preserves_conversation_binding(
    host_store: HostStore,
    db_uri: str,
) -> None:
    """With reown opted in, the same host_id may move to a new owner.

    This is the auth-mode-flip case on the single-user local server: the
    server respawns under a different auth posture, so the same physical
    host (same host_id) re-registers under a different owner (accounts
    user → reserved ``local``). The ``(owner, name)`` lookup misses, but
    with ``allow_host_id_reown=True`` the existing row is re-owned in
    place — keeping the host_id and its conversation binding — instead of
    colliding on the host_id UNIQUE constraint.
    """
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    conversations = SqlAlchemyConversationStore(db_uri)
    host_store.upsert_on_connect(
        host_id="a0c8ab2431b35377abb4232febeded94",
        name="laptop",
        user_id="admin@example.com",
        allow_host_id_reown=True,
    )
    conv = conversations.create_conversation(
        host_id="a0c8ab2431b35377abb4232febeded94", workspace="/home/me/proj"
    )

    # Auth flipped to header mode: same machine, same host_id, new owner.
    reowned = host_store.upsert_on_connect(
        host_id="a0c8ab2431b35377abb4232febeded94",
        name="laptop",
        user_id="local",
        allow_host_id_reown=True,
    )

    assert reowned.host_id == "a0c8ab2431b35377abb4232febeded94"
    assert reowned.user_id == "local"
    assert reowned.status == "online"
    # The conversation binding survives the owner change (host_id unchanged).
    rebound = conversations.get_conversation(conv.id)
    assert rebound is not None
    assert rebound.host_id == "a0c8ab2431b35377abb4232febeded94"
    # Exactly one row for this host_id — re-owned, not duplicated.
    online = host_store.list_hosts(user_id="local")
    assert [h.host_id for h in online] == ["a0c8ab2431b35377abb4232febeded94"]
    assert host_store.list_hosts(user_id="admin@example.com") == []


def test_reown_disabled_rejects_foreign_owner_claiming_host_id(
    host_store: HostStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without reown opt-in, a different owner cannot claim a host_id.

    The deployed multi-user boundary (W2-class host hijack): Alice owns
    ``host_x``; Bob connecting with the same host_id under the default
    ``allow_host_id_reown=False`` must NOT be able to re-own it. The
    host_id UNIQUE constraint fires (the same IntegrityError the host
    tunnel relies on to fail the handshake closed), so Bob never takes
    over Alice's host and Alice's row is untouched.
    """
    from sqlalchemy.exc import IntegrityError

    host_store.upsert_on_connect(
        host_id="5d23e459b50e20479abf5d3fa8e2f936", name="alice-box", user_id="alice@example.com"
    )
    attempts = 0

    def count_attempts(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        return run_write_transaction(*args, **kwargs)

    monkeypatch.setattr("omnigent.stores.host_store.run_write_transaction", count_attempts)

    with pytest.raises(IntegrityError):
        host_store.upsert_on_connect(
            host_id="5d23e459b50e20479abf5d3fa8e2f936",
            name="bob-box",
            user_id="bob@example.com",
        )
    assert attempts == 1

    # Alice still owns host_x; Bob got nothing.
    assert [h.user_id for h in host_store.list_hosts(user_id="alice@example.com")] == [
        "alice@example.com"
    ]
    assert host_store.list_hosts(user_id="bob@example.com") == []


@pytest.mark.parametrize("cancelled", [False, True])
def test_set_offline(
    host_store: HostStore, monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    """An abandoned disconnect must leave liveness and unrelated host fields unchanged."""
    from tests._helpers.statements import recorded_statements

    host = host_store.upsert_on_connect(
        host_id="7b463227e479b3a677307588a5d9e44f",
        name="laptop",
        user_id="carol@example.com",
        configured_harnesses={"example": True},
    )
    monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: host.updated_at + 5)
    with recorded_statements(engines=[host_store._engine]) as statements:
        host_store.set_offline(host.host_id, cancelled=lambda: cancelled)

    fetched = host_store.get_host(host.host_id)
    assert fetched == (
        host if cancelled else replace(host, status="offline", updated_at=host.updated_at + 5)
    )
    reads = [sql for sql in statements if sql.startswith("SELECT")]
    assert len(reads) == 1
    assert set(re.findall(r"hosts\.([a-z_]+)", reads[0].split("FROM")[0])) == {
        "workspace_id",
        "host_id",
        "status",
        "updated_at",
    }


def test_set_offline_noop_for_unknown_host(
    host_store: HostStore,
) -> None:
    """
    Verify that set_offline is a no-op for a nonexistent host_id.

    The disconnect callback may fire after a failed registration;
    it must not raise.
    """
    host_store.set_offline("aababcc3941edb738172734a9ab7bb8c")


def test_reconnect_waits_for_offline_transaction(
    host_store: HostStore, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reconnect must read the status after a pending offline write commits."""
    now = now_epoch()
    monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: now)
    host_id = uuid.uuid4().hex
    workspace_id = current_workspace_id()
    host_store.upsert_on_connect(host_id, "laptop", "alice@example.test")
    offline_written = threading.Event()
    release_offline = threading.Event()
    reconnect_started = threading.Event()
    reconnect_finished = threading.Event()
    worker_ids: dict[str, int] = {}
    engine = get_or_create_engine(db_uri)

    def delay_offline_commit(_session, _flush_context) -> None:
        if threading.get_ident() == worker_ids.get("offline"):
            offline_written.set()
            assert release_offline.wait(timeout=10)

    def observe_reconnect(_connection, _cursor, statement, _parameters, _context, _many) -> None:
        if threading.get_ident() == worker_ids.get("reconnect"):
            sql = statement.upper()
            if "FROM HOSTS" in sql or sql.startswith("BEGIN IMMEDIATE"):
                reconnect_started.set()

    def disconnect() -> None:
        worker_ids["offline"] = threading.get_ident()
        with workspace_scope(workspace_id):
            host_store.set_offline(host_id)

    def reconnect() -> Host:
        worker_ids["reconnect"] = threading.get_ident()
        with workspace_scope(workspace_id):
            try:
                return host_store.upsert_on_connect(host_id, "laptop", "alice@example.test")
            finally:
                reconnect_finished.set()

    event.listen(Session, "after_flush", delay_offline_commit)
    event.listen(engine, "before_cursor_execute", observe_reconnect)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            disconnected = executor.submit(disconnect)
            try:
                assert offline_written.wait(timeout=10)
                connected = executor.submit(reconnect)
                assert reconnect_started.wait(timeout=10)
                returned_before_commit = reconnect_finished.wait(timeout=0.5)
            finally:
                release_offline.set()
            disconnected.result(timeout=10)
            assert connected.result(timeout=10).status == "online"
    finally:
        release_offline.set()
        event.remove(Session, "after_flush", delay_offline_commit)
        event.remove(engine, "before_cursor_execute", observe_reconnect)

    assert host_store.is_online(host_id)
    assert not returned_before_commit


def test_heartbeat_advances_updated_at_without_changing_status(
    host_store: HostStore,
    db_uri: str,
) -> None:
    """
    Verify heartbeat refreshes last-seen but leaves status alone.

    The ping loop calls this every interval to keep a live host fresh.
    If it doesn't advance ``updated_at``, a long-lived host would age
    past the TTL and wrongly drop offline; if it flipped ``status``,
    it would fight the connect/disconnect writers.
    """
    host_store.upsert_on_connect("12b05166b1e4ccd4dce299285b12442f", "laptop", "alice@example.com")
    # Stand last-seen well in the past, as if the last touch was long ago.
    _set_updated_at(db_uri, "12b05166b1e4ccd4dce299285b12442f", now_epoch() - 10_000)

    host_store.heartbeat("12b05166b1e4ccd4dce299285b12442f")

    fetched = host_store.get_host("12b05166b1e4ccd4dce299285b12442f")
    assert fetched is not None
    # Last-seen jumped back to ~now (within a generous window for clock
    # granularity), proving the heartbeat wrote a fresh timestamp.
    assert fetched.updated_at >= now_epoch() - 5
    # Status is untouched — heartbeat only refreshes liveness.
    assert fetched.status == "online"


def test_heartbeat_noop_for_unknown_host(host_store: HostStore) -> None:
    """
    Verify heartbeat is a no-op for a host that does not exist.

    A heartbeat can race a just-deregistered host; it must not raise.
    """
    host_store.heartbeat("aababcc3941edb738172734a9ab7bb8c")


@pytest.mark.parametrize(("expires_in", "token_ttl_s"), [(30, 60), (3600, 60), (30, None)])
@pytest.mark.parametrize(
    "write_state", ["ready", "delayed", "observed", "cancelled-before", "cancelled-after"]
)
def test_managed_heartbeat_renews_connected_host_token(
    host_store: HostStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    expires_in: int,
    token_ttl_s: int | None,
    write_state: str,
) -> None:
    """Renewal uses observed liveness and stops when its tunnel is abandoned."""
    host_id = uuid.uuid4().hex
    started_at = now_epoch()
    host_store.register_managed_host(
        host_id=host_id,
        name="connected-sandbox",
        user_id="alice@example.com",
        token="launch-token",
        provider="kubernetes",
        sandbox_id="sandbox",
        token_expires_at=started_at + expires_in,
    )
    connected = host_store.upsert_on_connect(
        host_id, "connected-sandbox", "alice@example.com", managed_token="launch-token"
    )
    heartbeat_at = started_at + 40
    current_time = heartbeat_at + (1000 if write_state == "observed" else 0)
    monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: current_time)
    if expires_in < 40:
        assert host_store.resolve_launch_token(host_id, "launch-token") is None

    def delayed_transaction(*args, **kwargs):
        nonlocal current_time
        current_time += 1000
        return run_write_transaction(*args, **kwargs)

    if write_state == "delayed":
        monkeypatch.setattr(
            "omnigent.stores.host_store.run_write_transaction", delayed_transaction
        )
    cancelled = threading.Event()
    if write_state == "cancelled-before":
        cancelled.set()
    statements: list[str] = []

    def record_statement(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)
        if write_state == "cancelled-after" and statement.startswith("UPDATE hosts"):
            cancelled.set()

    engine = get_or_create_engine(db_uri)
    event.listen(engine, "after_cursor_execute", record_statement)
    try:
        host_store.heartbeat(
            host_id,
            managed_token="launch-token",
            token_ttl_s=token_ttl_s,
            observed_at=heartbeat_at if write_state == "observed" else None,
            cancelled=cancelled.is_set,
        )
    finally:
        event.remove(engine, "after_cursor_execute", record_statement)
    if token_ttl_s is None:
        operations = [statement.split()[0] for statement in statements]
        assert [operation for operation in operations if operation not in {"PRAGMA", "BEGIN"}] == (
            [] if write_state == "cancelled-before" else ["UPDATE"]
        )
    host_reads = [sql for sql in statements if sql.startswith("SELECT") and "\nFROM hosts " in sql]
    assert len(host_reads) == int(token_ttl_s is not None and write_state != "cancelled-before")
    for sql in host_reads:
        assert set(re.findall(r"hosts\.([a-z_]+)", sql.split("FROM")[0])) == {
            "user_id",
            "account_generation",
        }

    expected_expiry = started_at + expires_in
    if token_ttl_s is not None and not cancelled.is_set():
        expected_expiry = max(expected_expiry, heartbeat_at + token_ttl_s)
    with Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlHost, (current_workspace_id(), host_id))
        assert row is not None
        assert row.token_expires_at == expected_expiry
        assert row.updated_at == (connected.updated_at if cancelled.is_set() else heartbeat_at)
    assert (host_store.resolve_launch_token(host_id, "launch-token") is not None) == (
        expected_expiry >= current_time
    )


@pytest.mark.parametrize(
    "change",
    ["replace", "revoke", "detach", "delete", "offline", "workspace", "delete-owner", "new-owner"],
)
def test_managed_heartbeat_cannot_restore_stale_authority(
    host_store: HostStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    host_id = uuid.uuid4().hex
    workspace_id = current_workspace_id()
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            insert(SqlUser).values(
                workspace_id=workspace_id,
                id="alice@example.com",
                account_generation="original-owner",
            )
        )
    host_store.register_managed_host(
        host_id=host_id,
        name="stale-sandbox",
        user_id="alice@example.com",
        token="old-token",
        provider="kubernetes",
        sandbox_id="old-sandbox",
        token_expires_at=now_epoch() + 3600,
    )
    host = host_store.upsert_on_connect(
        host_id, "stale-sandbox", "alice@example.com", managed_token="old-token"
    )
    if change == "replace":
        host_store.replace_managed_host_sandbox(
            host_id=host_id,
            user_id=host.user_id,
            token="new-token",
            provider="kubernetes",
            sandbox_id="new-sandbox",
            token_expires_at=now_epoch() + 3600,
        )
        host_store.upsert_on_connect(host_id, host.name, host.user_id, managed_token="new-token")
    elif change == "revoke":
        host_store.revoke_launch_token(host_id)
    elif change == "detach":
        assert host_store.detach_stale_managed_sandbox(
            host_id, sandbox_id="old-sandbox", expected_updated_at=host.updated_at
        )
    elif change == "delete":
        host_store.delete_host(host_id)
    elif change == "offline":
        host_store.set_offline(host_id)
    elif change in {"delete-owner", "new-owner"}:
        with engine.begin() as connection:
            connection.execute(
                update(SqlUser)
                .where(SqlUser.workspace_id == workspace_id, SqlUser.id == host.user_id)
                .values(
                    {"deleted_at": now_epoch()}
                    if change == "delete-owner"
                    else {"account_generation": "replacement-owner"}
                )
            )
    with Session(engine) as session:
        row = session.get(SqlHost, (workspace_id, host_id))
        assert row is not None
        before = (row.token_hash, row.token_expires_at, row.updated_at)
    monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: before[2] + 40)

    if change in {"delete-owner", "new-owner"}:
        with pytest.raises(OmnigentError, match="authority has been revoked"):
            host_store.heartbeat(host_id, managed_token="old-token", token_ttl_s=7200)
    else:
        with workspace_scope(workspace_id + 1 if change == "workspace" else workspace_id):
            for token_ttl_s in (None, 7200):
                host_store.heartbeat(host_id, managed_token="old-token", token_ttl_s=token_ttl_s)

    with Session(engine) as session:
        row = session.get(SqlHost, (workspace_id, host_id))
        assert row is not None
        assert (row.token_hash, row.token_expires_at, row.updated_at) == before


@pytest.mark.parametrize(
    ("managed_token", "token_ttl_s"), [(None, 60), ("token", 0), ("token", -1)]
)
def test_managed_heartbeat_rejects_invalid_renewal(
    host_store: HostStore, managed_token: str | None, token_ttl_s: int
) -> None:
    with pytest.raises(ValueError):
        host_store.heartbeat(
            uuid.uuid4().hex, managed_token=managed_token, token_ttl_s=token_ttl_s
        )


@pytest.mark.parametrize(
    "count,deleted_online,expected",
    [(20, False, False), (21, False, True), (20, True, False), (21, True, True)],
)
def test_owner_host_probe_counts_deleted_rows_in_its_bounded_window(
    host_store: HostStore, db_uri: str, count: int, deleted_online: bool, expected: bool
) -> None:
    """Pending deletion must neither extend the indexed scan nor count as a live host."""
    host_ids = [uuid.uuid4().hex for _ in range(count)]
    for index, host_id in enumerate(host_ids):
        host_store.upsert_on_connect(host_id, f"host-{index:02}", "alice@example.com")
        if index != 0 or not deleted_online:
            host_store.set_offline(host_id)
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlHost)
            .where(
                SqlHost.workspace_id == current_workspace_id(),
                SqlHost.host_id.in_(host_ids[:2]),
            )
            .values(deleted_at=now_epoch())
        )
    assert host_store.owner_may_have_online_host("alice@example.com") is expected


@pytest.mark.parametrize("user_hosts_only", [False, True])
def test_owner_host_probe_can_leave_out_managed_sandboxes(
    host_store: HostStore, db_uri: str, user_hosts_only: bool
) -> None:
    """A live sandbox is one of the owner's hosts unless only user hosts are asked for."""
    host_id = uuid.uuid4().hex
    host_store.upsert_on_connect(host_id, "sandbox", "alice@example.com")
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            update(SqlHost)
            .where(SqlHost.workspace_id == current_workspace_id(), SqlHost.host_id == host_id)
            .values(sandbox_provider="modal")
        )
    probe = host_store.owner_may_have_online_host
    assert probe("alice@example.com", user_hosts_only=user_hosts_only) is not user_hosts_only


def test_is_online_true_for_fresh_online_host(host_store: HostStore) -> None:
    """
    Verify is_online is True for an online host seen just now.

    This is the live-host happy path that keeps a connected session in
    the Connected group.
    """
    host_store.upsert_on_connect("c077de8b7f1cdaa48fa9edde307f5105", "laptop", "alice@example.com")
    assert host_store.is_online("c077de8b7f1cdaa48fa9edde307f5105") is True


def test_is_online_false_for_stale_online_host(
    host_store: HostStore,
    db_uri: str,
) -> None:
    """
    Verify is_online is False for an online row past the TTL.

    This is the crux of the fix: a host that crashed without a graceful
    disconnect keeps ``status="online"`` forever. Once its last-seen is
    older than the freshness window it must read as offline, even though
    ``set_offline`` never ran.
    """
    host_store.upsert_on_connect("f5422856c5f2a0d1189fdd49de0c469c", "laptop", "alice@example.com")
    # One second past the window — unambiguously stale.
    _set_updated_at(
        db_uri, "f5422856c5f2a0d1189fdd49de0c469c", now_epoch() - HOST_LIVENESS_TTL_S - 1
    )

    assert host_store.is_online("f5422856c5f2a0d1189fdd49de0c469c") is False


def test_is_online_false_for_offline_and_unknown(host_store: HostStore) -> None:
    """
    Verify is_online is False for an explicitly-offline or absent host.

    A clean disconnect (set_offline) and a never-seen host_id both must
    read as not-live regardless of timestamps.
    """
    host_store.upsert_on_connect("ba0a675ffb72378982f8ef434478adc8", "laptop", "alice@example.com")
    host_store.set_offline("ba0a675ffb72378982f8ef434478adc8")
    assert host_store.is_online("ba0a675ffb72378982f8ef434478adc8") is False
    assert host_store.is_online("d75a658a60c6bbad9c213a6e5cfbabf3") is False


def test_online_host_ids_returns_only_live_hosts(
    host_store: HostStore,
    db_uri: str,
) -> None:
    """
    ``online_host_ids`` returns exactly the fresh-online subset.

    This is the bulk variant powering the sidebar online-dot batch
    path. It must apply the same status-plus-freshness gate as
    :meth:`is_online` across many ids in one query: a fresh host is
    included, a stale-online host (crashed without disconnect) and an
    explicitly-offline host are excluded, and an unknown id is simply
    absent. A regression that dropped the freshness check would wrongly
    include the stale host; one that dropped the status check would
    include the offline host.
    """
    # Distinct (host_id, name) per row — the hosts unique constraint is
    # (workspace_id, user_id, name), so reusing one name would collide.
    host_store.upsert_on_connect(
        "2fd786c75c03cfbbec099a6820c08b62", "laptop-live", "alice@example.com"
    )
    host_store.upsert_on_connect(
        "1b82e794a2b66c37d902e663a89e0d91", "laptop-stale", "alice@example.com"
    )
    host_store.upsert_on_connect(
        "3d9665477127e41f42de3f4109418173", "laptop-off", "alice@example.com"
    )
    host_store.set_offline("3d9665477127e41f42de3f4109418173")
    _set_updated_at(
        db_uri, "1b82e794a2b66c37d902e663a89e0d91", now_epoch() - HOST_LIVENESS_TTL_S - 1
    )

    result = host_store.online_host_ids(
        [
            "2fd786c75c03cfbbec099a6820c08b62",
            "1b82e794a2b66c37d902e663a89e0d91",
            "3d9665477127e41f42de3f4109418173",
            "5342cd866f93bf4bad2f138f44f3609b",
        ]
    )
    assert result == {"2fd786c75c03cfbbec099a6820c08b62"}


def test_online_host_ids_empty_input_skips_query(host_store: HostStore) -> None:
    """
    ``online_host_ids([])`` returns an empty set without a DB round-trip.

    The sidebar batch frequently has no offline-with-host sessions to
    check, so the empty case is the common one; it must short-circuit
    rather than issue a degenerate ``IN ()`` query.
    """
    assert host_store.online_host_ids([]) == set()


def test_get_hosts_respects_d1_bind_limit(
    host_store: HostStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = host_store._engine
    host_ids = {f"{index + 1:032x}" for index in range(100)}
    with engine.begin() as connection:
        connection.execute(
            insert(SqlHost),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "host_id": host_id,
                    "user_id": "owner@example.com",
                    "name": host_id,
                    "status": encode_host_status("online"),
                    "created_at": now_epoch(),
                    "updated_at": now_epoch(),
                }
                for host_id in host_ids
            ],
        )
    expected = host_store.get_hosts(host_ids)
    assert set(expected) == host_ids
    if engine.dialect.name == "sqlite":
        # Use SQLite execution with D1's chunk size, as in the online_host_ids regression.
        monkeypatch.setattr(engine.dialect, "name", "cloudflare_d1")
    bind_counts: list[int] = []

    def record_binds(
        _connection: Any,
        _cursor: Any,
        _statement: str,
        parameters: Any,
        context: ExecutionContext,
        _executemany: bool,
    ) -> None:
        if context.compiled is not None and context.compiled.statement.is_select:
            bind_counts.append(len(parameters))

    event.listen(engine, "before_cursor_execute", record_binds)
    try:
        result = host_store.get_hosts(host_ids)
    finally:
        event.remove(engine, "before_cursor_execute", record_binds)
    assert result == expected
    if engine.dialect.name == "cloudflare_d1":
        assert len(bind_counts) == 2, bind_counts
        assert all(count <= 100 for count in bind_counts), bind_counts
    else:
        assert len(bind_counts) == 1, bind_counts


def test_bounded_online_host_ids_chunks_pk_lookups_and_isolates_transactions(
    host_store: HostStore,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bounded online_host_ids chunks PK IN lists, pins PRIMARY, and bounds transactions."""
    from sqlalchemy.exc import StatementError

    from omnigent.db.utils import shared_read_scope
    from omnigent.stores import host_store as host_store_mod
    from tests._helpers.statements import recorded_statements

    engine = get_or_create_engine(db_uri)
    fixed_now = 2_000_000_000
    monkeypatch.setattr(host_store_mod, "now_epoch", lambda: fixed_now)

    # Seed 450 hosts covering all 5 liveness outcomes (live fresh, live at exact TTL boundary,
    # live 1s past TTL, offline, and tombstoned), plus identical IDs in another workspace.
    kinds = (
        ("online", fixed_now, None),
        ("online", fixed_now - HOST_LIVENESS_TTL_S, None),
        ("online", fixed_now - HOST_LIVENESS_TTL_S - 1, None),
        ("offline", fixed_now, None),
        ("online", fixed_now, fixed_now),
    )
    known_ids = [f"{idx + 1:032x}" for idx in range(450)]
    unknown_ids = [f"{idx + 1:032x}" for idx in range(450, 510)]
    ws = current_workspace_id()
    rows = [
        {
            "workspace_id": ws,
            "host_id": hid,
            "user_id": "alice@example.com",
            "name": f"h-{idx:04d}",
            "status": encode_host_status(kinds[idx % len(kinds)][0]),
            "created_at": kinds[idx % len(kinds)][1],
            "updated_at": kinds[idx % len(kinds)][1],
            "deleted_at": kinds[idx % len(kinds)][2],
        }
        for idx, hid in enumerate(known_ids)
    ] + [
        {
            "workspace_id": ws + 1,
            "host_id": hid,
            "user_id": "alice@example.com",
            "name": f"other-h-{idx:04d}",
            "status": encode_host_status("online"),
            "created_at": fixed_now,
            "updated_at": fixed_now,
            "deleted_at": None,
        }
        for idx, hid in enumerate(known_ids[:20])
    ]
    with engine.begin() as conn:
        conn.execute(insert(SqlHost), rows)

    def _capture(fn: Any) -> tuple[set[str], list[tuple[str, Any]], list[str]]:
        stmts: list[tuple[str, Any]] = []
        txns: list[str] = []

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            if "FROM hosts" in stmt:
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
        assert "hosts.host_id IN (" in sql, sql
        # Every bound parameter other than workspace_id is one host_id in the IN list.
        return len(params) - 1

    # Boundary sizes (at real 200-key production chunk size!) + duplicates + equivalent spellings
    # + whitespace-containing malformed strings (which decode to <16 bytes under uuid_to_bytes).
    alias_ids = [str(uuid.UUID(known_ids[0])), f"host_{known_ids[1]}", known_ids[0], known_ids[1]]
    whitespace_malformed = [" " * 32, " " * 30 + "ab"]
    cases = [
        ("empty", []),
        ("one", known_ids[:1]),
        ("exact_200", known_ids[:200]),
        ("over_200", known_ids[:201]),
        ("exact_400", known_ids[:400]),
        ("510_with_unknowns", known_ids + unknown_ids),
        ("duplicates_and_aliases", known_ids + known_ids[:100] + alias_ids),
        ("whitespace_malformed_alone", whitespace_malformed),
        ("whitespace_malformed_mixed", [known_ids[0], *whitespace_malformed]),
    ]
    with serving_features(set()) as active:
        for label, ids in cases:
            active.discard(Feature.BOUNDED_STORE_READS)
            with recorded_statements(db_uri) as off_all_stmts:
                off_res, off_stmts, _ = _capture(lambda ids=ids: host_store.online_host_ids(ids))
            active.add(Feature.BOUNDED_STORE_READS)
            on_res, on_stmts, _ = _capture(lambda ids=ids: host_store.online_host_ids(ids))
            assert on_res == off_res, label
            off_queries = [s for s in off_all_stmts if not s.lstrip().upper().startswith("PRAGMA")]
            if not ids:
                assert off_queries == [] and off_stmts == [] and on_stmts == []
                continue
            assert len(off_queries) == 1 and "FORCE INDEX" not in off_stmts[0][0]
            assert all(_in_count(s, p) <= 200 for s, p in on_stmts), label
            if label == "duplicates_and_aliases":
                assert [_in_count(s, p) for s, p in on_stmts] == [200, 200, 50]
            if engine.dialect.name == "mysql":
                assert all("FORCE INDEX (PRIMARY)" in s for s, _ in on_stmts), label

        # Ordinary invalid non-UUID string raises identically with flag off and on.
        active.discard(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError):
            host_store.online_host_ids(["not-a-uuid"])
        active.add(Feature.BOUNDED_STORE_READS)
        with pytest.raises(StatementError):
            host_store.online_host_ids(["not-a-uuid"])

        # Multi-chunk call inside a warmed shared_read_scope() releases ambient checkout first
        # and executes each 200-key chunk in its own strictly sequential DB transaction.
        active.add(Feature.BOUNDED_STORE_READS)
        with shared_read_scope():
            assert host_store.get_host(known_ids[0]) is not None
            _, multi_stmts, multi_txns = _capture(
                lambda: host_store.online_host_ids(known_ids + unknown_ids)
            )
            assert host_store.get_host(known_ids[0]) is not None
        assert len(multi_stmts) == 3  # 200 + 200 + 110
        assert [_in_count(s, p) for s, p in multi_stmts] == [200, 200, 110]
        assert multi_txns == ["end"] + ["begin", "end"] * 3

        # Cloudflare D1 caps single-statement binds at 100 (workspace_id + <=99 host_ids).
        if engine.dialect.name == "sqlite":
            with monkeypatch.context() as d1_mp:
                d1_mp.setattr(engine.dialect, "name", "cloudflare_d1")
                d1_res, d1_stmts, _ = _capture(lambda: host_store.online_host_ids(known_ids[:150]))
            assert len(d1_stmts) == 2
            assert all(len(p) <= 100 for _, p in d1_stmts)
            assert d1_res == {hid for idx, hid in enumerate(known_ids[:150]) if idx % 5 < 2}


@pytest.mark.parametrize("shared_scope_reader", ["online_host_ids", "get_hosts"])
def test_host_readers_release_shared_scope_with_single_connection_pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, shared_scope_reader: str
) -> None:
    """Both host readers complete multiple chunks in a shared scope with a one-connection pool."""
    from sqlalchemy import create_engine as sa_create_engine
    from sqlalchemy.pool import QueuePool

    from omnigent.db.utils import make_named_managed_session_maker, shared_read_scope
    from omnigent.stores import host_store as host_store_mod

    fixed_now = 2_000_000_000
    monkeypatch.setattr(host_store_mod, "now_epoch", lambda: fixed_now)
    kinds = (
        ("online", fixed_now, None),
        ("online", fixed_now - HOST_LIVENESS_TTL_S, None),
        ("online", fixed_now - HOST_LIVENESS_TTL_S - 1, None),
        ("offline", fixed_now, None),
        ("online", fixed_now, fixed_now),
    )
    known_ids = [f"{index + 1:032x}" for index in range(205)]
    rows = [
        {
            "workspace_id": current_workspace_id(),
            "host_id": host_id,
            "user_id": "alice@example.com",
            "name": f"h-{index:04d}",
            "status": encode_host_status(kinds[index % len(kinds)][0]),
            "created_at": kinds[index % len(kinds)][1],
            "updated_at": kinds[index % len(kinds)][1],
            "deleted_at": kinds[index % len(kinds)][2],
        }
        for index, host_id in enumerate(known_ids)
    ]
    with serving_features({Feature.BOUNDED_STORE_READS}):
        finite_db = tmp_path / "finite_online_hosts.db"
        finite_store = HostStore(f"sqlite:///{finite_db}")
        finite_engine = sa_create_engine(
            f"sqlite:///{finite_db}",
            poolclass=QueuePool,
            pool_size=1,
            max_overflow=0,
            pool_timeout=1,
        )
        try:
            finite_store._engine = finite_engine
            finite_store._session = make_named_managed_session_maker(
                finite_engine, query_name_prefix="omnigent.host_store"
            )
            finite_store._unshared_session = make_named_managed_session_maker(
                finite_engine, query_name_prefix="omnigent.host_store", reuse_shared_reads=False
            )
            finite_store._session_immediate = make_named_managed_session_maker(
                finite_engine, query_name_prefix="omnigent.host_store", immediate=True
            )
            with finite_engine.begin() as conn:
                conn.execute(insert(SqlHost), rows[:205])
            with shared_read_scope():
                assert finite_store.get_host(known_ids[0]) is not None
                if shared_scope_reader == "get_hosts":
                    hosts = finite_store.get_hosts(set(known_ids[:205]))
                    assert set(hosts) == {
                        hid for idx, hid in enumerate(known_ids[:205]) if idx % 5 < 4
                    }
                    assert all(host.host_id == host_id for host_id, host in hosts.items())
                else:
                    f_res = finite_store.online_host_ids(known_ids[:205])
                    assert f_res == {hid for idx, hid in enumerate(known_ids[:205]) if idx % 5 < 2}
                assert finite_store.get_host(known_ids[0]) is not None
        finally:
            finite_engine.dispose()


def test_host_is_live_boundary_is_inclusive() -> None:
    """
    Verify the freshness boundary at exactly the TTL counts as live.

    A host seen exactly ``HOST_LIVENESS_TTL_S`` ago is still live (the
    comparison is ``>=`` last-seen vs ``now - TTL``); one second older
    is not. Pinning the boundary guards against an off-by-one that would
    either flap healthy hosts or keep dead ones a beat too long. Uses a
    fixed ``now`` so the two checks share one clock.
    """
    now = now_epoch()
    at_ttl = Host(
        host_id="85816a8fc5fccd5874bf61da46a4c0ef",
        name="laptop",
        user_id="a@example.com",
        status="online",
        created_at=now,
        updated_at=now - HOST_LIVENESS_TTL_S,
    )
    just_past = Host(
        host_id="85816a8fc5fccd5874bf61da46a4c0ef",
        name="laptop",
        user_id="a@example.com",
        status="online",
        created_at=now,
        updated_at=now - HOST_LIVENESS_TTL_S - 1,
    )
    assert host_is_live(at_ttl, now=now) is True
    assert host_is_live(just_past, now=now) is False


def test_host_is_live_uses_a_given_window() -> None:
    """A deployment's own window replaces ``HOST_LIVENESS_TTL_S``, boundary included."""
    now = now_epoch()

    def seen(age_s: int) -> Host:
        return Host(
            host_id="85816a8fc5fccd5874bf61da46a4c0ef",
            name="laptop",
            user_id="a@example.com",
            status="online",
            created_at=now,
            updated_at=now - age_s,
        )

    assert host_is_live(seen(120), now=now) is False
    assert host_is_live(seen(180), now=now, ttl_s=180) is True
    assert host_is_live(seen(181), now=now, ttl_s=180) is False
    assert host_is_live(seen(HOST_LIVENESS_TTL_S), now=now, ttl_s=None) is True


def test_list_hosts_filters_by_owner(
    host_store: HostStore,
) -> None:
    """
    Verify that list_hosts returns only hosts for the specified owner.

    If alice sees bob's host, the WHERE clause on ``owner`` is missing
    or broken.
    """
    host_store.upsert_on_connect(
        "dd631c2a902eeead6632bb7a15d2a36d", "alice-laptop", "alice@example.com"
    )
    host_store.upsert_on_connect(
        "af2aefbe4a416df7641bf8ca520f838f", "bob-laptop", "bob@example.com"
    )
    host_store.upsert_on_connect(
        "58d8ac102d1d1b3db3f5056a7c8e196b", "alice-arca", "alice@example.com"
    )

    alice_hosts = host_store.list_hosts("alice@example.com")
    bob_hosts = host_store.list_hosts("bob@example.com")

    # Alice owns 2 hosts, bob owns 1.
    assert len(alice_hosts) == 2
    assert len(bob_hosts) == 1

    alice_ids = {h.host_id for h in alice_hosts}
    assert alice_ids == {"dd631c2a902eeead6632bb7a15d2a36d", "58d8ac102d1d1b3db3f5056a7c8e196b"}
    assert bob_hosts[0].host_id == "af2aefbe4a416df7641bf8ca520f838f"


def test_list_hosts_empty_for_unknown_owner(
    host_store: HostStore,
) -> None:
    """
    Verify that list_hosts returns an empty list for an owner with
    no hosts.

    If a non-empty list is returned, the owner filter is not applied.
    """
    result = host_store.list_hosts("nobody@example.com")
    assert result == []


def test_bounded_list_hosts_keyset_pages_filters_tombstones_and_isolates_transactions(
    host_store: HostStore,
    db_uri: str,
    tmp_path: Any,
) -> None:
    """Bounded list_hosts keyset-pages keys, enforces scan budget, hydrates live hosts by PK."""
    from omnigent.db.utils import create_small_pool_engine, shared_read_scope
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.stores import host_store as host_store_mod
    from tests._helpers.statements import recorded_statements

    engine = get_or_create_engine(db_uri)
    ws = current_workspace_id()
    owner_many = "many@example.com"
    owner_all_deleted = "all-deleted@example.com"
    owner_exact_500 = "exact500@example.com"
    owner_collation = "collation@example.com"
    owner_overflow = "overflow@example.com"

    # Seed 1,050 rows for owner_many: rows 500..999 form an ENTIRE 500-row all-tombstone
    # middle page while rows 1000..1049 contain live hosts that must stay reachable after it.
    many_rows: list[dict[str, Any]] = []
    next_id = 1
    for idx in range(1_050):
        deleted = (500 <= idx < 1_000) or (idx % 3 == 0)
        many_rows.append(
            {
                "workspace_id": ws,
                "host_id": f"{next_id:032x}",
                "user_id": owner_many,
                "name": f"h-{idx:04d}",
                "status": encode_host_status("online" if idx % 2 == 0 else "offline"),
                "created_at": 1_000,
                "updated_at": 2_000 + (idx * 7 % 25),
                "deleted_at": 1_900 if deleted else None,
            }
        )
        next_id += 1
    # All-tombstone owner (600 deleted rows, 0 live): must issue zero PK hydration queries.
    deleted_only_rows = [
        {
            "workspace_id": ws,
            "host_id": f"{next_id + idx:032x}",
            "user_id": owner_all_deleted,
            "name": f"d-{idx:04d}",
            "status": encode_host_status("offline"),
            "created_at": 1_000,
            "updated_at": 1_500,
            "deleted_at": 1_900,
        }
        for idx in range(600)
    ]
    next_id += 600
    # Exact 500-row boundary owner (500 + 0 empty tail page).
    exact_rows = [
        {
            "workspace_id": ws,
            "host_id": f"{next_id + idx:032x}",
            "user_id": owner_exact_500,
            "name": f"e-{idx:04d}",
            "status": encode_host_status("online"),
            "created_at": 1_000,
            "updated_at": 3_000 + idx,
            "deleted_at": None,
        }
        for idx in range(500)
    ]
    next_id += 500
    # Other workspace row under same owner must never leak.
    other_ws_row = {
        "workspace_id": ws + 1,
        "host_id": f"{next_id:032x}",
        "user_id": owner_many,
        "name": "other-ws-host",
        "status": encode_host_status("online"),
        "created_at": 1_000,
        "updated_at": 9_999,
        "deleted_at": None,
    }
    next_id += 1
    # Collation-sensitive names straddling a real 500-row page boundary so the cursor crosses them.
    edge_names = [
        "m-0495-a-b",
        "m-0495-a_b",
        "m-0495-E1",
        "m-0495-e2",
        "m-0495-café",
        "m-0495-Zebra",
        "m-0495-apple",
        "m-0495-" + "x" * 57,
    ]
    collation_names = (
        [f"m-{idx:04d}" for idx in range(495)]
        + edge_names
        + [f"m-{idx:04d}" for idx in range(496, 510)]
    )
    collation_rows = [
        {
            "workspace_id": ws,
            "host_id": f"{next_id + idx:032x}",
            "user_id": owner_collation,
            "name": nm,
            "status": encode_host_status("online"),
            "created_at": 1_000,
            "updated_at": 4_000 + idx,
            "deleted_at": None,
        }
        for idx, nm in enumerate(collation_names)
    ]
    next_id += len(collation_rows)
    with engine.begin() as conn:
        for batch in (many_rows, deleted_only_rows, exact_rows, collation_rows, [other_ws_row]):
            for batch_start in range(0, len(batch), 500):
                conn.execute(insert(SqlHost), batch[batch_start : batch_start + 500])

    def _extract_limits(sql: str, params: Any) -> list[int]:
        if isinstance(params, dict):
            return [int(params[m.group(1)]) for m in re.finditer(r"LIMIT\s+%\(([^)]+)\)s", sql)]
        values: list[int] = []
        for match in re.finditer(r"LIMIT\s+(?:(\d+)|(\?)|(%s))", sql):
            if match.group(1) is not None:
                values.append(int(match.group(1)))
            elif match.group(2) is not None:
                values.append(int(params[sql[: match.start()].count("?")]))
            else:
                values.append(int(params[len(re.findall(r"(?<!%)%s", sql[: match.start()]))]))
        return values

    def _capture(fn: Any) -> tuple[list[Host], list[tuple[str, Any]], list[str]]:
        stmts: list[tuple[str, Any]] = []
        txns: list[str] = []

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            if "FROM hosts" in stmt:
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

    with serving_features(set()) as active:
        for owner in (
            "nobody@example.com",
            owner_all_deleted,
            owner_collation,
            owner_exact_500,
            owner_many,
        ):
            active.discard(Feature.BOUNDED_STORE_READS)
            off = host_store.list_hosts(owner)
            active.add(Feature.BOUNDED_STORE_READS)
            on, on_stmts, _ = _capture(lambda owner=owner: host_store.list_hosts(owner))
            assert [h.updated_at for h in on] == [h.updated_at for h in off], owner
            assert sorted(on, key=lambda h: (-h.updated_at, h.host_id)) == sorted(
                off, key=lambda h: (-h.updated_at, h.host_id)
            ), owner
            assert all(h.deleted_at is None for h in on), owner
            if owner == owner_all_deleted:
                # All-tombstone owner runs 2 key-only pages and ZERO PK hydration queries.
                assert on == []
                assert len(on_stmts) == 2
                assert all("host_id IN (" not in s for s, _ in on_stmts)
            elif owner == owner_exact_500:
                # Exact 500-row owner executes 2 key pages (500 + 0 tail) + 3 PK hydration chunks.
                assert len([s for s, _ in on_stmts if "ORDER BY hosts.name ASC" in s]) == 2
                assert len([s for s, _ in on_stmts if "hosts.host_id IN (" in s]) == 3
            elif owner == owner_many:
                # Verify post-tombstone-page live rows (h-1001..h-1049) are present.
                assert any(h.name == "h-1001" for h in on)

        # Whole-operation flag-off statement budget via recorded_statements (no extra queries).
        active.discard(Feature.BOUNDED_STORE_READS)
        with recorded_statements(db_uri) as off_all_stmts:
            _, off_stmts, _ = _capture(lambda: host_store.list_hosts(owner_many))
        off_queries = [s for s in off_all_stmts if not s.lstrip().upper().startswith("PRAGMA")]
        assert len(off_queries) == 1 and len(off_stmts) == 1
        assert "LIMIT" not in off_stmts[0][0] and "FORCE INDEX" not in off_stmts[0][0]

        # Flag ON inside warmed shared_read_scope(): releases ambient checkout first, runs
        # 3 sequential key-only pages (500 + 500 + 50) + 2 PK hydration chunks (200 + 166).
        active.add(Feature.BOUNDED_STORE_READS)
        with shared_read_scope():
            assert host_store.get_host(many_rows[1]["host_id"]) is not None
            _, many_stmts, many_txns = _capture(lambda: host_store.list_hosts(owner_many))
            assert host_store.get_host(many_rows[1]["host_id"]) is not None
        key_pages = [(s, p) for s, p in many_stmts if "ORDER BY hosts.name ASC" in s]
        pk_hydrates = [(s, p) for s, p in many_stmts if "hosts.host_id IN (" in s]
        assert len(key_pages) == 3 and len(pk_hydrates) == 2
        assert many_txns == ["end"] + ["begin", "end"] * 5
        for idx, (stmt, params) in enumerate(key_pages):
            assert "deleted_at" not in stmt.split("WHERE", 1)[1]
            assert "configured_harnesses" not in stmt
            assert _extract_limits(stmt, params) == [500]
            if idx > 0:
                assert ">" in stmt
            if engine.dialect.name == "mysql":
                assert "FORCE INDEX (uq_hosts_workspace_user_id_name)" in stmt
        for stmt, params in pk_hydrates:
            assert "user_id" in stmt.split("WHERE", 1)[1]
            assert len(params) - 2 <= 200
            if engine.dialect.name == "mysql":
                assert "FORCE INDEX (PRIMARY)" in stmt
        if engine.dialect.name == "sqlite":
            with engine.connect() as conn:
                for idx, (stmt, params) in enumerate(key_pages):
                    plan = "\n".join(
                        str(row[-1])
                        for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + stmt, params).all()
                    )
                    assert "SEARCH hosts USING INDEX" in plan, plan
                    assert "workspace_id=? AND user_id=?" in plan, plan
                    if idx > 0:
                        assert "name>?" in plan.replace(" ", ""), plan
                    assert "TEMP B-TREE" not in plan.upper(), plan

        # Ownership-swap regression: if a host_id collected during the key scan is
        # physically deleted and re-registered to another user before hydration, PK
        # hydration must re-check user_id and exclude the other owner's row.
        owner_swap_a = "swap-owner-a@example.com"
        owner_swap_b = "swap-owner-b@example.com"
        swap_ids = [f"{next_id + idx:032x}" for idx in range(3)]
        next_id += 3
        with engine.begin() as conn:
            conn.execute(
                insert(SqlHost),
                [
                    {
                        "workspace_id": ws,
                        "host_id": hid,
                        "user_id": owner_swap_a,
                        "name": f"swap-{idx}",
                        "status": encode_host_status("online"),
                        "created_at": 1_000,
                        "updated_at": 5_000 + idx,
                        "deleted_at": None,
                    }
                    for idx, hid in enumerate(swap_ids)
                ],
            )
        stolen_id = swap_ids[1]
        saw_key_scan = False
        swapped = False

        def _on_swap_exec(
            _conn: Any, _cur: Any, stmt: str, _params: Any, _ctx: Any, _many: bool
        ) -> None:
            nonlocal saw_key_scan
            if "FROM hosts" in stmt and "ORDER BY hosts.name ASC" in stmt:
                saw_key_scan = True

        def _on_swap_end(_conn: Any) -> None:
            nonlocal swapped
            if saw_key_scan and not swapped:
                swapped = True
                with engine.begin() as mut:
                    mut.execute(
                        sql_delete(SqlHost).where(
                            SqlHost.workspace_id == ws,
                            SqlHost.host_id == stolen_id,
                        )
                    )
                    mut.execute(
                        insert(SqlHost),
                        {
                            "workspace_id": ws,
                            "host_id": stolen_id,
                            "user_id": owner_swap_b,
                            "name": "reowned-by-b",
                            "status": encode_host_status("online"),
                            "created_at": 1_000,
                            "updated_at": 9_000,
                            "deleted_at": None,
                        },
                    )

        event.listen(engine, "before_cursor_execute", _on_swap_exec)
        event.listen(engine, "rollback", _on_swap_end)
        try:
            swap_result = host_store.list_hosts(owner_swap_a)
        finally:
            event.remove(engine, "before_cursor_execute", _on_swap_exec)
            event.remove(engine, "rollback", _on_swap_end)
        assert swapped is True
        assert {h.host_id for h in swap_result} == {swap_ids[0], swap_ids[2]}
        assert all(h.user_id == owner_swap_a for h in swap_result)

        # Overall scan budget: exceeding _LIST_HOSTS_MAX_ROWS_SCANNED (10,000) raises
        # explicitly after scanning at most 10,001 rows with zero PK hydration queries.
        overflow_rows = [
            {
                "workspace_id": ws,
                "host_id": f"{next_id + idx:032x}",
                "user_id": owner_overflow,
                "name": f"ov-{idx:05d}",
                "status": encode_host_status("offline"),
                "created_at": 1_000,
                "updated_at": 1_000,
                "deleted_at": 1_500,
            }
            for idx in range(host_store_mod._LIST_HOSTS_MAX_ROWS_SCANNED + 1)
        ]
        with engine.begin() as conn:
            for batch_start in range(0, len(overflow_rows), 1_000):
                conn.execute(insert(SqlHost), overflow_rows[batch_start : batch_start + 1_000])
        overflow_stmts: list[tuple[str, Any]] = []

        def _cap_ov(_conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool) -> None:
            if "FROM hosts" in stmt:
                overflow_stmts.append((stmt, params))

        event.listen(engine, "before_cursor_execute", _cap_ov)
        try:
            with pytest.raises(OmnigentError) as exc_info:
                host_store.list_hosts(owner_overflow)
        finally:
            event.remove(engine, "before_cursor_execute", _cap_ov)
        assert exc_info.value.code == ErrorCode.INTERNAL_ERROR
        assert len(overflow_stmts) == 21  # 20 x 500 + 1 x 1 sentinel
        assert sum(_extract_limits(s, p)[0] for s, p in overflow_stmts) == 10_001
        assert all("host_id IN (" not in s for s, _ in overflow_stmts)

        # Finite-pool regression: configure pool_size=1, max_overflow=0 BEFORE constructing
        # HostStore so production __init__ wires all session makers unmodified.
        from omnigent.db import utils as db_utils

        finite_uri = f"sqlite:///{tmp_path / 'finite_list_hosts.db'}"
        normalized_finite = db_utils.normalize_database_url(finite_uri)
        finite_engine = create_small_pool_engine(finite_uri, pool_size=1, pool_timeout=1)
        prev_finite = db_utils._engine_cache.pop(normalized_finite, None)
        db_utils._engine_cache[normalized_finite] = finite_engine
        try:
            finite_store = HostStore(finite_uri)
            with finite_engine.begin() as conn:
                conn.execute(insert(SqlHost), exact_rows + many_rows[:5])
            with shared_read_scope():
                assert finite_store.get_host(exact_rows[0]["host_id"]) is not None
                f_res = finite_store.list_hosts(owner_exact_500)
                assert len(f_res) == 500
                assert finite_store.get_host(exact_rows[0]["host_id"]) is not None
        finally:
            db_utils._engine_cache.pop(normalized_finite, None)
            if prev_finite is not None:
                prev_finite.dispose()
            finite_engine.dispose()


def test_bounded_list_hosts_d1_hydration_respects_100_bind_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real cloudflare_d1 dialect keeps hydration <=100 binds (workspace + user + <=98 ids)."""
    pytest.importorskip("sqlalchemy_cloudflare_d1")
    import json
    import sqlite3
    from typing import cast

    import httpx
    import respx
    from sqlalchemy import Table, create_engine

    from omnigent.db import utils as db_utils

    d1_base = "http://d1.test/list-hosts"
    d1_uri = "cloudflare_d1://acct:token@list_hosts_d1"
    txn_keywords = {"BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE"}
    monkeypatch.setenv("CF_D1_BASE_URL", d1_base)
    backing = sqlite3.connect(":memory:", isolation_level=None)
    recorded_calls: list[tuple[str, list[Any]]] = []

    def _d1_envelope(columns: list[str], rows: list[list[Any]]) -> dict[str, Any]:
        return {
            "success": True,
            "result": [
                {"results": {"columns": columns, "rows": rows}, "meta": {}, "success": True}
            ],
        }

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql = body["sql"]
        params = body.get("params") or []
        head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ""
        if head in txn_keywords:
            return httpx.Response(200, json=_d1_envelope([], []))
        recorded_calls.append((sql, list(params)))
        cur = backing.execute(sql, params)
        if cur.description:
            columns = [d[0] for d in cur.description]
            rows = [list(r) for r in cur.fetchall()]
        else:
            columns, rows = [], []
        return httpx.Response(200, json=_d1_envelope(columns, rows))

    normalized = db_utils.normalize_database_url(d1_uri)
    d1_owner = "d1-owner@example.com"
    other_owner = "d1-other@example.com"
    ws = current_workspace_id()
    with respx.mock(assert_all_called=False) as router:
        router.post(f"{d1_base}/raw").mock(side_effect=_handler)
        d1_engine = create_engine(d1_uri)
        db_utils._engine_cache[normalized] = d1_engine
        try:
            SqlHost.metadata.create_all(d1_engine, tables=[cast(Table, SqlHost.__table__)])
            store = HostStore(d1_uri)
            with d1_engine.begin() as conn:
                conn.execute(
                    insert(SqlHost),
                    [
                        {
                            "workspace_id": ws,
                            "host_id": f"{10_000 + idx:032x}",
                            "user_id": d1_owner,
                            "name": f"d1-{idx:03d}",
                            "status": encode_host_status("online"),
                            "created_at": 1_000,
                            "updated_at": 2_000 + idx,
                            "deleted_at": None,
                        }
                        for idx in range(105)
                    ]
                    + [
                        {
                            "workspace_id": ws,
                            "host_id": f"{20_000:032x}",
                            "user_id": other_owner,
                            "name": "other-host",
                            "status": encode_host_status("online"),
                            "created_at": 1_000,
                            "updated_at": 9_999,
                            "deleted_at": None,
                        }
                    ],
                )
            recorded_calls.clear()
            with serving_features({Feature.BOUNDED_STORE_READS}):
                hosts = store.list_hosts(d1_owner)
        finally:
            db_utils._engine_cache.pop(normalized, None)
            d1_engine.dispose()
            backing.close()

    assert len(hosts) == 105
    assert all(h.user_id == d1_owner for h in hosts)
    assert [h.updated_at for h in hosts] == sorted((h.updated_at for h in hosts), reverse=True)
    hydrate_calls = [(sql, params) for sql, params in recorded_calls if "host_id IN (" in sql]
    assert len(hydrate_calls) == 2
    assert [len(params) for _, params in hydrate_calls] == [100, 9]
    assert all(len(params) <= 100 for _, params in recorded_calls)
    assert all("user_id" in sql.split("WHERE", 1)[1] for sql, _ in hydrate_calls)


def test_get_host_returns_none_for_unknown(
    host_store: HostStore,
) -> None:
    """
    Verify that get_host returns None for a nonexistent host_id.

    If it raises or returns a default, the None-return contract is
    violated.
    """
    assert host_store.get_host("aababcc3941edb738172734a9ab7bb8c") is None


_LIVE_HOST = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
_TOMBSTONED_HOST = "b1b2c3d4e5f60718293a4b5c6d7e8f90"
_FRESH_HOST = "c1b2c3d4e5f60718293a4b5c6d7e8f90"


@pytest.mark.parametrize(
    ("host_id", "user_id", "name", "taken"),
    [
        pytest.param(_LIVE_HOST, "bob@example.com", "fresh", True, id="host-id-held"),
        pytest.param(_TOMBSTONED_HOST, "bob@example.com", "fresh", True, id="tombstoned-host-id"),
        pytest.param(_FRESH_HOST, "alice@example.com", "laptop", True, id="owner-name-held"),
        pytest.param(_FRESH_HOST, "alice@example.com", "retired", True, id="tombstoned-name"),
        pytest.param(_LIVE_HOST, "alice@example.com", "laptop", True, id="both-keys-one-row"),
        pytest.param(_FRESH_HOST, "bob@example.com", "laptop", False, id="name-of-other-owner"),
        pytest.param(_FRESH_HOST, "alice@example.com", "fresh", False, id="neither-key"),
    ],
)
def test_host_identity_taken(
    host_store: HostStore, db_uri: str, host_id: str, user_id: str, name: str, taken: bool
) -> None:
    """Either key counts, including a tombstoned row's, and only in the caller's workspace."""
    host_store.upsert_on_connect(host_id=_LIVE_HOST, name="laptop", user_id="alice@example.com")
    host_store.upsert_on_connect(
        host_id=_TOMBSTONED_HOST, name="retired", user_id="alice@example.com"
    )
    with Session(get_or_create_engine(db_uri)) as session:
        session.execute(
            update(SqlHost)
            .where(SqlHost.host_id == _TOMBSTONED_HOST)
            .values(deleted_at=now_epoch())
        )
        session.commit()

    assert host_store.host_identity_taken(host_id=host_id, user_id=user_id, name=name) is taken
    with workspace_scope(current_workspace_id() + 1):
        assert host_store.host_identity_taken(host_id=host_id, user_id=user_id, name=name) is False


def test_bounded_host_identity_taken_uses_hinted_point_lookups_and_matches_legacy(
    host_store: HostStore, db_uri: str
) -> None:
    """Bounded host_identity_taken splits into two LIMIT 1 unique-key lookups matching legacy."""
    engine = get_or_create_engine(db_uri)
    other_host = "44444444444444444444444444444444"

    # Empty table parity before seeding.
    with serving_features(set()) as active:
        assert (
            host_store.host_identity_taken(
                host_id=_FRESH_HOST, user_id="alice@example.com", name="fresh"
            )
            is False
        )
        active.add(Feature.BOUNDED_STORE_READS)
        assert (
            host_store.host_identity_taken(
                host_id=_FRESH_HOST, user_id="alice@example.com", name="fresh"
            )
            is False
        )

    host_store.upsert_on_connect(host_id=_LIVE_HOST, name="laptop", user_id="alice@example.com")
    host_store.upsert_on_connect(
        host_id=_TOMBSTONED_HOST, name="retired", user_id="alice@example.com"
    )
    host_store.upsert_on_connect(host_id=other_host, name="desktop", user_id="alice@example.com")
    with Session(engine) as session:
        session.execute(
            update(SqlHost)
            .where(SqlHost.host_id == _TOMBSTONED_HOST)
            .values(deleted_at=now_epoch())
        )
        session.commit()

    def _capture(fn: Any) -> tuple[bool, list[tuple[str, Any]]]:
        seen: list[tuple[str, Any]] = []

        def _on_exec(
            _conn: Any, _cur: Any, stmt: str, params: Any, _ctx: Any, _many: bool
        ) -> None:
            if "FROM hosts" in stmt:
                seen.append((stmt, params))

        event.listen(engine, "before_cursor_execute", _on_exec)
        try:
            res = fn()
        finally:
            event.remove(engine, "before_cursor_execute", _on_exec)
        return res, seen

    def _extract_limits(sql: str, params: Any) -> list[int]:
        if isinstance(params, dict):
            return [int(params[m.group(1)]) for m in re.finditer(r"LIMIT\s+%\(([^)]+)\)s", sql)]
        values: list[int] = []
        for match in re.finditer(r"LIMIT\s+(?:(\d+)|(\?)|(%s))", sql):
            if match.group(1) is not None:
                values.append(int(match.group(1)))
            elif match.group(2) is not None:
                values.append(int(params[sql[: match.start()].count("?")]))
            else:
                values.append(int(params[len(re.findall(r"(?<!%)%s", sql[: match.start()]))]))
        return values

    cases = [
        (_LIVE_HOST, "bob@example.com", "fresh", True),
        (str(uuid.UUID(_LIVE_HOST)), "bob@example.com", "fresh", True),
        (_TOMBSTONED_HOST, "bob@example.com", "fresh", True),
        (_FRESH_HOST, "alice@example.com", "laptop", True),
        (_FRESH_HOST, "alice@example.com", "retired", True),
        (_LIVE_HOST, "alice@example.com", "laptop", True),
        (_LIVE_HOST, "alice@example.com", "desktop", True),
        (_FRESH_HOST, "bob@example.com", "laptop", False),
        (_FRESH_HOST, "alice@example.com", "fresh", False),
        # Collation-sensitive case variant matches legacy on every engine.
        (_FRESH_HOST, "alice@example.com", "LAPTOP", engine.dialect.name == "mysql"),
    ]
    with serving_features(set()) as active:
        for hid, uid, nm, expected in cases:
            active.discard(Feature.BOUNDED_STORE_READS)
            off = host_store.host_identity_taken(host_id=hid, user_id=uid, name=nm)
            active.add(Feature.BOUNDED_STORE_READS)
            on = host_store.host_identity_taken(host_id=hid, user_id=uid, name=nm)
            assert on == off == expected, (hid, uid, nm)

        # Workspace isolation parity.
        with workspace_scope(current_workspace_id() + 1):
            active.add(Feature.BOUNDED_STORE_READS)
            assert (
                host_store.host_identity_taken(
                    host_id=_LIVE_HOST, user_id="alice@example.com", name="laptop"
                )
                is False
            )

        # SQL shape: flag OFF uses single EXISTS statement without FORCE INDEX.
        active.discard(Feature.BOUNDED_STORE_READS)
        off_res, off_stmts = _capture(
            lambda: host_store.host_identity_taken(
                host_id=_FRESH_HOST, user_id="alice@example.com", name="fresh"
            )
        )
        assert off_res is False and len(off_stmts) == 1
        assert "EXISTS" in off_stmts[0][0].upper() and "FORCE INDEX" not in off_stmts[0][0]

        # Flag ON short-circuits on host_id hit (1 statement, LIMIT 1, PRIMARY hint).
        active.add(Feature.BOUNDED_STORE_READS)
        hit_res, hit_stmts = _capture(
            lambda: host_store.host_identity_taken(
                host_id=_LIVE_HOST, user_id="bob@example.com", name="fresh"
            )
        )
        assert hit_res is True and len(hit_stmts) == 1
        assert "EXISTS" not in hit_stmts[0][0].upper()
        assert _extract_limits(*hit_stmts[0]) == [1]
        if engine.dialect.name == "mysql":
            assert "FORCE INDEX (PRIMARY)" in hit_stmts[0][0]

        # Flag ON issues both LIMIT 1 unique-key lookups on host_id miss.
        miss_res, miss_stmts = _capture(
            lambda: host_store.host_identity_taken(
                host_id=_FRESH_HOST, user_id="alice@example.com", name="laptop"
            )
        )
        assert miss_res is True and len(miss_stmts) == 2
        assert all(
            "EXISTS" not in s.upper() and _extract_limits(s, p) == [1] for s, p in miss_stmts
        )
        if engine.dialect.name == "mysql":
            assert "FORCE INDEX (PRIMARY)" in miss_stmts[0][0]
            assert "FORCE INDEX (uq_hosts_workspace_user_id_name)" in miss_stmts[1][0]


def test_upsert_replaces_host_id_on_owner_name_conflict(
    host_store: HostStore,
) -> None:
    """
    When a host reconnects with a new host_id (user regenerated
    config.yaml) but the same (owner, name), the store must update
    the existing row's host_id rather than creating a duplicate.

    If two rows exist after the second upsert, the unique constraint
    on (owner, name) is missing or the IntegrityError fallback is
    broken.
    """
    host_store.upsert_on_connect("660d14a93e762f508ff74112a7a81eea", "laptop", "eve@example.com")
    host_store.upsert_on_connect("9b4beb1282718551dd43288ed246fdae", "laptop", "eve@example.com")

    hosts = host_store.list_hosts("eve@example.com")
    # Exactly one row — the old host_id was replaced, not duplicated.
    assert len(hosts) == 1
    assert hosts[0].host_id == "9b4beb1282718551dd43288ed246fdae"
    assert hosts[0].name == "laptop"
    assert hosts[0].status == "online"

    # Old host_id is gone from the DB.
    assert host_store.get_host("660d14a93e762f508ff74112a7a81eea") is None


def test_upsert_conflict_preserves_created_at(
    host_store: HostStore,
) -> None:
    """
    When the (owner, name) conflict path replaces a host_id, the
    original created_at timestamp must be preserved.

    If created_at changes, the IntegrityError branch is overwriting
    it with the current time instead of leaving it untouched.
    """
    original = host_store.upsert_on_connect(
        "4a7dab2e281a9dc8db539e9f59919109",
        "arca",
        "frank@example.com",
    )
    original_created = original.created_at

    host_store.upsert_on_connect(
        "a9dac0e66482a6e9ab8a4aae5135f59b",
        "arca",
        "frank@example.com",
    )

    fetched = host_store.list_hosts("frank@example.com")
    assert len(fetched) == 1
    assert fetched[0].host_id == "a9dac0e66482a6e9ab8a4aae5135f59b"
    # created_at from the original registration is preserved.
    assert fetched[0].created_at == original_created
    # updated_at should be >= the original (reconnect bumps it).
    assert fetched[0].updated_at >= original_created


_RESERVED_HOST_ID = "ab" * 16


def _reserve(
    host_store: HostStore, *, owner: str = "alice@example.test", provider: str = "modal"
) -> Host | None:
    return host_store.reserve_sandbox_host(
        host_id=_RESERVED_HOST_ID, name="managed-host", user_id=owner, provider=provider
    )


def test_reservation_is_durable_offline_and_tokenless(host_store: HostStore, db_uri: str) -> None:
    reserved = _reserve(host_store)
    assert reserved is not None
    assert reserved == HostStore(db_uri).get_host(_RESERVED_HOST_ID)
    assert reserved.user_id == "alice@example.test"
    assert reserved.sandbox_provider == "modal"
    assert reserved.sandbox_id is None
    assert not host_store.is_online(_RESERVED_HOST_ID)
    with Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlHost, (current_workspace_id(), _RESERVED_HOST_ID))
        assert row is not None
        assert row.token_hash is None
        assert row.token_expires_at is None
    assert _reserve(host_store) == reserved


def test_reservation_preserves_live_host_and_credentials(host_store: HostStore) -> None:
    host_store.register_managed_host(
        host_id=_RESERVED_HOST_ID,
        name="existing-host",
        user_id="alice@example.test",
        token="launch-token",
        provider="modal",
        sandbox_id="existing-environment",
        token_expires_at=now_epoch() + 3600,
    )
    connected = host_store.upsert_on_connect(
        _RESERVED_HOST_ID,
        "existing-host",
        "alice@example.test",
        configured_harnesses={"codex": True},
        managed_token="launch-token",
    )
    assert _reserve(host_store) == connected
    assert host_store.resolve_launch_token(_RESERVED_HOST_ID, "launch-token") == connected
    assert host_store.is_online(_RESERVED_HOST_ID)


def test_reservation_rejects_another_owner(host_store: HostStore) -> None:
    connected = host_store.upsert_on_connect(
        _RESERVED_HOST_ID, "existing-host", "alice@example.test"
    )
    with pytest.raises(ValueError, match="different user"):
        _reserve(host_store, owner="bob@example.com")
    assert host_store.get_host(_RESERVED_HOST_ID) == connected


@pytest.mark.parametrize("existing_kind", ["external", "managed", "deleted"])
def test_reservation_refuses_name_owned_by_another_identity(
    host_store: HostStore, existing_kind: str
) -> None:
    other_id = "cd" * 16
    original = host_store.upsert_on_connect(other_id, "managed-host", "alice@example.test")
    if existing_kind != "external":
        original = host_store.bind_sandbox(other_id, provider="modal", sandbox_id="other")
    if existing_kind == "deleted":
        host_store.delete_host(other_id)
        original = None
    assert _reserve(host_store) is None
    assert host_store.get_host(_RESERVED_HOST_ID) is None
    assert host_store.get_host(other_id) == original


def test_reservation_is_workspace_scoped(host_store: HostStore) -> None:
    first = _reserve(host_store)
    with workspace_scope(current_workspace_id() + 1):
        second = _reserve(host_store, owner="bob@example.com")
        assert second is not None
        assert second.user_id == "bob@example.com"
    assert host_store.get_host(_RESERVED_HOST_ID) == first


def test_reservation_and_binding_reject_conflicting_sandbox(host_store: HostStore) -> None:
    _reserve(host_store)
    bound = host_store.bind_sandbox(
        _RESERVED_HOST_ID, provider="modal", sandbox_id="existing-environment"
    )
    assert bound is not None
    assert _reserve(host_store, provider="kubernetes") is None
    assert _reserve(host_store) == bound
    assert (
        host_store.bind_sandbox(
            _RESERVED_HOST_ID, provider="modal", sandbox_id="other-environment"
        )
        is None
    )
    assert (
        host_store.bind_sandbox(
            _RESERVED_HOST_ID, provider="kubernetes", sandbox_id="existing-environment"
        )
        is None
    )
    assert host_store.get_host(_RESERVED_HOST_ID) == bound


def test_reservation_cannot_revive_deleted_host(host_store: HostStore) -> None:
    _reserve(host_store)
    host_store.bind_sandbox(_RESERVED_HOST_ID, provider="modal", sandbox_id="environment")
    assert host_store.delete_host(_RESERVED_HOST_ID) is not None
    assert _reserve(host_store) is None
    assert (
        host_store.bind_sandbox(_RESERVED_HOST_ID, provider="modal", sandbox_id="environment")
        is None
    )
    assert host_store.get_host(_RESERVED_HOST_ID) is None


def test_stale_request_cannot_reserve_host(host_store: HostStore) -> None:
    with account_authority_scope("alice@example.test", "revoked-generation"):
        with pytest.raises(OmnigentError, match="authority has been revoked"):
            _reserve(host_store)
    assert host_store.get_host(_RESERVED_HOST_ID) is None


@pytest.mark.parametrize("operation", ["reserve", "bind"])
def test_sandbox_metadata_cannot_cross_account_generation(
    host_store: HostStore, db_uri: str, operation: str
) -> None:
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            insert(SqlUser).values(
                workspace_id=current_workspace_id(),
                id="alice@example.test",
                account_generation="old-generation",
            )
        )
    reserved = _reserve(host_store)
    with engine.begin() as connection:
        connection.execute(
            update(SqlUser)
            .where(
                SqlUser.workspace_id == current_workspace_id(), SqlUser.id == "alice@example.test"
            )
            .values(account_generation="new-generation")
        )
    with pytest.raises(OmnigentError, match="authority has been revoked"):
        if operation == "reserve":
            _reserve(host_store)
        else:
            host_store.bind_sandbox(_RESERVED_HOST_ID, provider="modal", sandbox_id="environment")
    assert host_store.get_host(_RESERVED_HOST_ID) == reserved


def test_connection_racing_reservation_keeps_managed_classification(host_store: HostStore) -> None:
    workspace_id = current_workspace_id()
    barrier = threading.Barrier(2)

    def connect() -> None:
        with workspace_scope(workspace_id):
            barrier.wait(timeout=5)
            host_store.upsert_on_connect(
                _RESERVED_HOST_ID,
                "managed-host",
                "alice@example.test",
                configured_harnesses={"codex": True},
            )

    def reserve() -> None:
        with workspace_scope(workspace_id):
            barrier.wait(timeout=5)
            assert _reserve(host_store) is not None

    with ThreadPoolExecutor(max_workers=2) as executor:
        connected = executor.submit(connect)
        reserved = executor.submit(reserve)
        connected.result(timeout=10)
        reserved.result(timeout=10)
    host = host_store.get_host(_RESERVED_HOST_ID)
    assert host is not None
    assert host.sandbox_provider == "modal"
    assert host.configured_harnesses == {"codex": True}
    assert host_store.is_online(_RESERVED_HOST_ID)


@pytest.mark.parametrize("loser", ["reservation", "connection"])
def test_insert_conflict_retry_adopts_the_competing_row(
    host_store: HostStore, monkeypatch: pytest.MonkeyPatch, loser: str
) -> None:
    """
    Reservation and connect both insert when the host row is missing. SQLite
    serializes writers, so the lost race is injected: the loser's first
    transaction fails after the other side committed, and its retry must adopt
    that row rather than raise or insert a duplicate.
    """
    operation = "reserve_sandbox_host" if loser == "reservation" else "upsert_host_on_connect"
    attempts: list[str] = []

    def connect() -> Host:
        return host_store.upsert_on_connect(
            _RESERVED_HOST_ID,
            "managed-host",
            "alice@example.test",
            configured_harnesses={"codex": True},
        )

    def lose_first_attempt(session_maker, operation_name, callback, **kwargs):
        if operation_name == operation:
            attempts.append(operation_name)
            if len(attempts) == 1:
                if loser == "reservation":
                    connect()
                else:
                    assert _reserve(host_store) is not None
                raise IntegrityError(
                    "UNIQUE constraint failed: hosts.workspace_id, hosts.host_id",
                    params={"host_id": _RESERVED_HOST_ID},
                    orig=Exception("duplicate primary key"),
                )
        return run_write_transaction(session_maker, operation_name, callback, **kwargs)

    monkeypatch.setattr("omnigent.stores.host_store.run_write_transaction", lose_first_attempt)
    host = _reserve(host_store) if loser == "reservation" else connect()
    assert attempts == [operation, operation]
    assert host is not None
    assert host.status == "online"
    assert host.sandbox_provider == "modal"
    assert host.configured_harnesses == {"codex": True}
    assert host_store.get_host(_RESERVED_HOST_ID) == host


@pytest.mark.parametrize("connection_state", ["offline", "stale", "live"])
@pytest.mark.parametrize("retry_dialect", [None, "mysql", "cockroachdb"])
def test_binding_preserves_connection_liveness(
    host_store: HostStore,
    db_uri: str,
    connection_state: str,
    retry_dialect: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if connection_state != "offline":
        host_store.upsert_on_connect(_RESERVED_HOST_ID, "managed-host", "alice@example.test")
    if connection_state == "stale":
        _set_updated_at(db_uri, _RESERVED_HOST_ID, 1)
    reserved = _reserve(host_store)
    assert reserved is not None
    attempts = 0

    class ConcurrencyFailure(Exception):
        sqlstate = "40001"

    def fail_first_flush(session, _context):
        nonlocal attempts
        if any(
            isinstance(row, SqlHost) and row.sandbox_id == "environment" for row in session.dirty
        ):
            attempts += 1
            if attempts == 1:
                raise DBAPIError("UPDATE hosts", {}, ConcurrencyFailure(1213, "deadlock"), False)

    # Inject the server's concurrency error after a real write, retaining rollback and retry.
    engine = get_or_create_engine(db_uri)
    with monkeypatch.context() as patch:
        if retry_dialect is not None:
            patch.setattr(engine.dialect, "name", retry_dialect)
            event.listen(Session, "after_flush", fail_first_flush)
        try:
            bound = host_store.bind_sandbox(
                _RESERVED_HOST_ID, provider="modal", sandbox_id="environment"
            )
        finally:
            if retry_dialect is not None:
                event.remove(Session, "after_flush", fail_first_flush)
    assert attempts == (0 if retry_dialect is None else 2)
    assert bound is not None
    if connection_state == "live":
        assert bound.updated_at == reserved.updated_at
        assert bound.status == "online"
    else:
        assert bound.updated_at >= reserved.updated_at
        assert bound.status == "offline"
    assert host_store.is_online(_RESERVED_HOST_ID) == (connection_state == "live")
    connected = host_store.upsert_on_connect(
        _RESERVED_HOST_ID, "managed-host", "alice@example.test"
    )
    assert connected.sandbox_provider == "modal"
    assert connected.sandbox_id == "environment"
    assert host_store.is_online(_RESERVED_HOST_ID)


def test_binding_cannot_reactivate_sandbox_pending_termination(host_store: HostStore) -> None:
    assert host_store.bind_sandbox(_RESERVED_HOST_ID, provider="modal", sandbox_id="old") is None
    _reserve(host_store)
    bound = host_store.bind_sandbox(_RESERVED_HOST_ID, provider="modal", sandbox_id="old")
    assert bound is not None
    assert host_store.detach_stale_managed_sandbox(
        _RESERVED_HOST_ID, sandbox_id="old", expected_updated_at=bound.updated_at
    )
    assert host_store.bind_sandbox(_RESERVED_HOST_ID, provider="modal", sandbox_id="old") is None
    replacement = host_store.bind_sandbox(_RESERVED_HOST_ID, provider="modal", sandbox_id="new")
    assert replacement is not None
    assert replacement.sandbox_id == "new"
    assert replacement.terminating_sandbox_id == "old"


# ── Managed-host credential methods ────────────────────────


def test_register_managed_host_and_resolve_token_roundtrip(db_uri: str) -> None:
    """
    The raw launch token resolves back to the full pre-registered host
    — owner, provider, sandbox id intact, status ``"offline"`` until
    the host actually connects. This is the credential path the host
    tunnel authenticates managed hosts with; a content mismatch here
    means the wrong user owns the host.
    """
    store = HostStore(db_uri)
    store.register_managed_host(
        host_id="e932ccae9eeb8f2a86f7ebfc5089c28d",
        name="managed-m1",
        user_id="alice@example.com",
        token="raw-launch-token-1",
        provider="modal",
        sandbox_id="sb-m1",
        token_expires_at=now_epoch() + 3600,
    )

    resolved = store.resolve_launch_token("e932ccae9eeb8f2a86f7ebfc5089c28d", "raw-launch-token-1")
    assert resolved is not None
    assert resolved.host_id == "e932ccae9eeb8f2a86f7ebfc5089c28d"
    assert resolved.name == "managed-m1"
    assert resolved.user_id == "alice@example.com"
    assert resolved.sandbox_provider == "modal"
    assert resolved.sandbox_id == "sb-m1"
    # Pre-registered, not yet connected.
    assert resolved.status == "offline"


def test_resolve_launch_token_rejects_unknown_and_expired(db_uri: str) -> None:
    """
    Unknown tokens and expired tokens must NOT authenticate — the
    expiry is what keeps a token leaked from a long-dead sandbox from
    registering a host as its owner forever.
    """
    store = HostStore(db_uri)
    store.register_managed_host(
        host_id="e5e05ec590da46a0e27bb138d343ffe7",
        name="managed-m2",
        user_id="alice@example.com",
        token="raw-launch-token-2",
        provider="modal",
        sandbox_id="sb-m2",
        # Already expired.
        token_expires_at=now_epoch() - 1,
    )

    # Unknown host id: nothing to resolve.
    assert store.resolve_launch_token("00000000000000000000000000000000", "no-such-token") is None
    # Known host, but its token is already expired.
    assert (
        store.resolve_launch_token("e5e05ec590da46a0e27bb138d343ffe7", "raw-launch-token-2")
        is None
    )


def test_replace_managed_host_sandbox_rotates_credential(db_uri: str) -> None:
    """
    Replacing the sandbox generation rotates its credential while preserving
    the durable host identity and session bindings.
    """
    store = HostStore(db_uri)
    first = store.register_managed_host(
        host_id="a687a760841c785578a03f4677f8db3c",
        name="managed-m3",
        user_id="alice@example.com",
        token="generation-1-token",
        provider="modal",
        sandbox_id="sb-gen1",
        token_expires_at=now_epoch() + 3600,
    )

    second = store.replace_managed_host_sandbox(
        host_id="a687a760841c785578a03f4677f8db3c",
        user_id="alice@example.com",
        token="generation-2-token",
        provider="modal",
        sandbox_id="sb-gen2",
        token_expires_at=now_epoch() + 3600,
    )
    assert second is not None

    # Same durable identity, fresh backing sandbox.
    assert second.host_id == first.host_id
    assert second.created_at == first.created_at
    assert second.sandbox_id == "sb-gen2"
    # Generation-1 token is revoked by the overwrite; generation-2
    # resolves to the same host now backed by the new sandbox.
    assert (
        store.resolve_launch_token("a687a760841c785578a03f4677f8db3c", "generation-1-token")
        is None
    )
    resolved = store.resolve_launch_token("a687a760841c785578a03f4677f8db3c", "generation-2-token")
    assert resolved is not None
    assert resolved.host_id == "a687a760841c785578a03f4677f8db3c"
    assert resolved.sandbox_id == "sb-gen2"


def test_managed_columns_survive_connect(db_uri: str) -> None:
    """
    The tunnel's ``upsert_on_connect`` (which fires when the sandbox
    host registers) must flip the pre-registered row online WITHOUT
    clobbering the managed columns — they are what session-delete
    later uses to terminate the right sandbox.
    """
    store = HostStore(db_uri)
    store.register_managed_host(
        host_id="d55a61010459cea88ed2af0fe916139b",
        name="managed-m4",
        user_id="alice@example.com",
        token="raw-launch-token-4",
        provider="modal",
        sandbox_id="sb-m4",
        token_expires_at=now_epoch() + 3600,
    )

    connected = store.upsert_on_connect(
        host_id="d55a61010459cea88ed2af0fe916139b",
        name="managed-m4",
        user_id="alice@example.com",
        managed_token="raw-launch-token-4",
    )

    assert connected.status == "online"
    assert connected.sandbox_provider == "modal"
    assert connected.sandbox_id == "sb-m4"
    # The credential still resolves after connect.
    assert (
        store.resolve_launch_token("d55a61010459cea88ed2af0fe916139b", "raw-launch-token-4")
        is not None
    )


def test_delete_host_hides_row_and_retains_cleanup_tombstone(db_uri: str) -> None:
    """
    Logical deletion removes the host from user-visible reads and revokes its
    token while retaining the sandbox id until cleanup succeeds.
    """
    store = HostStore(db_uri)
    store.register_managed_host(
        host_id="dcf4eb5fc0b04985ec45f79cfda95566",
        name="managed-m5",
        user_id="alice@example.com",
        token="raw-launch-token-5",
        provider="modal",
        sandbox_id="sb-m5",
        token_expires_at=now_epoch() + 3600,
    )

    host_id = "dcf4eb5fc0b04985ec45f79cfda95566"
    assert store.get_hosts({host_id}) == {host_id: store.get_host(host_id)}
    deleted = store.delete_host(host_id)
    assert deleted is not None
    assert deleted.sandbox_id == "sb-m5"
    assert store.get_host(host_id) is None
    assert store.get_hosts({host_id}) == {}
    assert (
        store.resolve_launch_token("dcf4eb5fc0b04985ec45f79cfda95566", "raw-launch-token-5")
        is None
    )
    assert store.list_hosts("alice@example.com") == []
    retry = store.delete_host("dcf4eb5fc0b04985ec45f79cfda95566")
    assert retry is not None
    assert retry.deleted_at is not None
    assert retry.sandbox_id == "sb-m5"

    cleanup = [
        host for _, host in store.list_current_managed_sandbox_hosts_page(after=None, limit=10)
    ]
    assert [host.host_id for host in cleanup] == ["dcf4eb5fc0b04985ec45f79cfda95566"]
    assert cleanup[0].deleted_at == retry.deleted_at
    assert store.mark_sandbox_terminated(
        "dcf4eb5fc0b04985ec45f79cfda95566",
        sandbox_id="sb-m5",
    )
    assert store.list_current_managed_sandbox_hosts_page(after=None, limit=10) == []
    assert store.list_terminating_managed_sandbox_hosts_page(after=None, limit=10) == []

    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        assert session.get(SqlHost, (0, "dcf4eb5fc0b04985ec45f79cfda95566")) is None


@pytest.mark.parametrize("cleanup_before_delete", [False, True])
def test_stale_completion_removes_host_deleted_after_detach(
    db_uri: str, cleanup_before_delete: bool
) -> None:
    from omnigent.db.db_models import SqlPreference

    store = HostStore(db_uri)
    host_id = "405a78021f6648e5ae887350047f76b5"
    original = store.register_managed_host(
        host_id=host_id,
        name="managed-detach-delete-complete",
        user_id="alice@example.com",
        token="detach-delete-token",
        provider="modal",
        sandbox_id="detach-delete-sandbox",
        token_expires_at=now_epoch() + 3600,
    )
    assert store.claim_managed_recovery(original, "recovery-token")
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add(
            SqlPreference(
                workspace_id=current_workspace_id(),
                user_id="__host_lifecycle__",
                key="retained_sandbox:" + host_id,
                value="deleted-task",
            )
        )
        session.commit()
    assert store.detach_stale_managed_sandbox(
        host_id,
        sandbox_id="detach-delete-sandbox",
        expected_updated_at=original.updated_at,
    )
    if cleanup_before_delete:
        assert store.mark_sandbox_terminated(host_id, sandbox_id="detach-delete-sandbox")
    deleted = store.delete_host(host_id)
    assert deleted is not None
    if not cleanup_before_delete:
        assert deleted.deleted_at is not None
        assert deleted.terminating_sandbox_id == "detach-delete-sandbox"
        assert store.mark_sandbox_terminated(host_id, sandbox_id="detach-delete-sandbox")

    with Session(engine) as session:
        assert session.get(SqlHost, (0, host_id)) is None
        for prefix in ("recovery:", "retained_sandbox:"):
            assert (
                session.get(
                    SqlPreference, (current_workspace_id(), "__host_lifecycle__", prefix + host_id)
                )
                is None
            )


def _lifecycle_leases(db_uri: str, host_id: str) -> set[str]:
    """The lease kinds still stored for *host_id*."""
    with Session(get_or_create_engine(db_uri)) as session:
        return {
            kind
            for kind in ("recovery", MANAGED_RESUME_LEASE)
            if session.get(
                SqlPreference, (current_workspace_id(), "__host_lifecycle__", f"{kind}:{host_id}")
            )
            is not None
        }


@pytest.mark.parametrize("single_flight", [False, True], ids=["off-keeps", "on-removes"])
def test_host_removal_takes_a_dead_replicas_resume_lease_only_with_single_flight(
    host_store: HostStore, db_uri: str, single_flight: bool
) -> None:
    """Off, removing a host deletes the lifecycle keys it always did, so a resume lease a
    replica died holding stays; on, that lease goes with the host."""
    host = host_store.register_managed_host(
        host_id=uuid.uuid4().hex,
        name="managed-dead-resume",
        user_id="alice@example.com",
        token="dead-resume-token",
        provider="modal",
        sandbox_id="dead-resume-sandbox",
        token_expires_at=now_epoch() + 3600,
    )
    assert host_store.claim_managed_recovery(host, "relaunch")
    assert host_store.claim_managed_recovery(host, "dead-replica", lease=MANAGED_RESUME_LEASE)

    with serving_features({Feature.MANAGED_RESUME_SINGLE_FLIGHT} if single_flight else set()):
        assert host_store.delete_host(host.host_id) is not None
        assert host_store.mark_sandbox_terminated(host.host_id, sandbox_id="dead-resume-sandbox")

    assert host_store.get_host(host.host_id, include_deleted=True) is None
    assert _lifecycle_leases(db_uri, host.host_id) == (
        set() if single_flight else {MANAGED_RESUME_LEASE}
    )


def test_replace_managed_host_sandbox_cannot_recreate_missing_host(db_uri: str) -> None:
    store = HostStore(db_uri)

    assert (
        store.replace_managed_host_sandbox(
            host_id="c48e6fda4172492aa60ec299e5ce01d3",
            user_id="alice@example.com",
            token="too-late-token",
            provider="modal",
            sandbox_id="sb-too-late",
            token_expires_at=now_epoch() + 3600,
        )
        is None
    )
    assert store.resolve_launch_token("c48e6fda4172492aa60ec299e5ce01d3", "too-late-token") is None


def test_replace_managed_host_sandbox_cannot_revive_deleted_tombstone(db_uri: str) -> None:
    store = HostStore(db_uri)
    host_id = "be41c27f5a6746db8178096b13685b44"
    store.register_managed_host(
        host_id=host_id,
        name="managed-deleted-replace",
        user_id="alice@example.com",
        token="original-token",
        provider="modal",
        sandbox_id="original-sandbox",
        token_expires_at=now_epoch() + 3600,
    )
    assert store.delete_host(host_id) is not None

    assert (
        store.replace_managed_host_sandbox(
            host_id=host_id,
            user_id="alice@example.com",
            token="replacement-token",
            provider="modal",
            sandbox_id="replacement-sandbox",
            token_expires_at=now_epoch() + 3600,
        )
        is None
    )
    tombstones = [
        host for _, host in store.list_current_managed_sandbox_hosts_page(after=None, limit=10)
    ]
    assert [(host.host_id, host.sandbox_id) for host in tombstones] == [
        (host_id, "original-sandbox")
    ]
    assert store.resolve_launch_token(host_id, "replacement-token") is None


def test_delete_host_serializes_with_sandbox_replacement(db_uri: str) -> None:
    """Deletion and generation replacement cannot commit from stale snapshots."""
    engine = get_or_create_engine(db_uri)
    if engine.dialect.name != "sqlite":
        pytest.skip("exercises SQLite BEGIN IMMEDIATE behavior")

    store = HostStore(db_uri)
    host_id = "d8881fae47e94a15a8f21688e0a5d1bf"
    store.register_managed_host(
        host_id=host_id,
        name="managed-delete-replace-race",
        user_id="alice@example.com",
        token="generation-a-token",
        provider="modal",
        sandbox_id="generation-a",
        token_expires_at=now_epoch() + 3600,
    )

    delete_before_write = threading.Event()
    replacement_contending = threading.Event()
    release_delete = threading.Event()
    results: dict[str, Host | None] = {}
    errors: list[BaseException] = []

    def before_cursor_execute(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        normalized = statement.strip().upper()
        thread_name = threading.current_thread().name
        if thread_name == "delete-host" and normalized.startswith(
            "UPDATE OMNIGENT_CONVERSATION_METADATA"
        ):
            delete_before_write.set()
            assert release_delete.wait(timeout=10)
        if thread_name == "replace-host" and normalized.startswith("BEGIN IMMEDIATE"):
            replacement_contending.set()

    def after_cursor_execute(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if (
            threading.current_thread().name == "replace-host"
            and statement.strip().upper().startswith("UPDATE HOSTS")
        ):
            replacement_contending.set()

    def delete() -> None:
        try:
            results["deleted"] = store.delete_host(host_id)
        except BaseException as exc:
            errors.append(exc)

    def replace() -> None:
        try:
            results["replacement"] = store.replace_managed_host_sandbox(
                host_id=host_id,
                user_id="alice@example.com",
                token="generation-b-token",
                provider="modal",
                sandbox_id="generation-b",
                token_expires_at=now_epoch() + 3600,
            )
        except BaseException as exc:
            errors.append(exc)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    event.listen(engine, "after_cursor_execute", after_cursor_execute)
    delete_thread = threading.Thread(target=delete, name="delete-host")
    replace_thread = threading.Thread(target=replace, name="replace-host")
    try:
        delete_thread.start()
        assert delete_before_write.wait(timeout=10)
        replace_thread.start()
        assert replacement_contending.wait(timeout=10)
        release_delete.set()
        delete_thread.join(timeout=10)
        replace_thread.join(timeout=10)
    finally:
        release_delete.set()
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
        event.remove(engine, "after_cursor_execute", after_cursor_execute)

    assert not delete_thread.is_alive()
    assert not replace_thread.is_alive()
    assert errors == []
    deleted = results["deleted"]
    assert deleted is not None
    assert deleted.sandbox_id == "generation-a"
    assert results["replacement"] is None
    assert store.get_host(host_id) is None


def test_managed_sandbox_reaper_pages_and_compare_clear_span_workspaces(
    db_uri: str,
) -> None:
    """The reaper keyset spans workspaces and clears one exact generation."""
    store = HostStore(db_uri)
    host_11 = "d6cb45e67d3d4bdbbff1b45d5c408e11"
    host_22 = "60a41477758b4b4c9f3072dd47009522"
    with workspace_scope(11):
        store.register_managed_host(
            host_id=host_11,
            name="managed-11",
            user_id="alice@example.com",
            token="token-11",
            provider="modal",
            sandbox_id="sb-11",
            token_expires_at=now_epoch() + 3600,
        )
    with workspace_scope(22):
        store.register_managed_host(
            host_id=host_22,
            name="managed-22",
            user_id="bob@example.com",
            token="token-22",
            provider="e2b",
            sandbox_id="sb-22",
            token_expires_at=now_epoch() + 3600,
        )

    first_page = store.list_current_managed_sandbox_hosts_page(after=None, limit=1)
    assert [(workspace_id, host.host_id) for workspace_id, host in first_page] == [(11, host_11)]
    first_host = first_page[0][1]
    assert first_host.sandbox_id == "sb-11"
    second_page = store.list_current_managed_sandbox_hosts_page(
        after=("sb-11", 11, host_11),
        limit=1,
    )
    assert [(workspace_id, host.host_id) for workspace_id, host in second_page] == [(22, host_22)]
    assert (
        store.list_current_managed_sandbox_hosts_page(
            after=("sb-22", 22, host_22),
            limit=1,
        )
        == []
    )

    with workspace_scope(11):
        last_seen_at = first_host.updated_at
        assert (
            store.detach_stale_managed_sandbox(
                host_11,
                sandbox_id="sb-other",
                expected_updated_at=last_seen_at,
            )
            is False
        )
        assert (
            store.detach_stale_managed_sandbox(
                host_11,
                sandbox_id="sb-11",
                expected_updated_at=last_seen_at,
            )
            is True
        )
        detached = store.get_host(host_11)
        assert detached is not None
        assert detached.status == "offline"
        assert detached.updated_at == last_seen_at
        assert detached.sandbox_provider == "modal"
        assert detached.sandbox_id is None
        assert detached.terminating_sandbox_id == "sb-11"
        assert store.resolve_launch_token(host_11, "token-11") is None
        assert (
            store.mark_sandbox_terminated(
                host_11,
                sandbox_id="sb-other",
            )
            is False
        )
        assert (
            store.mark_sandbox_terminated(
                host_11,
                sandbox_id="sb-11",
            )
            is True
        )
        reaped = store.get_host(host_11)
        assert reaped is not None
        assert reaped.sandbox_id is None
        assert reaped.terminating_sandbox_id is None

    assert store.list_terminating_managed_sandbox_hosts_page(after=None, limit=1) == []
    remaining = store.list_current_managed_sandbox_hosts_page(after=None, limit=1)
    assert [(workspace_id, host.host_id) for workspace_id, host in remaining] == [(22, host_22)]


@pytest.mark.parametrize(
    ("slot", "index_name"),
    [
        ("sandbox_id", "ix_hosts_sandbox_scan"),
        ("terminating_sandbox_id", "ix_hosts_terminating_sandbox_scan"),
    ],
)
def test_managed_sandbox_reaper_mysql_deep_page_seeks_to_the_cursor(
    db_uri: str, slot: str, index_name: str
) -> None:
    """On MySQL a reaper page deep in either sandbox-id slot examines O(limit) rows."""
    store = HostStore(db_uri)
    if store._engine.dialect.name != "mysql":
        pytest.skip("MySQL execution-plan regression")
    list_page = (
        store.list_current_managed_sandbox_hosts_page
        if slot == "sandbox_id"
        else store.list_terminating_managed_sandbox_hosts_page
    )
    now = now_epoch()
    # Six hosts share each sandbox ID, two per workspace, so the deep page starts inside
    # an equal (sandbox ID, workspace) prefix and then crosses workspaces and sandbox IDs.
    rows = [
        {
            "workspace_id": 1 + index % 6 // 2,
            "host_id": uuid.UUID(int=index + 1).hex,
            "user_id": "alice@example.com",
            "name": f"managed-{index}",
            "status": encode_host_status("offline"),
            "created_at": now,
            "updated_at": now,
            "sandbox_provider": "modal",
            slot: f"sb-{index // 6:04d}",
        }
        for index in range(600)
    ]
    with store._engine.begin() as connection:
        connection.execute(insert(SqlHost), rows)
        connection.exec_driver_sql("ANALYZE TABLE hosts").all()
    keys = sorted((row[slot], row["workspace_id"], row["host_id"]) for row in rows)
    workspace_id, last = list_page(after=None, limit=499)[-1]
    cursor = (getattr(last, slot), workspace_id, last.host_id)
    assert cursor == keys[498]
    plans: list[str] = []

    def explain(conn: Any, _cursor: object, statement: str, params: object, *_: object) -> None:
        if statement.startswith("SELECT hosts.") and "LIMIT" in statement:
            plans.append(conn.exec_driver_sql("EXPLAIN ANALYZE " + statement, params).scalar_one())

    event.listen(store._engine, "before_cursor_execute", explain)
    try:
        page = list_page(after=cursor, limit=50)
    finally:
        event.remove(store._engine, "before_cursor_execute", explain)

    walked = [(getattr(host, slot), workspace, host.host_id) for workspace, host in page]
    assert walked == keys[499:549]
    assert len(plans) == 1
    assert f"Index range scan on hosts using {index_name}" in plans[0], plans[0]
    examined = [
        float(value) for value in re.findall(r"actual time=[^)]*? rows=([\d.]+)", plans[0])
    ]
    assert examined and max(examined) <= 51, plans[0]


def test_detach_and_resume_rearm_are_atomic_competitors(db_uri: str) -> None:
    store = HostStore(db_uri)
    host_id = "2bc4d1fa28934f579ae62b6d40b23e53"
    store.register_managed_host(
        host_id=host_id,
        name="managed-race",
        user_id="alice@example.com",
        token="old-token",
        provider="modal",
        sandbox_id="sb-race",
        token_expires_at=now_epoch() + 3600,
    )
    _set_updated_at(db_uri, host_id, 100)
    stale = store.get_host(host_id)
    assert stale is not None

    armed = store.rearm_managed_host(
        host_id,
        sandbox_id="sb-race",
        expected_updated_at=stale.updated_at,
        token="resume-token",
        token_expires_at=now_epoch() + 3600,
    )
    assert armed is not None
    assert armed.status == "offline"
    assert (
        store.detach_stale_managed_sandbox(
            host_id,
            sandbox_id="sb-race",
            expected_updated_at=stale.updated_at,
        )
        is False
    )
    assert store.resolve_launch_token(host_id, "resume-token") is not None

    current = store.get_host(host_id)
    assert current is not None
    assert (
        store.detach_stale_managed_sandbox(
            host_id,
            sandbox_id="sb-race",
            expected_updated_at=current.updated_at,
        )
        is True
    )
    assert (
        store.rearm_managed_host(
            host_id,
            sandbox_id="sb-race",
            expected_updated_at=current.updated_at,
            token="too-late-token",
            token_expires_at=now_epoch() + 3600,
        )
        is None
    )
    assert store.resolve_launch_token(host_id, "too-late-token") is None


def test_pending_cleanup_rejects_reused_active_sandbox_id(db_uri: str) -> None:
    store = HostStore(db_uri)
    host_id = "97d1c9ac65124fb8ba452f6ba5269d0c"
    registered = store.register_managed_host(
        host_id=host_id,
        name="managed-reused-id",
        user_id="alice@example.com",
        token="old-generation-token",
        provider="blaxel",
        sandbox_id="managed-reused-id",
        token_expires_at=now_epoch() + 3600,
    )
    assert store.detach_stale_managed_sandbox(
        host_id,
        sandbox_id="managed-reused-id",
        expected_updated_at=registered.updated_at,
    )

    with pytest.raises(ValueError, match="still pending termination"):
        store.replace_managed_host_sandbox(
            host_id=host_id,
            user_id="alice@example.com",
            token="new-generation-token",
            provider="blaxel",
            sandbox_id="managed-reused-id",
            token_expires_at=now_epoch() + 3600,
        )

    current = store.get_host(host_id)
    assert current is not None
    assert current.sandbox_id is None
    assert current.terminating_sandbox_id == "managed-reused-id"
    assert store.resolve_launch_token(host_id, "new-generation-token") is None


def test_pending_cleanup_does_not_block_rearming_new_generation(db_uri: str) -> None:
    store = HostStore(db_uri)
    host_id = "ae83022f168b4897a72933734a2d0c3d"
    old = store.register_managed_host(
        host_id=host_id,
        name="managed-rearm-new",
        user_id="alice@example.com",
        token="old-generation-token",
        provider="modal",
        sandbox_id="sb-old",
        token_expires_at=now_epoch() + 3600,
    )
    assert store.detach_stale_managed_sandbox(
        host_id,
        sandbox_id="sb-old",
        expected_updated_at=old.updated_at,
    )
    current = store.replace_managed_host_sandbox(
        host_id=host_id,
        user_id="alice@example.com",
        token="new-generation-token",
        provider="modal",
        sandbox_id="sb-new",
        token_expires_at=now_epoch() + 3600,
    )
    assert current is not None

    rearmed = store.rearm_managed_host(
        host_id,
        sandbox_id="sb-new",
        expected_updated_at=current.updated_at,
        token="resume-new-generation-token",
        token_expires_at=now_epoch() + 3600,
    )

    assert rearmed is not None
    assert rearmed.sandbox_id == "sb-new"
    assert rearmed.terminating_sandbox_id == "sb-old"
    assert store.resolve_launch_token(host_id, "resume-new-generation-token") is not None


def test_managed_connect_revalidates_token_after_detach(db_uri: str) -> None:
    store = HostStore(db_uri)
    host_id = "769e5fd3b45a47a79cadad2dfeab3c8c"
    registered = store.register_managed_host(
        host_id=host_id,
        name="managed-connect-race",
        user_id="alice@example.com",
        token="old-connect-token",
        provider="modal",
        sandbox_id="sb-connect-old",
        token_expires_at=now_epoch() + 3600,
    )
    assert store.detach_stale_managed_sandbox(
        host_id,
        sandbox_id="sb-connect-old",
        expected_updated_at=registered.updated_at,
    )

    with pytest.raises(ValueError, match="no longer valid"):
        store.upsert_on_connect(
            host_id=host_id,
            name="managed-connect-race",
            user_id="alice@example.com",
            managed_token="old-connect-token",
        )

    store.replace_managed_host_sandbox(
        host_id=host_id,
        user_id="alice@example.com",
        token="new-connect-token",
        provider="modal",
        sandbox_id="sb-connect-new",
        token_expires_at=now_epoch() + 3600,
    )
    connected = store.upsert_on_connect(
        host_id=host_id,
        name="managed-connect-race",
        user_id="alice@example.com",
        managed_token="new-connect-token",
    )
    assert connected.status == "online"
    assert connected.sandbox_id == "sb-connect-new"
    assert connected.terminating_sandbox_id == "sb-connect-old"


def test_revoke_launch_token_keeps_row_but_stops_resolution(db_uri: str) -> None:
    """
    ``revoke_launch_token`` is the relaunch-failure cleanup: the
    credential stops authenticating but the durable host row stays, so
    the session binding survives for a retry. Contrast ``delete_host``
    (full teardown). Unknown hosts are a safe no-op for racing cleanup.
    """
    store = HostStore(db_uri)
    store.register_managed_host(
        host_id="f59827fa9468170e62cf28104d2a5251",
        name="managed-revoke",
        user_id="alice@example.com",
        token="raw-launch-token-revoke",
        provider="modal",
        sandbox_id="sb-revoke",
        token_expires_at=now_epoch() + 3600,
    )
    # Sanity: the token resolves before the revoke — without this, a
    # broken register would make the post-revoke assertion vacuous.
    assert (
        store.resolve_launch_token("f59827fa9468170e62cf28104d2a5251", "raw-launch-token-revoke")
        is not None
    )

    store.revoke_launch_token("f59827fa9468170e62cf28104d2a5251")

    # The credential is dead but the row (and its managed binding)
    # survives — a deleted row here would null the session's host_id.
    assert (
        store.resolve_launch_token("f59827fa9468170e62cf28104d2a5251", "raw-launch-token-revoke")
        is None
    )
    host = store.get_host("f59827fa9468170e62cf28104d2a5251")
    assert host is not None
    assert host.sandbox_provider == "modal"
    # Unknown host: no-op, not an error.
    store.revoke_launch_token("b4cfac8495d21e1a300c27de5203e52d")


def test_managed_host_raw_token_never_stored(db_uri: str) -> None:
    """
    Only the SHA-256 digest is persisted: a database leak must not
    leak usable host credentials.
    """
    from sqlalchemy import select

    from omnigent.stores.host_store import hash_host_launch_token

    store = HostStore(db_uri)
    store.register_managed_host(
        host_id="64c92d9b75006275f995c5041380a170",
        name="managed-m6",
        user_id="alice@example.com",
        token="raw-launch-token-6",
        provider="modal",
        sandbox_id="sb-m6",
        token_expires_at=now_epoch() + 3600,
    )

    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        row = session.execute(
            select(SqlHost).where(SqlHost.host_id == "64c92d9b75006275f995c5041380a170")
        ).scalar_one()
        assert row.token_hash == hash_host_launch_token("raw-launch-token-6")
        assert row.token_hash != "raw-launch-token-6"


def test_replace_managed_host_sandbox_refuses_cross_owner(db_uri: str) -> None:
    """
    Replacing an existing host under another owner fails closed and leaves the
    original credential intact.
    """
    store = HostStore(db_uri)
    store.register_managed_host(
        host_id="58f80f7592c6a72ba121eb5aedde8a82",
        name="managed-m7",
        user_id="alice@example.com",
        token="alice-token-7",
        provider="modal",
        sandbox_id="sb-m7",
        token_expires_at=now_epoch() + 3600,
    )

    with pytest.raises(ValueError, match="different user"):
        store.replace_managed_host_sandbox(
            host_id="58f80f7592c6a72ba121eb5aedde8a82",
            user_id="bob@example.com",
            token="bob-token-7",
            provider="modal",
            sandbox_id="sb-m7-bob",
            token_expires_at=now_epoch() + 3600,
        )

    # Alice's credential and binding are untouched; Bob's token never
    # became valid.
    resolved = store.resolve_launch_token("58f80f7592c6a72ba121eb5aedde8a82", "alice-token-7")
    assert resolved is not None
    assert resolved.user_id == "alice@example.com"
    assert resolved.sandbox_id == "sb-m7"
    # Bob's token never armed Alice's host: it does not match the stored digest.
    assert store.resolve_launch_token("58f80f7592c6a72ba121eb5aedde8a82", "bob-token-7") is None


def test_recovery_fences_expired_attempts_and_connected_hosts(
    host_store: HostStore, db_uri: str, monkeypatch
) -> None:
    started_at = now_epoch()
    monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: started_at)
    host = host_store.register_managed_host(
        host_id=uuid.uuid4().hex,
        name="shared",
        user_id="alice",
        token="initial",
        provider="modal",
        sandbox_id="old",
        token_expires_at=now_epoch() + 1000,
    )
    with pytest.raises(ValueError, match="no longer available"):
        host_store.managed_recovery_result(host.host_id)
    # A resume and a relaunch lease are separate rows: holding one doesn't block the other.
    assert host_store.claim_managed_recovery(host, "resume", lease=MANAGED_RESUME_LEASE)
    assert host_store.claim_managed_recovery(host, "first")
    assert not host_store.claim_managed_recovery(host, "second")
    assert not host_store.claim_managed_recovery(host, "resume-2", lease=MANAGED_RESUME_LEASE)
    assert _lifecycle_leases(db_uri, host.host_id) == {"recovery", MANAGED_RESUME_LEASE}
    # Nothing reads a resume's result, so finishing it deletes its row, and a late renewal
    # can't bring it back; the relaunch lease is still held.
    assert host_store.update_managed_recovery(
        host.host_id, "resume", finished=True, lease=MANAGED_RESUME_LEASE
    )
    assert not host_store.update_managed_recovery(
        host.host_id, "resume", lease=MANAGED_RESUME_LEASE
    )
    assert _lifecycle_leases(db_uri, host.host_id) == {"recovery"}
    assert not host_store.claim_managed_recovery(host, "second")
    monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: started_at + 30)
    assert host_store.update_managed_recovery(host.host_id, "first")
    monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: started_at + 61)
    assert host_store.managed_recovery_result(host.host_id) is None
    monkeypatch.setattr("omnigent.stores.host_store.now_epoch", lambda: started_at + 91)
    with pytest.raises(ValueError, match="failed or expired"):
        host_store.managed_recovery_result(host.host_id)
    assert host_store.claim_managed_recovery(host, "second")
    assert not host_store.update_managed_recovery(host.host_id, "first", finished=True)
    with pytest.raises(ValueError, match="superseded"):
        host_store.replace_managed_host_sandbox(
            host_id=host.host_id,
            user_id="alice",
            token="loser",
            provider="modal",
            sandbox_id="loser",
            token_expires_at=now_epoch() + 1000,
            recovery_token="first",
        )
    replacement = host_store.replace_managed_host_sandbox(
        host_id=host.host_id,
        user_id="alice",
        token="winner",
        provider="modal",
        sandbox_id="winner",
        token_expires_at=now_epoch() + 1000,
        recovery_token="second",
    )
    assert replacement is not None
    host_store.upsert_on_connect(host_id=host.host_id, name=host.name, user_id="alice")
    assert not host_store.detach_stale_managed_sandbox(
        host.host_id,
        sandbox_id="winner",
        expected_updated_at=replacement.updated_at,
        expected_token="winner",
    )
    assert host_store.resolve_launch_token(host.host_id, "winner") is not None
    assert host_store.update_managed_recovery(
        host.host_id, "second", finished=True, workspace="/recovered", sandbox_id="winner"
    )
    assert not host_store.claim_managed_recovery(host, "late-sibling")
    assert not host_store.update_managed_recovery(host.host_id, "second")
    assert not host_store.update_managed_recovery(host.host_id, "second", finished=True)
    assert host_store.managed_recovery_result(host.host_id) == ("/recovered", "winner")
    assert host_store.claim_managed_recovery(replacement, "next-recovery")
    assert host_store.update_managed_recovery(host.host_id, "next-recovery", finished=True)
    assert not host_store.update_managed_recovery(host.host_id, "next-recovery")
    with pytest.raises(ValueError, match="failed or expired"):
        host_store.managed_recovery_result(host.host_id)


@pytest.mark.asyncio
async def test_deleted_automation_session_retains_reusable_sandbox(
    db_uri: str, monkeypatch
) -> None:
    from sqlalchemy import select

    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.server.scheduled.schedule import continued_sandbox_host_id
    from omnigent.stores.conversation_store import SCHEDULED_TASK_ORIGIN_LABEL_KEY
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store._DELETE_METADATA_BATCH_SIZE", 2
    )

    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = tasks.create(
        scheduled_task_id=uuid.uuid4().hex,
        timezone="UTC",
        name="daily",
        prompt="check",
        rrule="FREQ=DAILY",
        user_id="alice",
        agent_id=uuid.uuid4().hex,
        session_mode="continue",
    )
    host_store = HostStore(db_uri)
    host_id = continued_sandbox_host_id(task.id, current_workspace_id())
    host_store.register_managed_host(
        host_id=host_id,
        name="automation",
        user_id="alice",
        token="retained",
        provider="modal",
        sandbox_id="retained",
        token_expires_at=now_epoch() + 1000,
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        host_id=host_id,
        workspace="/work",
        labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id},
    )
    for _ in range(2):
        conversations.create_conversation(
            parent_conversation_id=session.id, host_id=host_id, workspace="/work"
        )
    engine = get_or_create_engine(db_uri)
    concurrent = []

    def delete_after_snapshot(connection, cursor, statement, parameters, context, executemany):
        if (
            "SELECT DISTINCT omnigent_conversation_metadata.host_id" in statement
            and not concurrent
        ):
            concurrent.append(True)
            with ThreadPoolExecutor(max_workers=1) as executor:
                assert executor.submit(
                    lambda: asyncio.run(conversations.delete_conversation(other.id))
                ).result(timeout=10)

    if engine.dialect.name == "mysql":
        other = conversations.create_conversation(
            host_id=host_id,
            workspace="/work",
            labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id},
        )
        event.listen(engine, "after_cursor_execute", delete_after_snapshot)
    try:
        assert await conversations.delete_conversation(session.id)
    finally:
        if engine.dialect.name == "mysql":
            event.remove(engine, "after_cursor_execute", delete_after_snapshot)
    with engine.connect() as connection:
        assert not connection.execute(
            select(SqlConversationMetadata.id).where(SqlConversationMetadata.host_id == host_id)
        ).all()
    if engine.dialect.name == "mysql":
        assert concurrent == [True]
    assert host_store.delete_host(host_id, keep_if_bound=True) is None
    assert host_store.get_host(host_id) is not None
    tasks.delete(task.id)
    retained_host = host_store.get_host(host_id, include_deleted=True)
    assert retained_host is not None and retained_host.deleted_at is not None


@pytest.mark.parametrize("count", [0, 1, 199, 200, 201, 499, 500, 501, 1_050])
def test_list_hosts_live_boundaries_and_index_plans(host_store: HostStore, count: int) -> None:
    from tests._helpers.statements import recorded_statements
    from tests.stores.test_mysql_index_hints import _mysql_reads

    engine = host_store._engine
    owner = "boundary@example.test"
    # Distinct timestamps scramble both the name scan and primary-key hydration order.
    rows = [
        {
            "workspace_id": current_workspace_id(),
            "host_id": f"{count - idx:032x}",
            "user_id": owner,
            "name": f"host-{idx:04d}",
            "status": encode_host_status("online" if idx % 2 else "offline"),
            "created_at": 1_000,
            "updated_at": 2_000 + (idx * 37 % 1_051),
        }
        for idx in range(count)
    ]
    if rows:
        with engine.begin() as conn:
            conn.execute(insert(SqlHost), rows)

    with serving_features(set()), recorded_statements(engines=[engine]) as sql:
        with _mysql_reads(engine) as legacy:
            off = host_store.list_hosts(owner)
    queries = [stmt for stmt in sql if not stmt.lstrip().upper().startswith("PRAGMA")]
    assert len(queries) == len(legacy) == 1
    assert "FORCE INDEX" not in legacy[0] and "FORCE INDEX" not in queries[0]
    assert "ORDER BY hosts.updated_at DESC" in legacy[0] and "LIMIT" not in legacy[0]

    statements = []

    def capture(_conn, _cursor, statement, params, *_):
        if "FROM hosts" in statement:
            statements.append((statement, params))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        with serving_features({Feature.BOUNDED_STORE_READS}), _mysql_reads(engine) as bounded:
            on = host_store.list_hosts(owner)
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert on == off
    expected = sorted(rows, key=lambda row: row["updated_at"], reverse=True)
    assert [host.host_id for host in on] == [row["host_id"] for row in expected]
    pages = count // 500 + 1
    chunks = [min(200, count - start) for start in range(0, count, 200)]
    assert len(statements) == len(bounded) == pages + len(chunks)
    for stmt in bounded[:pages]:
        assert "FROM hosts FORCE INDEX (uq_hosts_workspace_user_id_name)" in stmt
        assert "ORDER BY hosts.name ASC" in stmt
    for stmt in bounded[pages:]:
        assert "FROM hosts FORCE INDEX (PRIMARY)" in stmt and "hosts.host_id IN (" in stmt
    assert [len(params) - 2 for _, params in statements[pages:]] == chunks

    if engine.dialect.name == "sqlite":
        with engine.connect() as conn:
            for stmt, params in statements:
                plan = conn.exec_driver_sql("EXPLAIN QUERY PLAN " + stmt, params).all()
                assert plan and all("TEMP B-TREE" not in row[-1].upper() for row in plan), plan


def test_list_hosts_warmed_single_connection_owner_and_workspace_parity(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import ExitStack

    from omnigent.db import utils as db_utils
    from omnigent.db.utils import create_small_pool_engine, shared_read_scope

    ws = current_workspace_id()
    owner = "owner@example.test"
    other = "other@example.test"
    first, second, third = (f"{idx:032x}" for idx in (1, 2, 3))
    # The same host id is live in one workspace and tombstoned in the other.
    rows = [
        {
            "workspace_id": workspace,
            "host_id": host_id,
            "user_id": user,
            "name": name,
            "status": encode_host_status("online"),
            "created_at": 1_000,
            "updated_at": updated,
            "deleted_at": deleted,
        }
        for workspace, host_id, user, name, updated, deleted in [
            (ws, first, owner, "shared", 2_000, None),
            (ws, second, owner, "retired", 3_000, 3_100),
            (ws, third, other, "shared", 4_000, None),
            (ws + 1, first, owner, "shared", 5_000, None),
            (ws + 1, second, owner, "retired", 6_000, None),
        ]
    ]
    with ExitStack() as stack:
        engine = create_small_pool_engine(db_uri, pool_size=1, pool_timeout=1)
        stack.callback(engine.dispose)
        patch = stack.enter_context(monkeypatch.context())
        patch.setitem(db_utils._engine_cache, db_utils.normalize_database_url(db_uri), engine)
        store = HostStore(db_uri)
        with engine.begin() as conn:
            conn.execute(insert(SqlHost), rows)

        def compare(user_id: Any, expected: list[tuple[str, int]]) -> None:
            with serving_features(set()) as flags, shared_read_scope():
                warm = store.get_host(first)
                assert warm is not None and engine.pool.checkedout() == 1
                off = store.list_hosts(user_id)
                flags.add(Feature.BOUNDED_STORE_READS)
                on = store.list_hosts(user_id)
                assert engine.pool.checkedout() == 0
                assert store.get_host(first) == warm
            assert engine.pool.checkedout() == 0
            assert on == off
            assert [(host.host_id, host.updated_at) for host in on] == expected

        compare(owner, [(first, 2_000)])
        compare(other, [(third, 4_000)])
        # The column is non-nullable. A missing owner must never widen the lookup.
        compare(None, [])
        with workspace_scope(ws + 1):
            compare(owner, [(second, 6_000), (first, 5_000)])
            compare(other, [])
            compare(None, [])


def test_list_hosts_d1_parity_across_deleted_page_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("sqlalchemy_cloudflare_d1")
    import json
    import sqlite3
    from contextlib import closing

    import httpx
    import respx
    from sqlalchemy import create_engine

    from omnigent.db import utils as db_utils
    from tests.db.test_d1_fts_dialect import _d1_response

    base = "http://d1.test/host-pages"
    uri = "cloudflare_d1://acct:token@host_pages"
    monkeypatch.setenv("CF_D1_BASE_URL", base)
    owner = "pages@example.test"
    calls = []

    def raw(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sql, params = body["sql"], body.get("params") or []
        assert len(params) <= 100, sql
        calls.append((sql, len(params)))
        head = sql.lstrip().split()[0].upper()
        if head in {"BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE"}:
            return httpx.Response(200, json=_d1_response([], []))
        cursor = backing.execute(sql, params)
        columns = [column[0] for column in cursor.description or ()]
        return httpx.Response(200, json=_d1_response(columns, cursor.fetchall()))

    with (
        closing(sqlite3.connect(":memory:", isolation_level=None)) as backing,
        respx.mock() as router,
    ):
        router.post(f"{base}/raw").mock(side_effect=raw)
        engine = create_engine(uri)
        try:
            SqlHost.__table__.create(engine)
            with monkeypatch.context() as patch:
                patch.setitem(db_utils._engine_cache, db_utils.normalize_database_url(uri), engine)
                store = HostStore(uri)
            with engine.begin() as conn:
                conn.execute(
                    insert(SqlHost),
                    [
                        {
                            "workspace_id": current_workspace_id(),
                            "host_id": f"{idx + 1:032x}",
                            "user_id": owner,
                            "name": f"d1-{idx:04d}",
                            "status": encode_host_status("online"),
                            "created_at": 1_000,
                            "updated_at": 2_000 + idx,
                            "deleted_at": 3_000 if idx == 499 else None,
                        }
                        for idx in range(501)
                    ],
                )
            with serving_features(set()) as flags:
                calls.clear()
                off = store.list_hosts(owner)
                assert sum("FROM hosts" in sql for sql, _ in calls) == 1
                flags.add(Feature.BOUNDED_STORE_READS)
                calls.clear()
                on = store.list_hosts(owner)
        finally:
            engine.dispose()

    assert on == off
    assert [host.name for host in on] == [
        f"d1-{idx:04d}" for idx in reversed(range(501)) if idx != 499
    ]
    assert sum("ORDER BY hosts.name ASC" in sql for sql, _ in calls) == 2
    assert [size for sql, size in calls if "hosts.host_id IN (" in sql] == [100] * 5 + [12]
