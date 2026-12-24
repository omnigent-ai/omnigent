"""Cleanup reads only labels needed to route and tear down its sessions."""

import asyncio
import threading
from pathlib import Path
from unittest.mock import patch

import pytest
import sqlalchemy as sa

from omnigent.db.utils import get_or_create_engine
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.test_factory_access import AGENT_ID, ALICE, AS_ALICE, _app, _client, _seed


@pytest.mark.asyncio
async def test_cleanup_label_reads_remain_projected(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)
    try:
        async with _client(app) as client:
            root, project = await _seed(db_uri, client, opted_in=True, level=None)
            sibling = store.create_conversation(agent_id=AGENT_ID, project_id=project)
            store.add_new_sibling(root, sibling.id, user_id=ALICE, move_existing=True)
            unrelated = {f"user.label.{n}": "value" for n in range(256)}
            store.set_labels(root, unrelated)
            store.set_labels(sibling.id, unrelated)
            reads: list[str] = []

            def record(_conn, _cursor, statement, _params, _ctx, _many):
                sql = " ".join(statement.lower().split())
                if sql.startswith("select") and "conversation_labels" in sql:
                    reads.append(sql)

            sa.event.listen(engine, "before_cursor_execute", record)
            try:
                with patch.object(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0):
                    response = await client.post(
                        f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                    )
                    await asyncio.gather(*list(orchestration._detached_stop_tasks))
            finally:
                sa.event.remove(engine, "before_cursor_execute", record)
            assert response.status_code == 200, response.text
            assert response.json()["remaining"] is False
            assert reads
            unbounded = [sql for sql in reads if ".key in (" not in sql.replace('"', "")]
            assert not unbounded
            for session_id in (root, sibling.id):
                kept = store.get_conversation(session_id)
                assert kept is not None and kept.archived and kept.project_id is None
                assert kept.labels.items() >= unrelated.items()
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("family", [False, True])
async def test_cleanup_does_not_archive_a_session_moved_before_write(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, family: bool
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.db import current_query_name, current_workspace_id
    from omnigent.db.db_models import SqlConversationMetadata
    from omnigent.stores.host_store import HostStore

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "local", ALICE)
    app.state.host_store = hosts
    connection = SimpleNamespace(
        hello=SimpleNamespace(version="test"), pending_stops={}, pending_runner_status={}
    )
    frames = []

    def send(conn, text):
        frame = json.loads(text)
        frames.append(frame)
        if frame["kind"] == "host.runner_status":
            conn.pending_runner_status[frame["request_id"]].set_result({"status": "unknown"})
        else:
            conn.pending_stops[frame["request_id"]].set_result({"status": "stopped"})

    monkeypatch.setattr(app.state.host_registry, "get", lambda _: connection)
    monkeypatch.setattr(app.state.host_registry, "send_text", send)
    monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
    engine = get_or_create_engine(db_uri)
    probe = sa.create_engine(db_uri)
    try:
        async with _client(app) as client:
            root, project = await _seed(db_uri, client, opted_in=True, level=None)
            sibling = None
            if family:
                sibling = store.create_conversation(agent_id=AGENT_ID, project_id=project)
                store.add_new_sibling(root, sibling.id, user_id=ALICE, move_existing=True)
            store.set_host_id(root, host_id, workspace="/tmp/demo")
            store.set_runner_id(root, runner_id)
            member_ids = [root, *([sibling.id] if sibling else [])]
            moved_before_write = False
            move_lock = threading.Lock()

            def move_before_archive(_conn, _cursor, statement, _params, _ctx, _many):
                nonlocal moved_before_write
                if statement.upper() != "BEGIN IMMEDIATE" or not (
                    current_query_name() or ""
                ).endswith("archive_project_member"):
                    return
                with move_lock:
                    if moved_before_write:
                        return
                    with probe.begin() as connection:
                        connection.execute(
                            sa.update(SqlConversationMetadata)
                            .where(
                                SqlConversationMetadata.workspace_id == current_workspace_id(),
                                SqlConversationMetadata.id.in_(member_ids),
                            )
                            .values(project_id="f" * 32)
                        )
                    moved_before_write = True

            sa.event.listen(engine, "before_cursor_execute", move_before_archive)
            try:
                response = await client.post(
                    f"/v1/projects/{project}/sessions:cleanup", headers=AS_ALICE
                )
                await asyncio.gather(*list(orchestration._detached_stop_tasks))
            finally:
                sa.event.remove(engine, "before_cursor_execute", move_before_archive)
            assert moved_before_write
            assert response.status_code == 409, response.text
            for session_id in member_ids:
                moved = store.get_conversation(session_id)
                assert moved is not None and moved.project_id == "f" * 32 and not moved.archived
            assert not frames
    finally:
        probe.dispose()
        app.state.factory.close()


