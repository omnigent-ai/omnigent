"""READ callers receive a redacted bundle; editors retain the original."""

import asyncio
import io
import json
import tarfile
import uuid
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.db.utils import clear_engine_cache, get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.runner._entry import _AgentSpecCache, _resolve_agent_spec_from_server
from omnigent.runner.identity import AGENT_DOWNLOAD_TOOL_HEADER
from omnigent.runner.tool_dispatch import _execute_agent_tool
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.bundles import copy_agent_bundle, redacted_agent_bundle, validate_agent_bundle
from omnigent.server.routes.sessions import routes_agent
from omnigent.server.routes.sessions.routes_agent import register_agent_routes
from omnigent.server.routes.sessions.routes_core import register_core_routes
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.test_session_read_checkout_budget import _assert_one_checkout, meter_engine


def _source_bundle(
    agent_name: str,
    secret: str,
    *,
    executor: dict[str, object] | None = None,
    proxy_environment: str | None = None,
) -> bytes:
    if executor is None:
        executor = {
            "type": "omnigent",
            "model": "databricks-claude-opus-4-6",
            "config": {"harness": "cursor", "profile": secret},
        }
    config: dict[str, object] = {
        "spec_version": 1,
        "name": agent_name,
        "description": secret,
        "instructions": secret,
        "executor": executor,
    }
    files = {"private.txt": secret.encode()}
    if proxy_environment is not None:
        os_env = {
            "type": "caller_process",
            "sandbox": {
                "type": "linux_bwrap",
                "egress_rules": ["GET example.test/**"],
                "credential_proxy": [
                    {
                        "type": "https_bearer",
                        "target": "example.test",
                        "source": {"env": "TEST_CREDENTIAL"},
                    }
                ],
            },
        }
        if proxy_environment == "terminal":
            config["terminals"] = {"shell": {"command": "sh", "os_env": os_env}}
        elif proxy_environment == "subagent":
            config["tools"] = {"agents": ["child"]}
            child = {
                "spec_version": 1,
                "name": "child",
                "executor": {"type": "claude_sdk"},
                "os_env": os_env,
            }
            files["agents/child/config.yaml"] = json.dumps(child).encode()
        else:
            config["os_env"] = os_env
    files["config.yaml"] = json.dumps(config).encode()
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w:gz") as archive:
        for name, content in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
    return source.getvalue()


@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_EDIT, LEVEL_OWNER])
def test_read_only_agent_bundle_is_redacted(
    tmp_path: Path, level: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """READ gets a redacted bundle; EDIT and above get the original, over one checkout."""
    monkeypatch.setattr(routes_agent, "local_single_user_enabled", lambda: False)
    uri = f"sqlite:///{tmp_path / 'agent-bundle.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    agents = SqlAlchemyAgentStore(uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent = agents.create("a" * 32, "bundle-authority-test", "agents/bundle.tar.gz")
    secret = "SOURCE_PRIVATE_CREDENTIAL_23938"
    bundle = _source_bundle(agent.name, secret)
    artifacts.put(agent.bundle_location, bundle)
    conversation = conversations.create_conversation(agent_id=agent.id)
    permissions.grant("collaborator@example.com", conversation.id, level)

    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    app = FastAPI()
    app.state.policy_modules = ["example_org.policies.gate"]

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router, prefix="/v1")
    try:
        with (
            TestClient(app, headers={"X-Forwarded-Email": "collaborator@example.com"}) as client,
            meter_engine(get_or_create_engine(uri), monkeypatch) as meter,
        ):
            response = client.get(f"/v1/sessions/{conversation.id}/agent/contents")
        assert response.status_code == 200, response.text
        # The access check, the edit check, the session row and its agent share a connection.
        _assert_one_checkout(meter, "GET agent/contents")
        assert response.headers["cache-control"] == "no-store"
        # The runner takes handler authority from these headers.
        assert json.loads(response.headers["x-omnigent-policy-modules"]) == [
            "example_org.policies.gate"
        ]
        assert response.headers["x-omnigent-local-single-user"] == "0"
        if level == LEVEL_READ:
            assert response.headers["x-agent-bundle-redacted"] == "true"
            assert secret.encode() not in response.content
            with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
                assert archive.getnames() == ["config.yaml"]
                config = archive.extractfile("config.yaml")
                assert config is not None
                assert json.load(config) == {
                    "spec_version": 1,
                    "name": agent.name,
                    "executor": {"type": "omnigent", "config": {"harness": "cursor"}},
                }
            redacted_spec = validate_agent_bundle(response.content)
            assert redacted_spec.name == agent.name
            assert redacted_spec.executor.harness_kind == "cursor"
        else:
            assert response.headers["x-agent-bundle-redacted"] == "false"
            assert response.content == bundle

        async def check_spellings() -> None:
            dashed = str(uuid.UUID(conversation.id))
            spellings = (
                conversation.id,
                conversation.id.upper(),
                dashed,
                dashed.upper(),
                f"conv_{conversation.id}",
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"X-Forwarded-Email": "collaborator@example.com"},
            ) as client:
                for spelling in spellings:
                    fetched = await client.get(f"/v1/sessions/{spelling}/agent/contents")
                    assert fetched.status_code == 200
                    assert fetched.headers["x-agent-bundle-redacted"] == (
                        "true" if level == LEVEL_READ else "false"
                    )
                    cache = _AgentSpecCache(tmp_path / "spelling-cache")
                    if level == LEVEL_READ:
                        with pytest.raises(RuntimeError, match="redacted agent bundle"):
                            await _resolve_agent_spec_from_server(
                                client, cache, agent.id, spelling
                            )
                    else:
                        assert fetched.content == bundle
                        resolved = await _resolve_agent_spec_from_server(
                            client, cache, agent.id, spelling
                        )
                        assert resolved is not None and resolved.spec.name == agent.name
                other = uuid.uuid4().hex
                for spelling in (other, other.upper(), f"conv_{other}"):
                    fetched = await client.get(f"/v1/sessions/{spelling}/agent/contents")
                    assert fetched.status_code == 404

        asyncio.run(check_spellings())

        workspace = tmp_path / "runner"

        async def download_via_tool() -> dict[str, object]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"X-Forwarded-Email": "collaborator@example.com"},
            ) as server_client:
                result = await _execute_agent_tool(
                    "sys_agent_download",
                    {"session_id": conversation.id},
                    server_client=server_client,
                    agent_spec=None,
                    conversation_id=conversation.id,
                    runner_workspace=workspace,
                )
            return json.loads(result)

        tool_result = asyncio.run(download_via_tool())
        assert Path(str(tool_result["path"])).read_bytes() == response.content
        assert tool_result["redacted"] is (level == LEVEL_READ)
    finally:
        clear_engine_cache()


