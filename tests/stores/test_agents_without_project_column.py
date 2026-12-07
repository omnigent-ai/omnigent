"""Agents keep working on a database that doesn't have ``agents.project_id`` yet.

Only Factory code reads or writes ``agents.project_id``. A deployment that applies
its schema separately may run this build before its database has the column, so
while Factory is off no statement may name it. These tests run every public agent
store method, the conversation store paths that write agent rows, and the agent and
bundle routes against a database migrated only to the revision before the column.
The database would reject a statement that names the column, and a listener also
checks that no statement on ``agents`` mentions it.
"""

from __future__ import annotations

import asyncio
import os
import re
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session, undefer

from omnigent.db import utils as db_utils
from omnigent.db.db_models import SqlAgent, workspace_scope
from omnigent.db.enum_codecs import encode_agent_kind
from omnigent.db.utils import (
    _engine_cache,
    _engine_lock,
    generate_agent_id,
    get_or_create_engine,
    normalize_database_url,
)
from omnigent.errors import StaleCursorError
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.bundles import bundle_location
from omnigent.server.feature_flags import factory_enabled, resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.migrations import scratch_migration_engine
from tests._helpers.statements import recorded_statements
from tests.server.helpers import build_agent_bundle

# The down_revision of b6331f2646e7, which adds ``agents.project_id``.
_REVISION_WITHOUT_COLUMN = "84d572255c16"
# A statement that reads or writes the ``agents`` table itself.
_ON_AGENTS = re.compile(r"\b(?:FROM|INTO|UPDATE|JOIN)\s+[`\"]?agents\b", re.IGNORECASE)
_ALICE = {"X-Forwarded-Email": "alice@example.com"}


