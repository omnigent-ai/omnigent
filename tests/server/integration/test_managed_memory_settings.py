"""Workspace memory preferences through the settings, memory, bundle and launch paths."""

from __future__ import annotations

import asyncio
import io
import tarfile
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner
from fastapi import APIRouter, FastAPI
from sqlalchemy import event
from sqlalchemy.orm import Session
from starlette.testclient import TestClient

from omnigent import cli as omnigent_cli
from omnigent.automations_availability import USER_INBOX_HEADER
from omnigent.db.account_authority import account_checks_scope
from omnigent.db.db_models import SqlSessionPermission, workspace_scope
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.memory_availability import (
    MEMORY_HEADER,
    MEMORY_OPT_OUT_HEADER,
    MEMORY_PREFERENCE_HEADER,
    without_memory_tools,
)
from omnigent.runner._entry import _load_agent_spec_bundle
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.native.orchestration import (
    _claude_auto_memory_env,
    _codex_own_memory_launch,
    _session_memory_opted_out,
)
from omnigent.server import app as upstream_app
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature
from omnigent.server.graceful_shutdown import ShutdownSignalingServer
from omnigent.server.routes.memory import create_memory_router
from omnigent.server.routes.sessions.routes_agent import register_agent_routes
from omnigent.server.routes.user_settings import create_user_settings_router
from omnigent.spec.types import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.memory_store.hindsight_store import HindsightMemoryStore
from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore
from tests._helpers.statements import recorded_statements
from tests.stores.fake_hindsight import FakeHindsight

_EMAIL = "alice@example.test"
_OTHER_EMAIL = "bob@example.test"


@pytest.fixture
def memory_settings_server(tmp_path, request):
    """Real SQL stores and product routes; header auth replaces the external identity proxy."""
    metadata = f"sqlite:///{tmp_path / 'metadata.db'}"
    history = f"sqlite:///{tmp_path / 'history.db'}"
    with account_checks_scope(False):
        conversations = SqlAlchemyConversationStore(metadata, history)
        permissions = SqlAlchemyPermissionStore(metadata)
        agents = SqlAlchemyAgentStore(metadata, history)
        artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
        settings = UserSettingsStore(metadata)
        memory = (
            HindsightMemoryStore(FakeHindsight())
            if getattr(request, "param", None) == "hindsight"
            else SqlAlchemyMemoryStore(metadata)
        )
        session_id = "a" * 32
        token = "synthetic-runner-binding"
        agents.create("b" * 32, "test-agent", "test-bundle")
        bundle = io.BytesIO()
        config = b"name: memory-test\nprompt: hello\nexecutor:\n  harness: claude-sdk\n"
        with tarfile.open(fileobj=bundle, mode="w:gz") as archive:
            member = tarfile.TarInfo("omnigent.yaml")
            member.size = len(config)
            archive.addfile(member, io.BytesIO(config))
        artifacts.put("test-bundle", bundle.getvalue())
        conversations.create_conversation(
            conversation_id=session_id,
            agent_id="b" * 32,
            runner_id=token_bound_runner_id(token),
        )
        permissions.ensure_user(_EMAIL)
        permissions.grant(_EMAIL, session_id, LEVEL_OWNER)

    app = FastAPI()
    gate = SimpleNamespace(on=True)
    app.state.feature_flags = SimpleNamespace(
        enabled=lambda feature: gate.on if feature == Feature.MEMORY else False
    )
    app.state.memory_available = lambda: gate.on
    app.state.memory_search_available = lambda: False
    app.state.user_settings_store = settings

    @app.middleware("http")
    async def bind_workspace(request, call_next):
        with (
            workspace_scope(int(request.headers.get("x-test-workspace", "0"))),
            account_checks_scope(False),
        ):
            return await call_next(request)

    auth = UnifiedAuthProvider("header", header_name="x-test-user", local_single_user=False)
    app.include_router(
        create_user_settings_router(
            settings, auth, conversation_store=conversations, permission_store=permissions
        ),
        prefix="/v1",
    )
    app.include_router(
        create_memory_router(
            memory,
            auth_provider=auth,
            conversation_store=conversations,
            permission_store=permissions,
            user_settings_store=settings,
        ),
        prefix="/v1",
    )
    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        auth_provider=auth,
        permission_store=permissions,
    )
    app.include_router(router, prefix="/v1")
    client = TestClient(app, headers={"x-test-user": _EMAIL})
    return SimpleNamespace(
        app=app,
        client=client,
        gate=gate,
        settings=settings,
        conversations=conversations,
        metadata=metadata,
        session_id=session_id,
        runner_headers={
            ORCHESTRATION_SOURCE_HEADER: session_id,
            RUNNER_TUNNEL_TOKEN_HEADER: token,
        },
    )