@pytest.mark.parametrize(
    "flow,level,proxy_environment,expected_status",
    [
        ("new", LEVEL_OWNER, "root", 201),
        ("fork", LEVEL_OWNER, "root", 201),
        ("new", LEVEL_EDIT, "root", 403),
        ("new", LEVEL_EDIT, "terminal", 403),
        ("new", LEVEL_EDIT, "subagent", 403),
        ("fork", LEVEL_EDIT, "root", 403),
        ("fork", LEVEL_EDIT, "terminal", 403),
        ("fork", LEVEL_EDIT, "subagent", 403),
        ("fork_select", LEVEL_EDIT, "root", 403),
        ("new", LEVEL_EDIT, None, 201),
        ("fork", LEVEL_EDIT, None, 201),
        ("fork", LEVEL_READ, "root", 201),
    ],
)
def test_session_agent_credential_proxy_adoption(
    tmp_path: Path,
    flow: str,
    level: int,
    proxy_environment: str | None,
    expected_status: int,
) -> None:
    uri = f"sqlite:///{tmp_path / 'credential-proxy.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    agents = SqlAlchemyAgentStore(uri)
    artifacts_dir = tmp_path / "artifacts"
    artifacts = LocalArtifactStore(str(artifacts_dir))
    owner = "owner@example.com"
    user = owner if level == LEVEL_OWNER else "collaborator@example.com"
    agent = agents.create_user_agent("d" * 32, "stored-agent", "agents/stored.tar.gz", owner)
    bundle = _source_bundle(agent.name, "fixture", proxy_environment=proxy_environment)
    # A stored proxy bundle predates the upload refusal, so it is read as stored.
    assert validate_agent_bundle(bundle, allow_credential_proxy=True).name == agent.name
    artifacts.put(agent.bundle_location, bundle)
    source = conversations.create_conversation(agent_id=agent.id)
    permissions.grant(user, source.id, level)
    if flow == "fork_select":
        default = agents.create("e" * 32, "default-agent", "agents/default.tar.gz")
        artifacts.put(default.bundle_location, _source_bundle(default.name, "fixture"))
        source = conversations.create_conversation(agent_id=default.id)
        permissions.grant(user, source.id, LEVEL_OWNER)
    existing_files = {path for path in artifacts_dir.rglob("*") if path.is_file()}

    router = APIRouter()
    register_core_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router, prefix="/v1")
    path = "/v1/sessions" if flow == "new" else f"/v1/sessions/{source.id}/fork"
    body = {"agent_id": agent.id} if flow in ("new", "fork_select") else {}
    try:
        with TestClient(app, headers={"X-Forwarded-Email": user}) as client:
            response = client.post(path, json=body)
        assert response.status_code == expected_status, response.text
        if expected_status == 403:
            assert "Select a different agent" in response.json()["error"]
            assert {path for path in artifacts_dir.rglob("*") if path.is_file()} == existing_files
            return

        session = conversations.get_conversation(response.json()["id"])
        assert session is not None and session.agent_id is not None
        if user == owner:
            assert session.agent_id == agent.id
        else:
            assert session.agent_id != agent.id
            copied = agents.get(session.agent_id)
            assert copied is not None and copied.created_by == user
            copied_bundle = artifacts.get(copied.bundle_location)
            if level == LEVEL_READ:
                spec = validate_agent_bundle(copied_bundle)
                assert spec.os_env is None or spec.os_env.sandbox is None
            else:
                assert copied_bundle == bundle
    finally:
        clear_engine_cache()