@pytest.fixture(scope="module")
def no_column_db_uri(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A database at the revision before ``agents.project_id``.

    It gets its own database on a configured MySQL or PostgreSQL server, so the
    shared worker database stays at head; SQLite otherwise. Its engine is cached
    without the usual upgrade to head, like a deployment that applies its schema
    separately.
    """
    root_uri = os.environ.get("OMNIGENT_TEST_DB_URI")
    if root_uri and sa.make_url(root_uri).get_backend_name() == "cockroachdb":
        pytest.skip("CockroachDB builds new databases from metadata, not this migration chain")
    with scratch_migration_engine(
        tmp_path_factory.mktemp("no-project-column") / "agents.db",
        _REVISION_WITHOUT_COLUMN,
        root_uri=root_uri,
    ) as scratch:
        uri = scratch.url.render_as_string(hide_password=False)
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(db_utils, "_initialize_or_verify_schema", lambda *_: None)
                engine = get_or_create_engine(uri)
            columns = {column["name"] for column in sa.inspect(engine).get_columns("agents")}
            assert "project_id" not in columns
            yield uri
        finally:
            with _engine_lock:
                cached = _engine_cache.pop(normalize_database_url(uri), None)
            if cached is not None:
                cached.dispose()


@pytest.fixture
def statements(no_column_db_uri: str) -> Iterator[list[str]]:
    """Every statement the test runs on the database without the column."""
    with recorded_statements(no_column_db_uri) as captured:
        yield captured


@pytest.fixture
def fresh_workspace() -> int:
    """A workspace no other test, or an earlier attempt of this one, has written to."""
    return uuid4().int % 2**31


def _agent_statements(
    statements: list[str], kinds: tuple[str, ...] = ("SELECT", "INSERT", "UPDATE", "DELETE")
) -> list[str]:
    """Return the statements on ``agents``, after checking that none names ``project_id``.

    Also checks that the scenario ran each of *kinds* on ``agents``.
    """
    on_agents = [statement for statement in statements if _ON_AGENTS.search(statement)]
    assert [statement for statement in on_agents if "project_id" in statement] == []
    for kind in kinds:
        assert any(statement.lstrip().upper().startswith(kind) for statement in on_agents), (
            f"the scenario ran no {kind} on agents"
        )
    return on_agents


def test_agent_store_never_names_project_id(
    no_column_db_uri: str, statements: list[str], fresh_workspace: int
) -> None:
    store = SqlAlchemyAgentStore(no_column_db_uri)
    with workspace_scope(fresh_workspace):
        first = store.create(generate_agent_id(), "first", "bundles/first", description="one")
        second = store.create(generate_agent_id(), "second", "bundles/second")
        third = store.create(generate_agent_id(), "third", "bundles/third")
        assert store.get(first.id) == first
        assert store.get_by_name("second") == second
        assert store.get_many([first.id, third.id]) == {first.id: first, third.id: third}
        assert store.get_names([first.id, second.id]) == {first.id: "first", second.id: "second"}

        newest = store.list(limit=2)
        assert newest.has_more is True
        older = store.list(limit=2, after=newest.last_id)
        assert len(newest.data) + len(older.data) == 3
        newer = store.list(limit=2, before=older.first_id)
        assert {agent.id for agent in newer.data} == {agent.id for agent in newest.data}
        assert len(store.list(limit=10, order="asc").data) == 3
        assert store.list(after=generate_agent_id()).data == []

        updated = store.update(first.id, "bundles/first-v2", description="two")
        assert updated is not None and updated.version == 2
        edited = store.update_configuration(updated, "bundles/first-v3", description="three")
        assert edited is not None and edited.bundle_location == "bundles/first-v3"
        # An edit that changes nothing reads the row under a lock instead of writing.
        assert store.update_configuration(edited, edited.bundle_location, description="three")
        assert store.update_configuration(updated, "bundles/stale", description=None) is None

        owner = "alice@example.com"
        mine = [
            store.create_user_agent(agent_id, name, f"{agent_id}/digest", owner)
            for agent_id, name in ((generate_agent_id(), "orion"), (generate_agent_id(), "vega"))
        ]
        page = store.list_user_agents(owner, limit=1)
        assert len(page.data) == 1 and page.has_more is True
        rest = store.list_user_agents(owner, limit=1, after=page.last_id)
        assert {agent.id for agent in page.data + rest.data} == {agent.id for agent in mine}
        with pytest.raises(StaleCursorError):
            store.list_user_agents(owner, after=generate_agent_id())
        unowned = store.create_user_agent(generate_agent_id(), "legacy", "legacy/digest", None)
        # Updating an unowned user agent records its owner.
        claimed = store.update(unowned.id, "legacy/digest-v2", created_by=owner)
        assert claimed is not None and claimed.created_by == owner
        assert store.get(mine[0].id) == mine[0]

        assert store.delete(second.id) is True
        assert store.delete(second.id) is False
        assert store.get(second.id) is None

    inserts = [
        statement
        for statement in _agent_statements(statements)
        if statement.lstrip().upper().startswith("INSERT")
    ]
    # SQLAlchemy still writes an explicit NULL for the other nullable columns left
    # unset, such as a server agent's created_by; it leaves project_id out.
    assert all("created_by" in statement for statement in inserts)


def test_conversation_store_agent_rows_never_name_project_id(
    no_column_db_uri: str, statements: list[str], fresh_workspace: int
) -> None:
    conversations = SqlAlchemyConversationStore(no_column_db_uri)
    agents = SqlAlchemyAgentStore(no_column_db_uri)
    with workspace_scope(fresh_workspace):
        created = conversations.create_session_with_agent(
            agent_id=generate_agent_id(),
            agent_name="uploaded",
            agent_bundle_location="uploaded/digest",
            agent_description=None,
            created_by="alice@example.com",
        )
        clone_id = generate_agent_id()
        fork = conversations.fork_conversation(
            created.conversation.id,
            agent_id=clone_id,
            cloned_agent_name="uploaded",
            cloned_agent_bundle_location="uploaded/digest",
            created_by="alice@example.com",
        )
        assert fork.agent_id == clone_id
        assert agents.get(created.agent.id) == created.agent
        assert conversations.count_sessions_for_agent(created.agent.id, 10) == 1
        listed = conversations.list_conversations(agent_name="uploaded", limit=10)
        assert {conversation.id for conversation in listed.data} == {
            created.conversation.id,
            fork.id,
        }
        assert agents.delete(clone_id) is True

    _agent_statements(statements, kinds=("SELECT", "INSERT", "DELETE"))


@pytest.fixture
def agent_app(no_column_db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """A multi-user server with Factory off, on the database without the column."""
    from omnigent.server.app import create_app
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(no_column_db_uri),
        file_store=SqlAlchemyFileStore(no_column_db_uri),
        conversation_store=SqlAlchemyConversationStore(no_column_db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(no_column_db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "-factory"}),
    )
    assert not factory_enabled(app.state.feature_flags)
    return app


@pytest.fixture
async def alice(agent_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    """Alice's client for the server on the database without the column."""
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=agent_app),
        base_url="http://test",
        headers={**_ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    ) as client:
        yield client


def _bundle_part(name: str, description: str) -> dict[str, tuple[str, bytes, str]]:
    bundle = build_agent_bundle(name, description=description)
    return {"bundle": ("bundle.tar.gz", bundle, "application/gzip")}