def test_memory_choice_defaults_on_persists_and_is_user_workspace_isolated(memory_settings_server):
    server = memory_settings_server
    http = server.client
    path = "/v1/settings/managed-memory"
    assert http.get(path).json() == {"enabled": True}
    assert http.put(path, json={"enabled": False}).json() == {"enabled": False}
    # A separate store instance sees the choice; neither host nor session owns it.
    assert UserSettingsStore(server.metadata).get_managed_memory_enabled(user_id=_EMAIL) is False
    assert http.get(path).json() == {"enabled": False}
    assert http.get(path, headers={"x-test-user": _OTHER_EMAIL}).json() == {"enabled": True}
    assert http.get(path, headers={"x-test-workspace": "123"}).json() == {"enabled": True}
    assert (
        http.put(path, json={"enabled": False}, headers={"x-test-workspace": "123"}).status_code
        == 200
    )
    assert http.put(path, json={"enabled": True}).json() == {"enabled": True}
    assert http.get(path, headers={"x-test-workspace": "123"}).json() == {"enabled": False}
    assert http.get(path).json() == {"enabled": True}


def test_standalone_cli_wires_memory_preference(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_FEATURES", "memory")
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    apps = []
    factory_kwargs = {}
    create_app = upstream_app.create_app

    def capture_factory(*args, **kwargs):
        factory_kwargs.update(kwargs)
        return create_app(*args, **kwargs)

    def capture_server(server, **_kwargs):
        apps.append(server.config.app)

    monkeypatch.setattr(upstream_app, "create_app", capture_factory)
    monkeypatch.setattr(ShutdownSignalingServer, "run", capture_server)
    db_uri = f"sqlite:///{tmp_path / 'standalone.db'}"
    result = CliRunner().invoke(
        omnigent_cli.cli,
        [
            "server",
            "--database-uri",
            db_uri,
            "--artifact-location",
            str(tmp_path / "artifacts"),
            "--no-open",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(apps) == 1
    app = apps[0]
    settings = app.state.user_settings_store
    assert settings is not None
    client = TestClient(app, raise_server_exceptions=False)
    path = "/v1/settings/managed-memory"

    assert client.get(path).json() == {"enabled": True}
    assert client.put(path, json={"enabled": False}).json() == {"enabled": False}
    assert UserSettingsStore(db_uri).get_managed_memory_enabled(user_id="local") is False
    assert client.get(path).json() == {"enabled": False}

    # Other create_app callers use the same memory beta and settings store.
    unwired = create_app(**factory_kwargs)
    unwired_client = TestClient(unwired, raise_server_exceptions=False)
    assert unwired_client.get(path).json() == {"enabled": False}


@pytest.mark.parametrize("value", ["invalid", "x" * 17])
def test_unexpected_saved_memory_choice_does_not_enable_memory(memory_settings_server, value):
    server = memory_settings_server
    with workspace_scope(0), Session(get_or_create_engine(server.metadata)) as session:
        upsert_preference_row(session, user_id=_EMAIL, key="managed_memory_enabled", value=value)
        session.commit()
    assert server.client.get("/v1/settings/managed-memory").json() == {"enabled": False}

    async def check_launch():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app, raise_app_exceptions=False),
            base_url="http://test",
            headers={
                RUNNER_TUNNEL_TOKEN_HEADER: server.runner_headers[RUNNER_TUNNEL_TOKEN_HEADER]
            },
        ) as client:
            spec = AgentSpec(spec_version=1, memory_preference_available=True)
            choice = await _session_memory_opted_out(spec, client, server.session_id)
            assert choice is None
            assert await _claude_auto_memory_env(spec, client, opted_out=choice) == {
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"
            }
            assert await _codex_own_memory_launch(spec, client, session_id=server.session_id) == (
                ["features.memories=false"],
                None,
            )

    asyncio.run(check_launch())


def test_memory_choice_requires_auth_and_rejects_caller_supplied_identity(memory_settings_server):
    server = memory_settings_server
    path = "/v1/settings/managed-memory"
    with pytest.raises(OmnigentError) as error:
        TestClient(server.app).get(path)
    assert error.value.code == ErrorCode.UNAUTHORIZED
    for body in [
        {"enabled": False, "user_id": _OTHER_EMAIL},
        {"enabled": False, "workspace_id": 123},
        {"enabled": "false"},
        {},
    ]:
        assert server.client.put(path, json=body).status_code == 422
    assert server.client.get(path).json() == {"enabled": True}


def test_memory_owner_scan_is_bounded_and_overflow_fails_closed(memory_settings_server):
    server = memory_settings_server
    engine = get_or_create_engine(server.metadata)
    path = "/v1/settings/managed-memory"
    bundle = f"/v1/sessions/{server.session_id}/agent/contents"
    assert server.client.put(path, json={"enabled": False}).status_code == 200
    assert (
        server.client.put(
            "/v1/memory/entry", json={"path": "/note", "content": "retained"}
        ).status_code
        == 200
    )
    with Session(engine) as session:
        session.add_all(
            SqlSessionPermission(
                workspace_id=0,
                conversation_id=server.session_id,
                user_id=f"shared-{i:03}@example.test",
                level=LEVEL_READ,
            )
            for i in range(99)
        )
        session.commit()

    captured = []

    def record(_connection, _cursor, statement, parameters, _context, _many):
        if "FROM session_permissions" in statement and "LIMIT" in statement:
            captured.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        assert server.client.get(path, headers=server.runner_headers).json() == {"enabled": False}
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(captured) == 1
    with engine.connect() as connection:
        plan = connection.exec_driver_sql("EXPLAIN QUERY PLAN " + captured[0][0], captured[0][1])
        details = " ".join(row[3] for row in plan)
    assert "ix_session_permissions_conversation_id" in details
    assert "TEMP B-TREE" not in details

    inbox_owners = []
    server.app.state.inbox_items_enabled_for = lambda owner: inbox_owners.append(owner) or True
    with recorded_statements(server.metadata) as statements:
        response = server.client.get(bundle)
    assert response.headers[MEMORY_HEADER] == "0"
    assert response.headers[MEMORY_OPT_OUT_HEADER] == "1"
    assert inbox_owners == [_EMAIL]
    owner_queries = [
        statement
        for statement in statements
        if "FROM session_permissions" in statement and "JOIN users" in statement
    ]
    assert len(owner_queries) == 2
    assert all("LIMIT" in query for query in owner_queries)

    server.gate.on = False
    with recorded_statements(server.metadata) as statements:
        response = server.client.get(bundle)
    assert response.headers[MEMORY_HEADER] == "0"
    assert response.headers[MEMORY_OPT_OUT_HEADER] == "0"
    assert inbox_owners == [_EMAIL, _EMAIL]
    assert not any("preferences" in statement.lower() for statement in statements)
    owner_queries = [
        statement
        for statement in statements
        if "FROM session_permissions" in statement and "JOIN users" in statement
    ]
    assert len(owner_queries) == 1
    server.gate.on = True

    with Session(engine) as session:
        session.add(
            SqlSessionPermission(
                workspace_id=0,
                conversation_id=server.session_id,
                user_id="overflow@example.test",
                level=LEVEL_READ,
            )
        )
        session.commit()
    assert server.conversations.get_session_owner_bounded(server.session_id) is None
    with recorded_statements(server.metadata) as statements:
        with pytest.raises(OmnigentError) as error:
            server.client.get(path, headers=server.runner_headers)
        assert error.value.code == ErrorCode.FORBIDDEN
        response = server.client.get(bundle)
        assert response.headers[MEMORY_HEADER] == "0"
        assert response.headers[MEMORY_OPT_OUT_HEADER] == "1"
        assert response.headers[USER_INBOX_HEADER] == "1"
        assert inbox_owners == [_EMAIL, _EMAIL, _EMAIL]
    assert not any("preferences" in statement.lower() for statement in statements)
    assert server.client.get(path).json() == {"enabled": False}
    assert server.client.get("/v1/memory/entries").json()["entries"][0]["path"] == "/note"


@pytest.mark.parametrize(
    ("method", "path", "kwargs"),
    [
        ("get", "/v1/memory/entries", {}),
        ("get", "/v1/memory/entry", {"params": {"path": "/note"}}),
        ("put", "/v1/memory/entry", {"json": {"path": "/note", "content": "changed"}}),
        ("delete", "/v1/memory/entry", {"params": {"path": "/note"}}),
        ("post", "/v1/memory/search", {"json": {"query": "note"}}),
    ],
)
def test_saved_opt_out_blocks_each_agent_operation(memory_settings_server, method, path, kwargs):
    server = memory_settings_server
    http = server.client

    assert http.put("/v1/settings/managed-memory", json={"enabled": False}).status_code == 200
    with pytest.raises(OmnigentError) as error:
        getattr(http, method)(path, headers=server.runner_headers, **kwargs)
    assert error.value.code == ErrorCode.FORBIDDEN
    assert "disabled in your settings" in str(error.value)


def test_batch_delete_rejects_agent_calls_before_authorization_scan(memory_settings_server):
    server = memory_settings_server
    http = server.client
    path = "/v1/memory/entries:batchDelete"
    assert http.put("/v1/memory/entry", json={"path": "/note", "content": "retained"}).is_success
    for enabled in (True, False):
        assert http.put("/v1/settings/managed-memory", json={"enabled": enabled}).is_success
        with recorded_statements(server.metadata) as statements:
            with pytest.raises(OmnigentError) as error:
                http.post(path, json={"paths": ["/note"]}, headers=server.runner_headers)
        assert error.value.code == ErrorCode.FORBIDDEN
        assert not any("session_permissions" in statement.lower() for statement in statements)
        assert http.get("/v1/memory/entry", params={"path": "/note"}).is_success
    assert http.post(path, json={"paths": ["/note"]}).json() == {
        "results": [{"path": "/note", "status": "deleted"}]
    }


@pytest.mark.parametrize("memory_settings_server", ["hindsight"], indirect=True)
def test_opt_out_preserves_direct_management_and_live_reenable(memory_settings_server):
    server = memory_settings_server
    http = server.client
    http.put("/v1/memory/entry", json={"path": "/note", "content": "remembered"})
    assert http.get("/v1/memory/entries", headers=server.runner_headers).status_code == 200
    http.put("/v1/settings/managed-memory", json={"enabled": False})
    with pytest.raises(OmnigentError) as error:
        http.get("/v1/memory/entries", headers=server.runner_headers)
    assert error.value.code == ErrorCode.FORBIDDEN
    assert http.get("/v1/memory/entries").json()["entries"][0]["path"] == "/note"
    assert http.get("/v1/memory/entry", params={"path": "/note"}).json()["content"] == "remembered"
    assert (
        http.post("/v1/memory/search", json={"query": "remembered"}).json()["hits"][0]["entry"][
            "path"
        ]
        == "/note"
    )
    assert server.app.state.memory_available() is True
    http.put("/v1/settings/managed-memory", json={"enabled": True})
    # The same running session and runner binding can use memory again without a restart.
    assert http.get("/v1/memory/entries", headers=server.runner_headers).status_code == 200
    http.put("/v1/settings/managed-memory", json={"enabled": False})
    assert http.delete("/v1/memory/entry", params={"path": "/note"}).json() == {"deleted": True}


def test_feature_off_does_not_query_preferences_and_launch_headers_distinguish_opt_out(
    memory_settings_server, tmp_path
):
    server = memory_settings_server
    http = server.client
    bundle = f"/v1/sessions/{server.session_id}/agent/contents"
    response = http.get(bundle)
    assert response.status_code == 200
    assert response.headers[MEMORY_HEADER] == "1"
    assert response.headers[MEMORY_OPT_OUT_HEADER] == "0"
    spec = _load_agent_spec_bundle(tmp_path / "specs", response, "b" * 32).spec
    assert spec.tool_groups.memory is True
    assert spec.memory_opted_out is False
    http.put("/v1/settings/managed-memory", json={"enabled": False})
    response = http.get(bundle)
    assert response.headers[MEMORY_HEADER] == "0"
    assert response.headers[MEMORY_OPT_OUT_HEADER] == "1"
    spec = _load_agent_spec_bundle(tmp_path / "specs", response, "b" * 32).spec
    assert spec.tool_groups.memory is False
    assert spec.memory_opted_out is True
    server.gate.on = False

    statements = []

    def record(_connection, _cursor, statement, _parameters, _context, _many):
        if "preferences" in statement.lower():
            statements.append(statement)

    engine = get_or_create_engine(server.metadata)
    event.listen(engine, "before_cursor_execute", record)
    try:
        for method, path, kwargs in [
            ("get", "/v1/settings/managed-memory", {}),
            ("put", "/v1/settings/managed-memory", {"content": "{invalid"}),
            ("get", "/v1/memory/entries", {"headers": server.runner_headers}),
        ]:
            with pytest.raises(OmnigentError) as error:
                getattr(http, method)(path, **kwargs)
            assert error.value.code == ErrorCode.NOT_FOUND
        response = http.get(bundle)
        assert response.headers[MEMORY_HEADER] == "0"
        assert response.headers[MEMORY_OPT_OUT_HEADER] == "0"
        spec = _load_agent_spec_bundle(tmp_path / "specs", response, "b" * 32).spec
        assert spec.tool_groups.memory is False
        assert spec.memory_opted_out is False
        assert statements == []
    finally:
        event.remove(engine, "before_cursor_execute", record)


@pytest.mark.parametrize("native_setting", ["0", "1", None])
def test_native_launch_refreshes_preference_and_preserves_inherited_native_memory(
    memory_settings_server, monkeypatch, native_setting
):
    server = memory_settings_server
    if native_setting is None:
        monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", native_setting)
    spec = AgentSpec(spec_version=1, memory_preference_available=True)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server.app),
            base_url="http://test",
            headers={
                RUNNER_TUNNEL_TOKEN_HEADER: server.runner_headers[RUNNER_TUNNEL_TOKEN_HEADER]
            },
        ) as client:
            server.client.put("/v1/settings/managed-memory", json={"enabled": False})
            opted_out = await _session_memory_opted_out(spec, client, server.session_id)
            assert opted_out is True
            assert await _claude_auto_memory_env(spec, client, opted_out=opted_out) == {}
            client.headers["x-test-user"] = _OTHER_EMAIL
            assert await _codex_own_memory_launch(spec, client, session_id=server.session_id) == (
                [],
                None,
            )
            del client.headers["x-test-user"]
            server.client.put("/v1/settings/managed-memory", json={"enabled": True})
            opted_out = await _session_memory_opted_out(spec, client, server.session_id)
            assert opted_out is False
            assert await _claude_auto_memory_env(spec, client, opted_out=opted_out) == {}

    with pytest.raises(OmnigentError) as error:
        server.client.get(
            "/v1/settings/managed-memory",
            headers={**server.runner_headers, RUNNER_TUNNEL_TOKEN_HEADER: "unbound"},
        )
    assert error.value.code == ErrorCode.FORBIDDEN

    asyncio.run(run())