def test_fork_copy_can_omit_every_source_file(tmp_path: Path) -> None:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    secret = "private credential in an arbitrary bundle file"
    source = _source_bundle("bundle-authority-test", secret)
    artifacts.put("agent/source", source)

    location = copy_agent_bundle(
        artifacts, "agent/source", "fork-agent", redacted_name="bundle-authority-test"
    )
    copied = artifacts.get(location)
    assert copied is not None
    with tarfile.open(fileobj=io.BytesIO(copied), mode="r:gz") as archive:
        assert archive.getnames() == ["config.yaml"]
        config = archive.extractfile("config.yaml")
        assert config is not None
        assert json.load(config) == {
            "spec_version": 1,
            "name": "bundle-authority-test",
            "executor": {"type": "omnigent", "config": {"harness": "cursor"}},
        }
    assert validate_agent_bundle(copied).executor.harness_kind == "cursor"


def test_invalid_source_does_not_expose_config_in_redaction_error() -> None:
    secret = "SOURCE_PRIVATE_CREDENTIAL_INVALID"
    source = io.BytesIO()
    config = f"spec_version: 1\nname: agent\ninstructions: [{secret}".encode()
    with tarfile.open(fileobj=source, mode="w:gz") as archive:
        member = tarfile.TarInfo("config.yaml")
        member.size = len(config)
        archive.addfile(member, io.BytesIO(config))

    with pytest.raises(OmnigentError, match="Agent bundle cannot be redacted") as exc:
        redacted_agent_bundle("agent", source.getvalue())
    assert secret not in str(exc.value)


def test_redaction_retains_non_omnigent_executor_type() -> None:
    source = _source_bundle("sdk-agent", "private credential", executor={"type": "claude_sdk"})

    redacted = redacted_agent_bundle("sdk-agent", source)

    with tarfile.open(fileobj=io.BytesIO(redacted), mode="r:gz") as archive:
        assert archive.getnames() == ["config.yaml"]
        config = archive.extractfile("config.yaml")
        assert config is not None
        assert json.load(config) == {
            "spec_version": 1,
            "name": "sdk-agent",
            "executor": {"type": "claude_sdk"},
        }
    assert validate_agent_bundle(redacted).executor.harness_kind == "claude_sdk"


@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_EDIT])
def test_fork_agent_copy_is_redacted_only_for_read(tmp_path: Path, level: int) -> None:
    """A READ fork gets a redacted agent copy; an EDIT fork keeps the full bundle."""
    uri = f"sqlite:///{tmp_path / 'fork-bundle.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    agents = SqlAlchemyAgentStore(uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent = agents.create("b" * 32, "shared-agent", "agents/shared.tar.gz")
    secret = "SOURCE_PRIVATE_CREDENTIAL_FORK"
    original = _source_bundle(agent.name, secret)
    artifacts.put(agent.bundle_location, original)
    source = conversations.create_conversation(agent_id=agent.id)
    permissions.grant("collaborator@example.com", source.id, level)

    router = APIRouter()
    register_core_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, error: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"error": str(error)})

    app.include_router(router, prefix="/v1")
    try:
        with TestClient(app, headers={"X-Forwarded-Email": "collaborator@example.com"}) as client:
            response = client.post(f"/v1/sessions/{source.id}/fork", json={})
        assert response.status_code == 201, response.text
        fork = conversations.get_conversation(response.json()["id"])
        assert fork is not None
        assert fork.agent_id is not None
        if level == LEVEL_EDIT:
            # An editor's fork shares the source agent and its original bundle.
            assert fork.agent_id == source.agent_id
            assert artifacts.get(agent.bundle_location) == original
            return
        assert fork.agent_id != source.agent_id
        fork_agent = agents.get(fork.agent_id)
        assert fork_agent is not None
        bundle = artifacts.get(fork_agent.bundle_location)
        assert bundle is not None
        with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as archive:
            assert archive.getnames() == ["config.yaml"]
            config = archive.extractfile("config.yaml")
            assert config is not None
            assert json.load(config) == {
                "spec_version": 1,
                "name": agent.name,
                "executor": {"type": "omnigent", "config": {"harness": "cursor"}},
            }
        assert validate_agent_bundle(bundle).executor.harness_kind == "cursor"
    finally:
        clear_engine_cache()


