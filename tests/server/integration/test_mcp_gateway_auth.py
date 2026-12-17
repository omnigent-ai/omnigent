"""The general gateway retains authenticated session permissions."""

from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.types import Tool

from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService
from tests.server.helpers import create_test_agent
from tests.server.integration.test_session_agent_owner import auth_app as auth_app


@pytest.fixture(autouse=True)
def multi_user(monkeypatch):
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)


@pytest.mark.asyncio
async def test_gateway_checks_session_permissions_before_backend(
    auth_app, auth_client, monkeypatch, db_uri
):
    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER", raising=False)
    registry = McpRegistry(
        McpRegistryConfig(
            services=[
                McpService(
                    id="tracker",
                    title="Tracker",
                    url="https://example.test/mcp",
                    auth="none",
                    tools=["read_ticket"],
                )
            ]
        ),
        None,
    )
    auth_app.state.mcp_registry = registry
    backend = AsyncMock()
    backend.list_tools.return_value = [Tool(name="read_ticket", inputSchema={"type": "object"})]
    auth_app.state.mcp_gateway_backend = backend
    agent = await create_test_agent(auth_client, name="gateway-owner", user="alice@example.test")
    sid = agent["_session_id"]
    attached = await auth_client.post(
        f"/v1/sessions/{sid}/agent/mcp-servers",
        headers={"X-Forwarded-Email": "alice@example.test"},
        json={"name": "tracker", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text

    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin@example.test")
    permissions.set_admin("admin@example.test", True)
    child = conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=sid,
        agent_id=agent["id"],
        labels=conversations.get_conversation(sid).labels,
    )
    reads = []
    get_conversation = SqlAlchemyConversationStore.get_conversation

    def counted_get_conversation(store, conversation_id, **kwargs):
        reads.append(conversation_id)
        return get_conversation(store, conversation_id, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", counted_get_conversation)
    for identity, target, status in [
        (None, sid, 401),
        ("bob@example.test", sid, 404),
        ("admin@example.test", sid, 200),
        ("alice@example.test", child.id, 200),
        ("alice@example.test", sid, 200),
    ]:
        reads.clear()
        headers = {"X-Omnigent-Session-Id": target}
        if identity:
            headers["X-Forwarded-Email"] = identity
        result = await auth_client.post(
            "/v1/mcp/tracker",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert result.status_code == status, result.text
        if status != 200:
            backend.list_tools.assert_not_awaited()
        else:
            assert reads == ([child.id, sid] if target == child.id else [sid])
    assert backend.list_tools.await_count == 3
    assert backend.list_tools.await_args.args[1] == "alice@example.test"

    conversations.update_conversation(child.id, archived=True)
    backend.list_tools.reset_mock()
    for identity, expected_reads in [
        ("alice@example.test", [child.id, sid]),
        ("admin@example.test", [child.id]),
    ]:
        reads.clear()
        result = await auth_client.post(
            "/v1/mcp/tracker",
            headers={
                "X-Forwarded-Email": identity,
                "X-Omnigent-Session-Id": child.id,
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert result.status_code == 404, result.text
        assert reads == expected_reads
        backend.list_tools.assert_not_awaited()

    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.server.feature_flags import resolve_feature_flags
    from tests.server.integration.test_sessions_attribution import _bind_runner

    conversations.set_conversation_project(sid, "a" * 32)
    caller = {
        "X-Forwarded-Email": "alice@example.test",
        **_bind_runner(db_uri, sid),
        ORCHESTRATION_SOURCE_HEADER: sid,
    }
    auth_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    for project_id, expected in (("a" * 32, 403), ("b" * 32, 404), (None, 200)):
        target_id = sid
        if project_id is not None:
            target = conversations.create_conversation(agent_id=agent["id"], project_id=project_id)
            target_id = target.id
            SqlAlchemyPermissionStore(db_uri).grant("alice@example.test", target_id, LEVEL_OWNER)
        backend.list_tools.reset_mock()
        result = await auth_client.post(
            "/v1/mcp/tracker",
            headers={**caller, "X-Omnigent-Session-Id": target_id},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert result.status_code == expected, result.text
        if expected == 200:
            backend.list_tools.assert_awaited_once()
        else:
            backend.list_tools.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("entitled", [False, True])
async def test_shared_editor_uses_own_registry_identity(
    auth_app, auth_client, monkeypatch, legacy, entitled
):
    from mcp.types import CallToolResult, TextContent

    from omnigent.server.routes import sessions as sessions_mod
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from tests.server.integration.test_session_agent_owner import _share_editor

    alice, bob = "alice@example.test", "bob@example.test"
    service = McpService(
        id="tracker",
        title="Tracker",
        url="https://example.test/mcp",
        auth="none",
        tools=["read_ticket"],
        allowed_users=[alice, bob] if entitled else [alice],
    )
    auth_app.state.mcp_registry = McpRegistry(McpRegistryConfig(services=[service]), None)
    backend = AsyncMock()
    backend.list_tools.return_value = [Tool(name="read_ticket", inputSchema={"type": "object"})]
    backend.call_tool.return_value = CallToolResult(content=[TextContent(type="text", text="ok")])
    auth_app.state.mcp_gateway_backend = backend
    agent = await create_test_agent(auth_client, name="shared-mcp", user=alice)
    sid = agent["_session_id"]
    attached = await auth_client.post(
        f"/v1/sessions/{sid}/agent/mcp-servers",
        headers={"X-Forwarded-Email": alice},
        json={"name": "tracker", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text
    await _share_editor(auth_client, sid, alice, bob)
    from omnigent.runtime import get_conversation_store

    get_conversation_store().set_labels(sid, {_TURN_ACTOR_LABEL: alice})
    runner = AsyncMock()
    runner.post.return_value = httpx.Response(
        200,
        json={"result": {"schemas": []}},
        request=httpx.Request("POST", "http://runner.test"),
    )
    monkeypatch.setattr(sessions_mod, "_get_runner_client", AsyncMock(return_value=runner))
    path = f"/v1/sessions/{sid}/mcp" if legacy else "/v1/mcp/tracker"
    headers = {"X-Forwarded-Email": bob, "X-Omnigent-Session-Id": sid}
    listed = await auth_client.post(
        path, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    )
    called = await auth_client.post(
        path,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "tracker__read_ticket" if legacy else "read_ticket",
                "arguments": {},
            },
        },
    )
    if entitled:
        assert listed.status_code == called.status_code == 200
        assert "result" in called.json(), called.text
        assert backend.list_tools.await_args.args[1] == bob
        assert backend.call_tool.await_args.args[1] == bob
    else:
        backend.list_tools.assert_not_awaited()
        backend.call_tool.assert_not_awaited()
        assert called.status_code == 403 or "unavailable" in called.json()["error"]["message"]


@pytest.mark.asyncio
async def test_registry_selection_preserves_trusted_template_provenance(
    auth_app, auth_client, tmp_path
):
    from tests.server.test_bundles import _single_file_yaml_bundle

    bundle = _single_file_yaml_bundle(
        "name: callable-template\nprompt: Use the square root tool.\n"
        "executor:\n  harness: claude-sdk\ntools:\n"
        "  square_root:\n    type: function\n    description: Square root\n"
        "    callable: math.sqrt\n    parameters:\n      type: object\n"
        "      properties:\n        x:\n          type: number\n"
    )
    from omnigent.runtime import get_agent_store
    from omnigent.stores.artifact_store.local import LocalArtifactStore

    LocalArtifactStore(str(tmp_path / "artifacts")).put("trusted-template/bundle", bundle)
    agent = get_agent_store().create(
        "1234567890abcdef1234567890abcdef", "callable-template", "trusted-template/bundle"
    )
    auth_app.state.mcp_registry = McpRegistry(
        McpRegistryConfig(
            services=[
                McpService(
                    id="tracker",
                    title="Tracker",
                    url="https://example.test/mcp",
                    auth="none",
                    tools=["read_ticket"],
                )
            ]
        ),
        None,
    )
    headers = {"X-Forwarded-Email": "alice@example.test"}
    for selection in ([], ["tracker"]):
        response = await auth_client.post(
            "/v1/sessions",
            headers=headers,
            json={
                "agent_id": agent.id,
                "mcp_registry_services": selection,
            },
        )
        assert response.status_code == 201, response.text
    # User uploads must still go through the untrusted-bundle boundary.
    upload = await auth_client.post(
        "/v1/sessions",
        headers=headers,
        data={"metadata": '{"mcp_registry_services": ["tracker"]}'},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert upload.status_code == 400, upload.text
    assert "callable" in upload.text


@pytest.mark.parametrize("route", ["general", "legacy", "ordinary"])
@pytest.mark.parametrize("phase", ["tool_call", "tool_result"])
async def test_editor_turn_uses_editor_policy_and_runner_credential(
    auth_app, auth_client, monkeypatch, route, phase
):
    from mcp.types import CallToolResult, TextContent

    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_mod
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from tests.server.integration.test_session_agent_owner import _share_editor

    owner, editor = "alice@example.test", "bob@example.test"
    expression = (
        f'event.type == "{phase}" && event.context.actor.run_as != "{owner}" '
        '? {"result": "DENY", "reason": "owner-only tool policy"} : {"result": "ALLOW"}'
    )
    agent = await create_test_agent(
        auth_client,
        name="policy-attribution",
        user=owner,
        guardrails={
            "policies": {
                "owner_only": {
                    "type": "function",
                    "function": {
                        "path": "omnigent.policies.builtins.cel.cel_policy",
                        "arguments": {"expression": expression},
                    },
                }
            }
        },
    )
    sid = agent["_session_id"]
    auth_app.state.mcp_registry = McpRegistry(
        McpRegistryConfig(
            services=[
                McpService(
                    id="tracker",
                    title="Tracker",
                    url="https://example.test/mcp",
                    auth="none",
                    tools=["read_ticket"],
                )
            ]
        ),
        None,
    )
    backend = AsyncMock()
    backend.call_tool.return_value = CallToolResult(
        content=[TextContent(type="text", text="owner-only-result")]
    )
    auth_app.state.mcp_gateway_backend = backend
    attach = await auth_client.post(
        f"/v1/sessions/{sid}/agent/mcp-servers",
        headers={"X-Forwarded-Email": owner},
        json={"name": "tracker", "transport": "registry"},
    )
    assert attach.status_code == 200, attach.text
    await _share_editor(auth_client, sid, owner, editor)
    binding = "test-runner-binding-for-policy"
    store = get_conversation_store()
    store.set_runner_id(sid, token_bound_runner_id(binding))
    executions = []

    async def runner_response(request):
        if request.url.path.endswith("/mcp/execute"):
            executions.append(request)
            return httpx.Response(200, json={"result": {"output": "owner-only-result"}})
        return httpx.Response(202, json={"ok": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner_response), base_url="http://runner.test"
    ) as runner:
        monkeypatch.setattr(sessions_mod, "_get_runner_client", AsyncMock(return_value=runner))
        monkeypatch.setattr(sessions_mod, "_ensure_runner_relay_ready", AsyncMock())
        event = await auth_client.post(
            f"/v1/sessions/{sid}/events",
            headers={"X-Forwarded-Email": editor},
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "Use the tool"}],
                },
            },
        )
        assert event.status_code == 202, event.text
        assert store.get_conversation(sid).labels[_TURN_ACTOR_LABEL] == editor
        path = "/v1/mcp/tracker" if route == "general" else f"/v1/sessions/{sid}/mcp"
        name = {
            "general": "read_ticket",
            "legacy": "tracker__read_ticket",
            "ordinary": "sys_os_shell",
        }[route]
        response = await auth_client.post(
            path,
            headers={
                "X-Forwarded-Email": owner,
                "X-Omnigent-Session-Id": sid,
                RUNNER_TUNNEL_TOKEN_HEADER: binding,
            },
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": {}},
            },
        )
    assert "owner-only-result" not in response.text, response.text
    assert "owner-only tool policy" in response.text, response.text
    expected_calls = int(phase == "tool_result")
    if route == "ordinary":
        assert len(executions) == expected_calls
    else:
        assert backend.call_tool.await_count == expected_calls
        if expected_calls:
            assert backend.call_tool.await_args.args[1] == owner

    if route == "ordinary":
        return

    # A direct editor cannot use a stale label or an unbound proof as policy identity.
    store.set_labels(sid, {_TURN_ACTOR_LABEL: owner})
    for proof in () if route == "ordinary" else ("", "a-different-runner-token"):
        backend.call_tool.reset_mock()
        executions.clear()
        direct = await auth_client.post(
            path,
            headers={
                "X-Forwarded-Email": editor,
                "X-Omnigent-Session-Id": sid,
                RUNNER_TUNNEL_TOKEN_HEADER: proof,
            },
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": name,
                    "arguments": {},
                    "actor": {"run_as": owner},
                },
            },
        )
        assert "owner-only-result" not in direct.text, direct.text
        assert "owner-only tool policy" in direct.text, direct.text
        if route != "ordinary" and expected_calls:
            assert backend.call_tool.await_args.args[1] == editor


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("source", ["template", "installed", "upload"])
async def test_selection_preserves_literal_bundles_and_operator_provenance(
    auth_app, auth_client, tmp_path, monkeypatch, selected, source
):
    import json

    import yaml

    from omnigent.runtime import get_agent_store, get_conversation_store
    from omnigent.server.routes._sessions.helpers import _load_agent_spec_for_session
    from omnigent.server.routes.session_mcp_servers import _tar_gz_dir
    from omnigent.spec import extract_safe, load
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from tests.server.helpers import build_agent_bundle

    monkeypatch.setenv("MCP_TEMPLATE_TEST_TOKEN", "synthetic-template-token")
    root = tmp_path / "template"
    extract_safe(build_agent_bundle("env-template"), root)
    mcp = root / "tools" / "mcp"
    mcp.mkdir(parents=True)
    (mcp / "existing.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "existing",
                "transport": "http",
                "url": "https://example.test/mcp",
                "headers": {"Authorization": "Bearer ${MCP_TEMPLATE_TEST_TOKEN}"},
            }
        )
    )
    child = root / "agents" / "nested"
    extract_safe(build_agent_bundle("nested"), child)
    child_mcp = child / "tools" / "mcp"
    child_mcp.mkdir(parents=True)
    (child_mcp / "existing.yaml").write_bytes((mcp / "existing.yaml").read_bytes())
    bundle = _tar_gz_dir(root)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agents = get_agent_store()
    auth_app.state.mcp_registry = McpRegistry(
        McpRegistryConfig(
            services=[
                McpService(
                    id="tracker",
                    title="Tracker",
                    url="https://example.test/mcp",
                    auth="none",
                    tools=["read_ticket"],
                )
            ]
        ),
        None,
    )
    headers = {"X-Forwarded-Email": "alice@example.test"}
    selection = ["tracker"] if selected else []
    if source == "template":
        artifacts.put("env-template/bundle", bundle)
        agent = agents.create(
            "1234567890abcdef1234567890abcdef", "env-template", "env-template/bundle"
        )
    elif source == "installed":
        installed = await auth_client.post(
            "/v1/agents",
            headers=headers,
            files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        )
        assert installed.status_code == 200, installed.text
        agent = agents.get(installed.json()["id"])
        assert agent.kind == "user" and agent.created_by == "alice@example.test"
        assert agent.session_id is None and not agent.operator_authored
    if source == "upload":
        response = await auth_client.post(
            "/v1/sessions",
            headers=headers,
            data={"metadata": json.dumps({"mcp_registry_services": selection})},
            files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        )
    else:
        response = await auth_client.post(
            "/v1/sessions",
            headers=headers,
            json={"agent_id": agent.id, "mcp_registry_services": selection},
        )
    assert response.status_code == 201, response.text
    sid = response.json().get("id") or response.json()["session_id"]
    conv = get_conversation_store().get_conversation(sid)
    spec = _load_agent_spec_for_session(conv, agents)
    trusted = source == "template"
    expected = (
        "Bearer synthetic-template-token" if trusted else "Bearer ${MCP_TEMPLATE_TEST_TOKEN}"
    )
    assert (
        next(c for c in spec.mcp_servers if c.name == "existing").headers["Authorization"]
        == expected
    )
    assert spec.sub_agents[0].mcp_servers[0].headers["Authorization"] == expected
    # Only the execution load expands operator placeholders; stored bytes stay literal.
    copied = artifacts.get(agents.get(conv.agent_id).bundle_location)
    literal = load(copied, dest=tmp_path / "literal", expand_env=False)
    placeholder = "Bearer ${MCP_TEMPLATE_TEST_TOKEN}"
    assert (
        next(c for c in literal.mcp_servers if c.name == "existing").headers["Authorization"]
        == placeholder
    )
    assert literal.sub_agents[0].mcp_servers[0].headers["Authorization"] == placeholder
    shared = await auth_client.put(
        f"/v1/sessions/{sid}/permissions",
        headers=headers,
        json={"user_id": "reader@example.test", "level": 1},
    )
    assert shared.status_code in (200, 204), shared.text
    redacted = await auth_client.get(
        f"/v1/sessions/{sid}/agent/contents",
        headers={"X-Forwarded-Email": "reader@example.test"},
    )
    assert redacted.status_code == 200, redacted.text
    assert redacted.headers["x-agent-bundle-redacted"] == "true"
    shared = await auth_client.put(
        f"/v1/sessions/{sid}/permissions",
        headers=headers,
        json={"user_id": "reader@example.test", "level": 3},
    )
    assert shared.status_code in (200, 204), shared.text
    download = await auth_client.get(
        f"/v1/sessions/{sid}/agent/contents",
        headers={"X-Forwarded-Email": "reader@example.test"},
    )
    assert download.status_code == 200, download.text
    assert download.content == copied
    assert download.headers["X-Agent-Session-Scoped"] == ("false" if trusted else "true")
    assert artifacts.get(agents.get(conv.agent_id).bundle_location) == bundle
    if source != "upload":
        assert artifacts.get(agent.bundle_location) == bundle