def test_cleanup_family_projection_recovers_missing_history(
    db_uri: str,
) -> None:
    from omnigent.db.db_models import SqlConversation

    store = SqlAlchemyConversationStore(db_uri)
    root = store.create_conversation(agent_id=AGENT_ID)
    sibling = store.create_conversation(agent_id=AGENT_ID, labels={"wanted": "value"})
    store.add_new_sibling(root.id, sibling.id, user_id=ALICE, move_existing=True)
    store.set_labels(sibling.id, {f"unrelated.{i}": "x" for i in range(256)})
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(sa.delete(SqlConversation).where(SqlConversation.id == root.id))
    reads: list[str] = []

    def record(_conn, _cursor, statement, _params, _ctx, _many):
        sql = " ".join(statement.lower().replace('"', "").split())
        if sql.startswith("select") and "conversation_labels" in sql:
            reads.append(sql)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        members = store.get_project_cleanup_family(root.id, label_keys=("wanted",))
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert [member.id for member in members] == [sibling.id]
    assert members[0].labels == {"wanted": "value"}
    assert reads and all(".key in (" in sql for sql in reads)


@pytest.mark.parametrize("split_database", [False, True])
def test_cleanup_archive_holds_project_lock_through_write(
    tmp_path: Path, split_database: bool
) -> None:
    from sqlalchemy.exc import OperationalError

    from omnigent.db.db_models import SqlConversationMetadata

    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'metadata.db'}",
        f"sqlite:///{tmp_path / 'conversations.db'}" if split_database else None,
    )
    session = store.create_conversation(project_id="a" * 32)
    probe = sa.create_engine(store._engine.url, connect_args={"timeout": 0})
    attempts: list[OperationalError | None] = []

    def try_move(_connection, _cursor, statement, _params, _ctx, _many):
        if not statement.lower().startswith("update conversations set"):
            return
        try:
            with probe.begin() as connection:
                connection.execute(
                    sa.update(SqlConversationMetadata)
                    .where(SqlConversationMetadata.id == session.id)
                    .values(project_id="b" * 32)
                )
        except OperationalError as error:
            attempts.append(error)
        else:
            attempts.append(None)

    sa.event.listen(store._conv_engine, "before_cursor_execute", try_move)
    try:
        assert store.archive_conversation_if_project(session.id, expected_project_id="a" * 32)
    finally:
        sa.event.remove(store._conv_engine, "before_cursor_execute", try_move)
        probe.dispose()
    assert len(attempts) == 1 and isinstance(attempts[0], OperationalError)
    assert "locked" in str(attempts[0]).lower()
    assert store.set_conversation_project(session.id, "b" * 32)
    assert not store.archive_conversation_if_project(session.id, expected_project_id="a" * 32)