def test_only_an_older_runner_loading_the_spec_gets_the_tool_group_opt_out_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An author's ``tool_groups.spaces: false`` stays in every export, sys_agent_download
    included; only a runner that loads the spec without naming the group gets it dropped,
    since its parser would refuse the key and it has no space tools anyway."""
    import yaml

    from omnigent.automations_availability import ACCEPTED_TOOL_GROUPS_HEADER
    from omnigent.mcp_selection import MCP_SELECTION_HEADER
    from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN, RUNNER_TUNNEL_TOKEN_HEADER

    monkeypatch.setattr(routes_agent, "local_single_user_enabled", lambda: False)
    uri = f"sqlite:///{tmp_path / 'agent-bundle.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    agents = SqlAlchemyAgentStore(uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent = agents.create("b" * 32, "opted-out", "agents/opted-out.tar.gz")
    config = json.dumps(
        {
            "spec_version": 1,
            "name": agent.name,
            "instructions": "Help.",
            "executor": {"type": "omnigent", "config": {"harness": "cursor"}},
            "tool_groups": {"spaces": False},
        }
    ).encode()
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w:gz") as archive:
        member = tarfile.TarInfo("config.yaml")
        member.size = len(config)
        archive.addfile(member, io.BytesIO(config))
    bundle = source.getvalue()
    artifacts.put(agent.bundle_location, bundle)
    conversation = conversations.create_conversation(agent_id=agent.id)
    permissions.grant("author@example.com", conversation.id, LEVEL_EDIT)

    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    app = FastAPI()
    app.include_router(router, prefix="/v1")

    def tool_groups(content: bytes) -> object:
        with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
            data = archive.extractfile("config.yaml")
            assert data is not None
            return yaml.safe_load(data).get("tool_groups")

    path = f"/v1/sessions/{conversation.id}/agent/contents"
    try:
        with TestClient(app, headers={"X-Forwarded-Email": "author@example.com"}) as client:
            exported = client.get(path)
            older_runner = client.get(path, headers={MCP_SELECTION_HEADER: "1"})
            current_runner = client.get(
                path, headers={MCP_SELECTION_HEADER: "1", ACCEPTED_TOOL_GROUPS_HEADER: "spaces"}
            )
            # A host reading the session's skills parses the spec too: one from before the
            # group sends neither header, only its first-party Origin.
            older_host = client.get(path, headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN})
            current_host = client.get(
                path,
                headers={
                    "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
                    ACCEPTED_TOOL_GROUPS_HEADER: "spaces",
                },
            )
            # A runner's own tool calls (sys_agent_download) carry its tunnel token, and a
            # CLI export names the CLI.
            runner_tool = client.get(
                path,
                headers={
                    "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
                    RUNNER_TUNNEL_TOKEN_HEADER: "synthetic-binding-token",
                },
            )
            cli_export = client.get(
                path,
                headers={
                    "Origin": OMNIGENT_INTERNAL_WS_ORIGIN,
                    "User-Agent": "omnigent-cli/0.0.0 python-httpx/0.0.0",
                },
            )
        assert exported.status_code == 200, exported.text
        assert exported.content == bundle
        assert current_runner.content == bundle
        assert tool_groups(older_runner.content) is None
        assert older_host.status_code == 200, older_host.text
        assert tool_groups(older_host.content) is None
        assert current_host.content == bundle
        assert runner_tool.content == bundle
        assert cli_export.content == bundle

        async def download_via_tool() -> dict[str, object]:
            # Named the way the runner's own server client names itself.
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={
                    "X-Forwarded-Email": "author@example.com",
                    "User-Agent": "omnigent-runner/0.0.0 python-httpx/0.0.0",
                },
            ) as server_client:
                result = await _execute_agent_tool(
                    "sys_agent_download",
                    {"session_id": conversation.id},
                    server_client=server_client,
                    agent_spec=None,
                    conversation_id=conversation.id,
                    runner_workspace=tmp_path / "runner",
                )
            return json.loads(result)

        downloaded = asyncio.run(download_via_tool())
        assert tool_groups(Path(str(downloaded["path"])).read_bytes()) == {"spaces": False}
    finally:
        clear_engine_cache()


@pytest.mark.parametrize(
    "executing_actor,target_actor,same_session,expected_redacted",
    [
        # A collaborator's turn redacts; the owner's or an unrecorded turn does not.
        ("editor@example.com", None, True, True),
        ("reader@example.com", None, True, True),
        ("owner@example.com", None, True, False),
        (None, None, True, False),
        # The actor comes from the executing conversation, not the requested one.
        ("editor@example.com", None, False, True),
        (None, "editor@example.com", False, False),
        ("owner@example.com", "editor@example.com", False, False),
    ],
)
def test_tool_download_redacts_for_a_collaborator_turn(
    tmp_path: Path,
    executing_actor: str | None,
    target_actor: str | None,
    same_session: bool,
    expected_redacted: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sys_agent_download redacts when the turn actor that runs it is not an owner."""
    monkeypatch.setattr(routes_agent, "local_single_user_enabled", lambda: False)
    uri = f"sqlite:///{tmp_path / 'agent-bundle.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    agents = SqlAlchemyAgentStore(uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent = agents.create("c" * 32, "turn-actor-download-test", "agents/bundle.tar.gz")
    secret = "OWNER_MCP_CREDENTIAL_TURN_ACTOR"
    bundle = _source_bundle(agent.name, secret)
    artifacts.put(agent.bundle_location, bundle)
    executing = conversations.create_conversation(agent_id=agent.id)
    target = executing if same_session else conversations.create_conversation(agent_id=agent.id)
    for conversation in {executing.id: executing, target.id: target}.values():
        permissions.grant("owner@example.com", conversation.id, LEVEL_OWNER)
        permissions.grant("editor@example.com", conversation.id, LEVEL_EDIT)
        permissions.grant("reader@example.com", conversation.id, LEVEL_READ)
    if executing_actor is not None:
        conversations.set_labels(executing.id, {"omnigent.turn_actor": executing_actor})
    if target_actor is not None and not same_session:
        conversations.set_labels(target.id, {"omnigent.turn_actor": target_actor})

    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    workspace = tmp_path / "runner"

    async def download_via_tool() -> dict[str, object]:
        # The runner's server client authenticates as the session owner for every turn.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"X-Forwarded-Email": "owner@example.com"},
        ) as server_client:
            result = await _execute_agent_tool(
                "sys_agent_download",
                {"session_id": target.id},
                server_client=server_client,
                agent_spec=None,
                conversation_id=executing.id,
                runner_workspace=workspace,
            )
        return json.loads(result)

    try:
        tool_result = asyncio.run(download_via_tool())
        downloaded = Path(str(tool_result["path"])).read_bytes()
        assert tool_result["redacted"] is expected_redacted
        if expected_redacted:
            assert secret.encode() not in downloaded
            assert validate_agent_bundle(downloaded).name == agent.name
        else:
            assert downloaded == bundle
    finally:
        clear_engine_cache()


