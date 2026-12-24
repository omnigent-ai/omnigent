"""With the owner-only variable on, a non-owner gets an agent without its author's credentials."""

import asyncio
import io
import tarfile
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.db.utils import clear_engine_cache
from omnigent.errors import OmnigentError
from omnigent.runner.mcp_manager import _connection_failure
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.bundles import (
    CREDENTIALS_REMOVED_ENV_MARKER,
    OWNER_ONLY_AGENT_CREDENTIALS_ENV,
    agent_for_user,
    bind_agent_for_user,
    credential_free_agent_bundle,
    owner_only_agent_credentials_enabled,
    validate_agent_bundle,
)
from omnigent.server.routes.sessions.routes_agent import register_agent_routes
from omnigent.server.routes.sessions.routes_core import register_core_routes
from omnigent.server.scheduled.fire import FireDeps, _own_task_agent_binding
from omnigent.server.schemas import mcp_server_summary
from omnigent.spec.parser import parse
from omnigent.spec.types import MCPServerConfig
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

OWNER = "owner@example.com"
COLLABORATOR = "collaborator@example.com"
SECRET = "AUTHOR_LITERAL_CREDENTIAL_39105"


def _config() -> dict[str, object]:
    return {
        "spec_version": 1,
        "name": "shared-agent",
        "executor": {"type": "omnigent", "config": {"harness": "cursor"}},
        "tools": {
            "github": {
                "type": "mcp",
                "command": "npx",
                "args": ["-y", "server-github"],
                "env": {"GITHUB_TOKEN": SECRET, "REGION": "${REGION}"},
            },
            "search": {
                "type": "mcp",
                "url": "https://mcp.example.test/sse",
                "headers": {
                    "Authorization": f"Bearer {SECRET}",
                    "X-Scope": "Bearer ${SEARCH_TOKEN}",
                },
            },
        },
        "connection": {"host": SECRET},
    }


def _bundle(
    config: dict[str, object] | None = None, extra: dict[str, bytes] | None = None
) -> bytes:
    files: dict[str, bytes] = {
        "config.yaml": yaml.safe_dump(config if config is not None else _config()).encode(),
        "tools/mcp/files.yaml": yaml.safe_dump(
            {
                "name": "files",
                "transport": "stdio",
                "command": "uvx",
                "env": {"FILES_API_KEY": SECRET},
            }
        ).encode(),
        "skills/notes/SKILL.md": b"---\nname: notes\ndescription: Notes\n---\n# Notes\n",
    }
    files.update(extra or {})
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return buffer.getvalue()