@pytest.mark.asyncio
async def test_cleanup_routes_side_chat_by_projected_ancestor_labels(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes import _host_launch
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY
    from omnigent.stores.host_store import HostStore

    class FactoryOn(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return feature is Feature.FACTORY and user_id == ALICE

    app, _ = _app(db_uri, tmp_path, FactoryOn())
    store = SqlAlchemyConversationStore(db_uri)
    hosts = HostStore(db_uri)
    host_id, runner_id = "a" * 32, "b" * 32
    hosts.upsert_on_connect(host_id, "remote", ALICE)
    app.state.host_store = hosts
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    monkeypatch.setattr(app.state.host_registry, "get", lambda _: None)
    try:
        async with _client(app) as client:
            archived, project = await _seed(db_uri, client, opted_in=True, level=None)
            store.update_conversation(archived, archived=True)
            source = store.create_conversation(agent_id=AGENT_ID)
            store.set_host_id(source.id, host_id, workspace="/tmp/demo")
            store.set_runner_id(source.id, runner_id)
            side = store.create_conversation(
                agent_id=AGENT_ID,
                project_id=project,
                runner_id=runner_id,
                labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source.id},
            )
            store.set_labels(side.id, {f"unrelated.{i}": "x" for i in range(256)})
            url = f"/v1/projects/{project}/sessions:cleanup"
            first = await client.post(url, headers=AS_ALICE)
            assert first.status_code == 200 and first.json()["remaining"] is True
            remote = await client.post(url, headers=AS_ALICE)
            assert remote.status_code == 400, remote.text
            assert remote.json()["error"]["slice_key"] == host_id
            assert remote.json()["error"]["replay_safe"] is True
            current = store.get_conversation(side.id)
            assert current is not None and not current.archived and current.project_id == project
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
async def test_archive_stop_runner_routing_uses_projected_labels(db_uri: str) -> None:
    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.routes._sessions import common

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(agent_id=AGENT_ID, runner_id="a" * 32)
    store.update_conversation(session.id, archived=True)
    store.set_labels(session.id, {f"unrelated.{i}": "x" for i in range(256)})
    router = RunnerRouter(registry=TunnelRegistry(), conversation_store=store)
    common._session_status_cache[session.id] = "running"
    engine = get_or_create_engine(db_uri)
    reads: list[str] = []

    def record(_conn, _cursor, statement, _params, _ctx, _many):
        sql = " ".join(statement.lower().replace('"', "").split())
        if sql.startswith("select") and "conversation_labels" in sql:
            reads.append(sql)

    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        await orchestration._archive_stop(session.id, store, router, host_registry=None)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
        common._session_status_cache.pop(session.id, None)
    assert reads and all(".key in (" in sql for sql in reads), reads


@pytest.mark.asyncio
@pytest.mark.parametrize("walk_kind", ["descendants", "runner_statuses"])
async def test_cleanup_walks_resume_with_a_total_read_budget(db_uri: str, walk_kind: str) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.project_cleanup_walks import CleanupPending, cleanup_walk_scope
    from omnigent.server.routes._sessions.helpers import _collect_descendant_conversation_ids

    store = SqlAlchemyConversationStore(db_uri)
    runner_id, host_id = "a" * 32, "b" * 32
    root = store.create_conversation(agent_id=AGENT_ID, runner_id=runner_id)
    children = {
        store.create_conversation(
            agent_id=AGENT_ID, parent_conversation_id=root.id, runner_id=runner_id
        ).id
        for _ in range(1100)
    }
    frames = []
    connection = SimpleNamespace(pending_stops={})

    def send(conn, text):
        frame = json.loads(text)
        frames.append(frame)
        conn.pending_stops[frame["request_id"]].set_result({"status": "stopped"})

    registry = SimpleNamespace(get=lambda _: connection, send_text=send)
    calls = 0
    while True:
        calls += 1
        with cleanup_walk_scope() as budget:
            try:
                if walk_kind == "descendants":
                    found = await _collect_descendant_conversation_ids(
                        store, root.id, cleanup=True
                    )
                    assert set(found) == children
                else:
                    assert await orchestration._stop_host_runner_intentionally(
                        root.id, host_id, runner_id, registry, store, cleanup_ack=True
                    )
            except CleanupPending:
                assert budget.progressed
                assert not frames
            else:
                break
            finally:
                assert 0 <= budget.keys_left <= 500
                assert 0 <= budget.statements_left <= 1024
        assert calls < 10
    assert calls >= 3
    assert len(frames) == (1 if walk_kind == "runner_statuses" else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "cleanup", "expected"),
    [
        ("stopped", False, True),
        ("malformed", False, True),
        ("failed", False, False),
        ("stopped", True, True),
        ("malformed", True, False),
        ("failed", True, False),
    ],
)
async def test_cleanup_acknowledgements_preserve_default_stop_contract(
    status: str, cleanup: bool, expected: bool
) -> None:
    import json
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.helpers import _stop_session_host_runner

    connection = SimpleNamespace(pending_stops={})

    def send(conn, text):
        frame = json.loads(text)
        conn.pending_stops[frame["request_id"]].set_result(
            {"status": status, "error": "unknown runner: runner"}
        )

    registry = SimpleNamespace(get=lambda _: connection, send_text=send)
    assert (
        await _stop_session_host_runner(
            "session",
            "host",
            "runner",
            registry,
            expect_already_stopped=True,
            cleanup_ack=cleanup,
        )
        is expected
    )