def test_bundle_only_advertises_usable_preferences_and_survives_errors(memory_settings_server):
    server = memory_settings_server
    path = f"/v1/sessions/{server.session_id}/agent/contents"
    server.app.state.user_settings_store = None
    headers = server.client.get(path).headers
    assert headers[MEMORY_PREFERENCE_HEADER] == "0"
    assert headers[MEMORY_HEADER] == "1"
    server.app.state.user_settings_store = server.settings

    def fail_preference_read(_connection, _cursor, statement, _parameters, _context, _many):
        if "FROM preferences" in statement:
            raise RuntimeError("preference storage unavailable")

    engine = get_or_create_engine(server.metadata)
    event.listen(engine, "before_cursor_execute", fail_preference_read)
    try:
        response = server.client.get(path)
        assert response.status_code == 200
        assert response.headers[MEMORY_HEADER] == "0"
        assert response.headers[MEMORY_OPT_OUT_HEADER] == "1"
    finally:
        event.remove(engine, "before_cursor_execute", fail_preference_read)

    owner_attempts = []
    server.app.state.inbox_items_enabled_for = lambda owner: True

    def fail_owner_read(_connection, _cursor, statement, _parameters, _context, _many):
        if "FROM session_permissions" in statement and "LIMIT" in statement:
            owner_attempts.append(statement)
            raise RuntimeError("owner storage unavailable")

    event.listen(engine, "before_cursor_execute", fail_owner_read)
    try:
        with pytest.raises(RuntimeError, match="owner storage unavailable"):
            server.client.get("/v1/settings/managed-memory", headers=server.runner_headers)
        owner_attempts.clear()
        response = server.client.get(path)
        assert response.headers[MEMORY_HEADER] == "0"
        assert response.headers[MEMORY_OPT_OUT_HEADER] == "1"
        assert len(owner_attempts) == 2
    finally:
        event.remove(engine, "before_cursor_execute", fail_owner_read)