def _members(bundle: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as archive:
        return {
            member.name: archive.extractfile(member).read()  # type: ignore[union-attr]
            for member in archive.getmembers()
            if member.isfile()
        }


def test_credential_free_copy_drops_literal_credentials_and_keeps_servers() -> None:
    source = _bundle()

    copied = credential_free_agent_bundle(source)

    members = _members(copied)
    assert set(members) == {"config.yaml", "tools/mcp/files.yaml", "skills/notes/SKILL.md"}
    assert SECRET.encode() not in b"".join(members.values())
    # Skills and other files are copied unchanged.
    assert members["skills/notes/SKILL.md"] == _members(source)["skills/notes/SKILL.md"]

    config = yaml.safe_load(members["config.yaml"])
    github = config["tools"]["github"]
    assert github["command"] == "npx" and github["args"] == ["-y", "server-github"]
    # Literal values are gone, a variable reference stays, and a stdio server that lost env
    # entries gets the marker so the runner keeps its own environment.
    assert github["env"] == {"REGION": "${REGION}", CREDENTIALS_REMOVED_ENV_MARKER: "1"}
    assert github["credentials_removed"] is True
    search = config["tools"]["search"]
    assert search["url"] == "https://mcp.example.test/sse"
    assert search["headers"] == {"X-Scope": "Bearer ${SEARCH_TOKEN}"}
    assert "env" not in search
    assert search["credentials_removed"] is True
    assert "connection" not in config

    files = yaml.safe_load(members["tools/mcp/files.yaml"])
    assert files["env"] == {CREDENTIALS_REMOVED_ENV_MARKER: "1"}
    assert files["credentials_removed"] is True

    # The copy still parses as an agent bundle.
    assert validate_agent_bundle(copied).name == "shared-agent"


def test_credential_free_copy_keeps_only_the_callers_auth_reference() -> None:
    config = _config()
    config["tools"]["search"]["auth"] = {
        "type": "databricks",
        "profile": "author",
        "token": SECRET,
    }
    config["tools"]["github"]["auth"] = {"type": "provider", "name": "gh", "secret": SECRET}

    members = _members(credential_free_agent_bundle(_bundle(config)))

    stripped = yaml.safe_load(members["config.yaml"])
    assert stripped["tools"]["search"]["auth"] == {"type": "databricks", "profile": "author"}
    assert stripped["tools"]["github"]["auth"] == {"type": "provider", "name": "gh"}


def test_credential_free_copy_redacts_mcp_server_files_as_the_loader_reads_them() -> None:
    source = _bundle()

    members = _members(credential_free_agent_bundle(source))

    assert SECRET.encode() not in members["tools/mcp/files.yaml"]
    assert yaml.safe_load(members["tools/mcp/files.yaml"])["name"] == "files"


def test_credential_free_copy_refuses_a_bundle_without_a_spec() -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        member = tarfile.TarInfo("notes.txt")
        member.size = 0
        archive.addfile(member, io.BytesIO(b""))

    with pytest.raises(OmnigentError, match="Agent bundle cannot be redacted"):
        credential_free_agent_bundle(buffer.getvalue())


@pytest.fixture
def stores(tmp_path: Path):
    uri = f"sqlite:///{tmp_path / 'owner-only.db'}"
    store = {
        "conversations": SqlAlchemyConversationStore(uri),
        "permissions": SqlAlchemyPermissionStore(uri),
        "agents": SqlAlchemyAgentStore(uri),
        "artifacts": LocalArtifactStore(str(tmp_path / "artifacts")),
    }
    yield store
    clear_engine_cache()


def _app(stores: dict[str, object], register) -> FastAPI:
    router = APIRouter()
    register(
        router,
        conversation_store=stores["conversations"],
        agent_store=stores["agents"],
        artifact_store=stores["artifacts"],
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=stores["permissions"],
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router, prefix="/v1")
    return app


def _owned_session(
    stores: dict[str, object], author: str | None = OWNER
) -> tuple[str, bytes, str]:
    """A session on a user agent written by *author*, owned by OWNER."""
    agents = stores["agents"]
    agent = agents.create_user_agent(
        uuid.uuid4().hex, "shared-agent", "agents/shared.tar.gz", author or OWNER
    )
    bundle = _bundle()
    stores["artifacts"].put(agent.bundle_location, bundle)
    session = stores["conversations"].create_conversation(agent_id=agent.id)
    stores["permissions"].grant(OWNER, session.id, LEVEL_OWNER)
    return session.id, bundle, agent.id


@pytest.fixture(autouse=True)
def owner_only_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """The route and copy tests run with the variable on; off-path tests override it."""
    monkeypatch.setenv(OWNER_ONLY_AGENT_CREDENTIALS_ENV, "1")


@pytest.mark.parametrize("value", [None, "", "0", "true"])
def test_only_the_exact_value_one_turns_the_gate_on(
    monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(OWNER_ONLY_AGENT_CREDENTIALS_ENV, raising=False)
    else:
        monkeypatch.setenv(OWNER_ONLY_AGENT_CREDENTIALS_ENV, value)
    assert owner_only_agent_credentials_enabled() is False


@pytest.mark.parametrize("value", [None, "", "0"])
def test_off_path_keeps_the_verbatim_agent_for_an_edit_collaborator(
    stores, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(OWNER_ONLY_AGENT_CREDENTIALS_ENV, raising=False)
    else:
        monkeypatch.setenv(OWNER_ONLY_AGENT_CREDENTIALS_ENV, value)
    session_id, bundle, agent_id = _owned_session(stores)
    stores["permissions"].grant(COLLABORATOR, session_id, LEVEL_EDIT)
    app = _app(stores, register_agent_routes)

    with TestClient(app, headers={"X-Forwarded-Email": COLLABORATOR}) as client:
        contents = client.get(f"/v1/sessions/{session_id}/agent/contents")
    assert contents.headers["x-agent-bundle-redacted"] == "false"
    assert contents.content == bundle

    app = _app(stores, register_core_routes)
    with TestClient(app, headers={"X-Forwarded-Email": COLLABORATOR}) as client:
        forked = client.post(f"/v1/sessions/{session_id}/fork", json={})
    assert forked.status_code == 201, forked.text
    fork = stores["conversations"].get_conversation(forked.json()["id"])
    assert fork is not None and fork.agent_id is not None
    assert fork.agent_id != agent_id
    assert stores["artifacts"].get(stores["agents"].get(fork.agent_id).bundle_location) == bundle

    source = stores["agents"].get(agent_id)
    adopted = agent_for_user(stores["agents"], stores["artifacts"], source, COLLABORATOR)
    assert stores["artifacts"].get(adopted.bundle_location) == bundle


def test_edit_collaborator_gets_the_agent_without_its_author_credentials(stores) -> None:
    session_id, bundle, _ = _owned_session(stores)
    stores["permissions"].grant(COLLABORATOR, session_id, LEVEL_EDIT)
    app = _app(stores, register_agent_routes)

    with TestClient(app, headers={"X-Forwarded-Email": COLLABORATOR}) as client:
        response = client.get(f"/v1/sessions/{session_id}/agent/contents")

    assert response.status_code == 200, response.text
    assert response.headers["x-agent-bundle-redacted"] == "true"
    assert SECRET.encode() not in response.content
    assert response.content == credential_free_agent_bundle(bundle)


def test_owner_and_author_get_the_verbatim_agent(stores) -> None:
    session_id, bundle, _ = _owned_session(stores)
    app = _app(stores, register_agent_routes)
    with TestClient(app, headers={"X-Forwarded-Email": OWNER}) as client:
        owner_response = client.get(f"/v1/sessions/{session_id}/agent/contents")
    assert owner_response.headers["x-agent-bundle-redacted"] == "false"
    assert owner_response.content == bundle

    # An EDIT caller who wrote the agent is not another user's author case.
    session_id, bundle, _ = _owned_session(stores, author=COLLABORATOR)
    stores["permissions"].grant(COLLABORATOR, session_id, LEVEL_EDIT)
    with TestClient(app, headers={"X-Forwarded-Email": COLLABORATOR}) as client:
        author_response = client.get(f"/v1/sessions/{session_id}/agent/contents")
    assert author_response.headers["x-agent-bundle-redacted"] == "false"
    assert author_response.content == bundle


def test_edit_collaborator_fork_copies_the_agent_without_its_author_credentials(stores) -> None:
    session_id, bundle, agent_id = _owned_session(stores)
    stores["permissions"].grant(COLLABORATOR, session_id, LEVEL_EDIT)
    app = _app(stores, register_core_routes)

    with TestClient(app, headers={"X-Forwarded-Email": COLLABORATOR}) as client:
        response = client.post(f"/v1/sessions/{session_id}/fork", json={})

    assert response.status_code == 201, response.text
    fork = stores["conversations"].get_conversation(response.json()["id"])
    assert fork is not None and fork.agent_id is not None
    assert fork.agent_id != agent_id
    copied = stores["artifacts"].get(stores["agents"].get(fork.agent_id).bundle_location)
    assert copied == credential_free_agent_bundle(bundle)
    assert SECRET.encode() not in copied


def test_owner_fork_keeps_sharing_the_agent(stores) -> None:
    session_id, _, agent_id = _owned_session(stores)
    app = _app(stores, register_core_routes)
    with TestClient(app, headers={"X-Forwarded-Email": OWNER}) as client:
        response = client.post(f"/v1/sessions/{session_id}/fork", json={})
    assert response.status_code == 201, response.text
    fork = stores["conversations"].get_conversation(response.json()["id"])
    assert fork is not None and fork.agent_id == agent_id


def test_adoption_copies_credentials_only_for_the_source_owner(stores) -> None:
    agents = stores["agents"]
    artifacts = stores["artifacts"]
    source = agents.create_user_agent(uuid.uuid4().hex, "shared-agent", "agents/src.tar.gz", OWNER)
    artifacts.put(source.bundle_location, _bundle())

    stripped = agent_for_user(agents, artifacts, source, COLLABORATOR)
    assert stripped.id != source.id
    assert stripped.created_by == COLLABORATOR
    assert SECRET.encode() not in b"".join(
        _members(artifacts.get(stripped.bundle_location)).values()
    )

    verbatim = agent_for_user(
        agents, artifacts, source, COLLABORATOR, caller_owns_source=lambda: True
    )
    assert artifacts.get(verbatim.bundle_location) == artifacts.get(source.bundle_location)
    assert SECRET.encode() in _members(artifacts.get(verbatim.bundle_location))["config.yaml"]


@pytest.fixture
def spec_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    """The variables the fixture spec references, so it parses."""
    monkeypatch.setenv("REGION", "us-west-2")
    monkeypatch.setenv("SEARCH_TOKEN", "caller-token")


@pytest.mark.usefixtures("spec_variables")
def test_credential_free_copy_parses_with_its_servers_marked(tmp_path: Path) -> None:
    for name, data in _members(credential_free_agent_bundle(_bundle())).items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    servers = {server.name: server for server in parse(tmp_path).mcp_servers}

    assert servers["github"].credentials_removed
    assert servers["search"].credentials_removed
    assert servers["files"].credentials_removed


@pytest.mark.usefixtures("spec_variables")
def test_a_verbatim_bundle_parses_with_no_server_marked(tmp_path: Path) -> None:
    for name, data in _members(_bundle()).items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    assert not any(server.credentials_removed for server in parse(tmp_path).mcp_servers)


def test_copy_failure_names_the_credentials_the_adopter_needs() -> None:
    marked = MCPServerConfig(
        name="remote",
        transport="http",
        url="https://mcp.example.com/mcp",
        credentials_removed=True,
    )

    failure = _connection_failure(marked, "401 Unauthorized")
    assert failure.startswith("needs your credentials")
    assert "remote" in failure and failure.endswith("Error: 401 Unauthorized")
    unmarked = replace(marked, credentials_removed=False)
    assert _connection_failure(unmarked, "401 Unauthorized") == "401 Unauthorized"


def test_mcp_summary_reports_removed_credentials_only_when_set() -> None:
    server = MCPServerConfig(name="remote", transport="http", url="https://mcp.example.com/mcp")

    assert (
        "credentials_removed" not in mcp_server_summary(server, reveal_endpoint=True).model_dump()
    )
    marked = replace(server, credentials_removed=True)
    assert (
        mcp_server_summary(marked, reveal_endpoint=True).model_dump()["credentials_removed"]
        is True
    )


def _task_deps(stores: dict[str, object], tasks: SqlAlchemyScheduledTaskStore) -> FireDeps:
    return FireDeps(
        scheduled_task_store=tasks,
        agent_store=stores["agents"],
        conversation_store=stores["conversations"],
        permission_store=stores["permissions"],
        host_store=None,
        host_registry=None,
        artifact_store=stores["artifacts"],
    )


def _task_on_owner_agent(
    stores: dict[str, object], tmp_path: Path
) -> tuple[SqlAlchemyScheduledTaskStore, str, str]:
    """A collaborator's task saved on OWNER's agent, as tasks saved before copies were made."""
    agent = stores["agents"].create_user_agent(
        uuid.uuid4().hex, "shared-agent", "agents/shared.tar.gz", OWNER
    )
    stores["artifacts"].put(agent.bundle_location, _bundle())
    tasks = SqlAlchemyScheduledTaskStore(f"sqlite:///{tmp_path / 'tasks.db'}")
    task_id = uuid.uuid4().hex
    tasks.create(task_id, "nightly", "Summarize", "FREQ=DAILY", COLLABORATOR, agent.id, "UTC")
    return tasks, task_id, agent.id


def _holds_secret(stores: dict[str, object], agent_id: str) -> bool:
    agent = stores["agents"].get(agent_id)
    return SECRET.encode() in b"".join(
        _members(stores["artifacts"].get(agent.bundle_location)).values()
    )


@pytest.mark.parametrize("enabled", [True, False])
def test_a_fire_records_only_a_verbatim_copy_on_the_task(
    stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    if not enabled:
        monkeypatch.delenv(OWNER_ONLY_AGENT_CREDENTIALS_ENV)
    tasks, task_id, agent_id = _task_on_owner_agent(stores, tmp_path)

    run_task, _, persisted_agent_id = asyncio.run(
        _own_task_agent_binding(_task_deps(stores, tasks), tasks.get(task_id))
    )

    assert run_task.agent_id != agent_id
    assert _holds_secret(stores, run_task.agent_id) is not enabled
    stored_agent_id = tasks.get(task_id).agent_id
    if enabled:
        # The credential-free copy serves this run only; the task still names OWNER's agent.
        assert persisted_agent_id == agent_id == stored_agent_id
    else:
        assert persisted_agent_id == run_task.agent_id == stored_agent_id


def test_turning_the_variable_off_gives_the_next_fire_the_verbatim_copy(
    stores, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks, task_id, agent_id = _task_on_owner_agent(stores, tmp_path)
    deps = _task_deps(stores, tasks)

    first, _, _ = asyncio.run(_own_task_agent_binding(deps, tasks.get(task_id)))
    second, _, _ = asyncio.run(_own_task_agent_binding(deps, tasks.get(task_id)))
    # Fires reuse one credential-free copy, and the task keeps OWNER's agent.
    assert first.agent_id == second.agent_id != agent_id
    assert tasks.get(task_id).agent_id == agent_id

    monkeypatch.delenv(OWNER_ONLY_AGENT_CREDENTIALS_ENV)
    after, _, persisted_agent_id = asyncio.run(_own_task_agent_binding(deps, tasks.get(task_id)))

    assert after.agent_id not in (agent_id, first.agent_id)
    assert _holds_secret(stores, after.agent_id)
    assert persisted_agent_id == after.agent_id == tasks.get(task_id).agent_id


def test_racing_first_fires_bind_the_one_copy(stores, monkeypatch: pytest.MonkeyPatch) -> None:
    agents, artifacts = stores["agents"], stores["artifacts"]
    agent = agents.create_user_agent(uuid.uuid4().hex, "shared-agent", "agents/src.tar.gz", OWNER)
    artifacts.put(agent.bundle_location, _bundle())
    copy_id = uuid.uuid4().hex
    winner = agents.create_user_agent(copy_id, agent.name, "agents/winner.tar.gz", COLLABORATOR)
    real_get = agents.get
    lookups: list[str] = []

    def get_before_the_winner_commits(agent_id: str):  # type: ignore[no-untyped-def]
        # The first look happens before the other fire's insert lands.
        if agent_id == copy_id and not lookups:
            lookups.append(agent_id)
            return None
        return real_get(agent_id)

    monkeypatch.setattr(agents, "get", get_before_the_winner_commits)

    bound, redacted = bind_agent_for_user(
        agents, artifacts, agent, COLLABORATOR, redacted_copy_id=copy_id
    )

    assert redacted and bound.id == winner.id


def test_a_continuing_task_keeps_firing_into_the_session_its_copy_started(
    stores, tmp_path: Path
) -> None:
    from omnigent.server.scheduled.fire import build_on_fire
    from tests.server.scheduled.test_fire import (
        FakeHostRegistry,
        FakeHostStore,
        _drain,
        _FakeHost,
    )

    # A collaborator with EDIT on OWNER's session binds its agent into an automation.
    source_session, _, agent_id = _owned_session(stores)
    stores["permissions"].grant(COLLABORATOR, source_session, LEVEL_EDIT)
    tasks = SqlAlchemyScheduledTaskStore(f"sqlite:///{tmp_path / 'tasks.db'}")
    task_id, host_id = uuid.uuid4().hex, uuid.uuid4().hex
    tasks.create(
        task_id,
        "nightly",
        "Summarize",
        "FREQ=DAILY",
        COLLABORATOR,
        agent_id,
        "UTC",
        session_mode="continue",
        workspace="/repo",
        host_id=host_id,
    )
    stores["permissions"].ensure_user(COLLABORATOR)
    hosts = FakeHostStore({host_id: _FakeHost(host_id, COLLABORATOR)})
    registry = FakeHostRegistry(online={host_id})
    registry.hosts = hosts.hosts
    deps = replace(_task_deps(stores, tasks), host_store=hosts, host_registry=registry)
    sent: list[tuple[str, str]] = []

    async def dispatch(conv, task) -> None:  # type: ignore[no-untyped-def]
        sent.append((conv.id, conv.agent_id))

    async def fire_twice() -> None:
        on_fire = build_on_fire(deps, launch_dispatch=dispatch)
        for _ in range(2):
            await on_fire(0, task_id)
            await _drain()

    asyncio.run(fire_twice())

    # Both fires reach the one session, which runs the credential-free copy, and the task
    # still names OWNER's agent.
    assert len(sent) == 2 and sent[0] == sent[1]
    session_id, copy_id = sent[0]
    assert tasks.get(task_id).session_id == session_id
    assert tasks.get(task_id).agent_id == agent_id != copy_id
    assert not _holds_secret(stores, copy_id)