async def test_agent_and_bundle_routes_never_name_project_id(
    agent_app: FastAPI,
    alice: httpx.AsyncClient,
    no_column_db_uri: str,
    statements: list[str],
    fresh_workspace: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with workspace_scope(fresh_workspace):
        server_agents = SqlAlchemyAgentStore(no_column_db_uri)
        for name in ("helper", "reviewer"):
            server_agents.create(generate_agent_id(), name, f"bundles/{name}")
        listed = await alice.get("/v1/agents", params={"limit": 1})
        assert listed.status_code == 200, listed.text
        after = await alice.get("/v1/agents", params={"after": listed.json()["last_id"]})
        assert len(listed.json()["data"]) + len(after.json()["data"]) == 2

        installed = await alice.post("/v1/agents", files=_bundle_part("orion", "v1"))
        assert installed.status_code == 200, installed.text
        orion = installed.json()
        reinstalled = await alice.post("/v1/agents", files=_bundle_part("orion", "v2"))
        assert reinstalled.status_code == 200, reinstalled.text
        assert (await alice.post("/v1/agents", files=_bundle_part("vega", "v1"))).is_success
        page = await alice.get("/v1/agents", params={"scope": "user", "limit": 1})
        rest = await alice.get(
            "/v1/agents", params={"scope": "user", "after": page.json()["last_id"]}
        )
        names = {agent["name"] for agent in page.json()["data"] + rest.json()["data"]}
        assert names == {"orion", "vega"}

        detail = await alice.get(f"/v1/agents/{orion['id']}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["description"] == "v2"
        assert (await alice.get(f"/v1/agents/{orion['id']}/config")).status_code == 200
        patched = await alice.patch(f"/v1/agents/{orion['id']}", json={"description": "v3"})
        assert patched.status_code == 200, patched.text
        assert patched.json()["version"] == 3

        uploaded = await alice.post(
            "/v1/sessions", data={"metadata": "{}"}, files=_bundle_part("atlas", "v1")
        )
        assert uploaded.status_code == 201, uploaded.text
        session_id = uploaded.json()["session_id"]
        bound = await alice.get(f"/v1/sessions/{session_id}/agent")
        assert bound.status_code == 200, bound.text
        original_put = LocalArtifactStore.put
        put_threads: list[int] = []

        def record_put(store: LocalArtifactStore, key: str, data: bytes) -> None:
            put_threads.append(threading.get_ident())
            original_put(store, key, data)

        monkeypatch.setattr(LocalArtifactStore, "put", record_put)
        event_loop_thread = threading.get_ident()
        replaced = await alice.put(
            f"/v1/sessions/{session_id}/agent", files=_bundle_part("atlas", "v2")
        )
        assert replaced.status_code == 200, replaced.text
        assert put_threads and all(thread_id != event_loop_thread for thread_id in put_threads)
        assert replaced.json()["version"] == 2
        contents = await alice.get(f"/v1/sessions/{session_id}/agent/contents")
        assert contents.status_code == 200, contents.text
        assert contents.content.startswith(b"\x1f\x8b")

        removed = await alice.delete(f"/v1/agents/{orion['id']}")
        assert removed.json() == {"id": orion["id"], "deleted": True}
        assert (await alice.get(f"/v1/agents/{orion['id']}")).status_code == 404

    _agent_statements(statements)
    responses = [listed, installed, page, detail, patched, bound, replaced]
    assert all("project_id" not in response.text for response in responses)
    schemas = agent_app.openapi()["components"]["schemas"]
    agent_schemas = [schema for name, schema in schemas.items() if name.startswith("Agent")]
    assert len(agent_schemas) >= 3
    assert all("project_id" not in schema.get("properties", {}) for schema in agent_schemas)


@pytest.mark.asyncio
async def test_cancelled_bundle_replacement_and_ambiguous_failures_keep_bundles_readable(
    agent_app: FastAPI,
    alice: httpx.AsyncClient,
    no_column_db_uri: str,
    fresh_workspace: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drain cancellation and preserve artifacts when update outcome is uncertain."""
    with workspace_scope(fresh_workspace):
        created = await alice.post(
            "/v1/sessions", data={"metadata": "{}"}, files=_bundle_part("atlas", "v1")
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["session_id"]
        agent_before = await alice.get(f"/v1/sessions/{session_id}/agent")
        original_contents = await alice.get(f"/v1/sessions/{session_id}/agent/contents")
        assert original_contents.status_code == 200, original_contents.text
        agent_id = agent_before.json()["id"]

        replacement = build_agent_bundle("atlas", description="v2")
        new_location = bundle_location(agent_id, replacement)
        artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
        original_put = LocalArtifactStore.put
        started = threading.Event()
        release = threading.Event()

        def blocked_put(store: LocalArtifactStore, key: str, data: bytes) -> None:
            if key == new_location:
                started.set()
                if not release.wait(5):
                    raise TimeoutError("test did not release the bundle write")
            original_put(store, key, data)

        monkeypatch.setattr(LocalArtifactStore, "put", blocked_put)
        request = asyncio.create_task(
            alice.put(
                f"/v1/sessions/{session_id}/agent",
                files={"bundle": ("bundle.tar.gz", replacement, "application/gzip")},
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 3)
            request.cancel()
            await asyncio.sleep(0)
            assert not request.done()
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, 5)
        finally:
            release.set()

        replaced = await alice.get(f"/v1/sessions/{session_id}/agent")
        contents = await alice.get(f"/v1/sessions/{session_id}/agent/contents")
        assert replaced.status_code == 200, replaced.text
        assert replaced.json()["version"] == 2
        assert contents.status_code == 200, contents.text
        assert contents.content == replacement
        assert artifacts.exists(new_location)
        stored_agent = SqlAlchemyAgentStore(no_column_db_uri).get(agent_id)
        assert stored_agent is not None
        assert stored_agent.bundle_location == new_location

        failed_replacement = build_agent_bundle("atlas", description="failed-before-commit")
        failed_location = bundle_location(agent_id, failed_replacement)

        original_update = SqlAlchemyAgentStore.update

        def fail_before_commit(store: SqlAlchemyAgentStore, *_args, **_kwargs):
            raise RuntimeError("row update failed before commit")

        monkeypatch.setattr(SqlAlchemyAgentStore, "update", fail_before_commit)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=agent_app, raise_app_exceptions=False),
            base_url="http://test",
            headers=alice.headers,
        ) as failure_client:
            failure = await failure_client.put(
                f"/v1/sessions/{session_id}/agent",
                files={"bundle": ("bundle.tar.gz", failed_replacement, "application/gzip")},
            )
        assert failure.status_code == 500, failure.text
        # Retaining a possibly orphaned content-addressed artifact is safer
        # than deleting one that another replacement may have published.
        assert artifacts.exists(failed_location)
        still_current = await alice.get(f"/v1/sessions/{session_id}/agent")
        still_current_contents = await alice.get(
            f"/v1/sessions/{session_id}/agent/contents"
        )
        assert still_current.json()["version"] == 2
        assert still_current_contents.content == replacement
        stored_after_failure = SqlAlchemyAgentStore(no_column_db_uri).get(agent_id)
        assert stored_after_failure is not None
        assert stored_after_failure.bundle_location == new_location

        committed_replacement = build_agent_bundle("atlas", description="committed-then-error")
        committed_location = bundle_location(agent_id, committed_replacement)

        def commit_then_fail(store: SqlAlchemyAgentStore, *args, **kwargs):
            original_update(store, *args, **kwargs)
            raise RuntimeError("row update failed after commit")

        monkeypatch.setattr(SqlAlchemyAgentStore, "update", commit_then_fail)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=agent_app, raise_app_exceptions=False),
            base_url="http://test",
            headers=alice.headers,
        ) as ambiguous_client:
            ambiguous = await ambiguous_client.put(
                f"/v1/sessions/{session_id}/agent",
                files={"bundle": ("bundle.tar.gz", committed_replacement, "application/gzip")},
            )
        assert ambiguous.status_code == 500, ambiguous.text
        assert artifacts.exists(committed_location)
        persisted_agent = await alice.get(f"/v1/sessions/{session_id}/agent")
        persisted_contents = await alice.get(
            f"/v1/sessions/{session_id}/agent/contents"
        )
        assert persisted_agent.status_code == 200, persisted_agent.text
        assert persisted_agent.json()["version"] == 3
        assert persisted_contents.status_code == 200, persisted_contents.text
        assert persisted_contents.content == committed_replacement
        stored_after_ambiguous_failure = SqlAlchemyAgentStore(no_column_db_uri).get(agent_id)
        assert stored_after_ambiguous_failure is not None
        assert stored_after_ambiguous_failure.bundle_location == committed_location



def test_factory_code_reads_and_writes_project_id_explicitly(db_uri: str) -> None:
    """The column still works for code that sets it and loads it with ``undefer``."""
    engine = get_or_create_engine(db_uri)
    agent_id, project_id = generate_agent_id(), uuid4().hex
    with Session(engine) as session, session.begin():
        session.add(
            SqlAgent(
                id=agent_id,
                created_at=1,
                name="scoped",
                bundle_location=f"{agent_id}/digest",
                kind=encode_agent_kind("user"),
                created_by="alice@example.com",
                project_id=project_id,
            )
        )
    with Session(engine) as session:
        scoped = sa.select(SqlAgent).where(SqlAgent.project_id == project_id)
        row = session.execute(scoped.options(undefer(SqlAgent.project_id))).scalar_one()
        assert (row.id, row.project_id) == (agent_id, project_id)
    with Session(engine) as session:
        row = session.get(SqlAgent, (0, agent_id))
        assert row is not None
        with pytest.raises(InvalidRequestError, match="project_id"):
            _ = row.project_id