def test_missing_settings_store_does_not_query_preferences(memory_settings_server):
    server = memory_settings_server
    http = server.client
    assert http.put("/v1/settings/managed-memory", json={"enabled": False}).status_code == 200
    server.app.state.user_settings_store = None
    with recorded_statements(server.metadata) as statements:
        with pytest.raises(OmnigentError) as error:
            http.get("/v1/settings/managed-memory")
        assert error.value.code == ErrorCode.NOT_FOUND
        response = http.get(f"/v1/sessions/{server.session_id}/agent/contents")
        assert response.headers[MEMORY_PREFERENCE_HEADER] == "0"
        assert response.headers[MEMORY_HEADER] == "1"
    assert not any("preferences" in statement.lower() for statement in statements)


def test_native_unavailable_is_not_opt_out_and_explicit_snapshot_survives_outage(monkeypatch):
    monkeypatch.delenv("CLAUDE_CODE_DISABLE_AUTO_MEMORY", raising=False)
    spec = AgentSpec(spec_version=1, sub_agents=[AgentSpec(spec_version=1)])
    disabled = without_memory_tools(spec, opted_out=True)
    assert disabled.sub_agents[0].memory_opted_out is True
    assert disabled.tool_groups.memory is False

    async def unavailable(request):
        return httpx.Response(404, json={})

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(unavailable), base_url="http://test"
        ) as client:

            async def claude_env(agent, http):
                opted_out = await _session_memory_opted_out(agent, http, "session")
                return await _claude_auto_memory_env(agent, http, opted_out=opted_out)

            assert await claude_env(spec, client) == {}
            assert await _codex_own_memory_launch(spec, client) == ([], None)
            assert await claude_env(disabled, client) == {}
            assert await _codex_own_memory_launch(disabled, client) == (
                [],
                None,
            )
            advertised = AgentSpec(spec_version=1, memory_preference_available=True)
            assert await claude_env(advertised, client) == {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
            assert await _codex_own_memory_launch(advertised, client, session_id="session") == (
                ["features.memories=false"],
                None,
            )
            assert await claude_env(advertised, None) == {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}

    asyncio.run(run())