def test_download_header_naming_an_unknown_conversation_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An owner's request whose header names no reachable conversation gets the redacted bundle."""
    monkeypatch.setattr(routes_agent, "local_single_user_enabled", lambda: False)
    uri = f"sqlite:///{tmp_path / 'agent-bundle.db'}"
    conversations = SqlAlchemyConversationStore(uri)
    permissions = SqlAlchemyPermissionStore(uri)
    agents = SqlAlchemyAgentStore(uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent = agents.create("d" * 32, "unknown-executing-download-test", "agents/bundle.tar.gz")
    bundle = _source_bundle(agent.name, "UNKNOWN_EXECUTING_CREDENTIAL")
    artifacts.put(agent.bundle_location, bundle)
    conversation = conversations.create_conversation(agent_id=agent.id)
    permissions.grant("owner@example.com", conversation.id, LEVEL_OWNER)
    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    app = FastAPI()
    app.include_router(router, prefix="/v1")
    try:
        with TestClient(app, headers={"X-Forwarded-Email": "owner@example.com"}) as client:
            response = client.get(
                f"/v1/sessions/{conversation.id}/agent/contents",
                headers={AGENT_DOWNLOAD_TOOL_HEADER: "conv_" + "e" * 32},
            )
        assert response.status_code == 200, response.text
        assert response.headers["x-agent-bundle-redacted"] == "true"
    finally:
        clear_engine_cache()
