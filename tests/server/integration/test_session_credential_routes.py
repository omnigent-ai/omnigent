"""Routes that act as a session refuse another session on the same runner.

Otto and a worker session share one runner, so the runner's token speaks for both. The
worker's agent holds that token and tries to act as Otto; Otto's own harness presents Otto's
credential. The six routes Pi's extension calls take the credential in place of the token;
nothing else changes on them.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.automations_availability import MCP_PIN_HEADER
from omnigent.db.db_models import current_workspace_id
from omnigent.mcp_selection import MCP_SELECTION_HEADER
from omnigent.runner.identity import (
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
    SESSION_CREDENTIALS_CAPABILITY_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.session_credentials import (
    derive_session_credential,
    session_credential_secret,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.assistant_mail_store import AssistantMailStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.integration.test_assistant_diversion import (
    _AGENT_WRITES,
    _INJECTED,
    _Assistants,
    _texts,
)
from tests.server.integration.test_assistant_diversion import (
    orchestration_environment as orchestration_environment,
)
from tests.server.integration.test_managed_startup_inputs import (
    startup_permissions as startup_permissions,
)
from tests.server.integration.test_sessions_permissions import _create_session_as

_TOKEN = "shared-runner-token"


@pytest.fixture
def auth_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    startup_permissions: SqlAlchemyPermissionStore,
) -> FastAPI:
    """The 0.6 diversion app, with memory on so a launch's memory read is real."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=startup_permissions,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        assistant_mail_store=AssistantMailStore(db_uri),
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        memory_store=SqlAlchemyMemoryStore(db_uri),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "assistant,memory"}),
    )


_BRIDGE_ID = "omnigent.claude_native.bridge_id"


def _credential(conversations: SqlAlchemyConversationStore, session_id: str) -> str:
    state = conversations.session_credential_state(session_id)
    assert state is not None and state.runner_id is not None
    return derive_session_credential(
        session_credential_secret(),
        workspace_id=current_workspace_id(),
        session_id=session_id,
        runner_id=state.runner_id,
        epoch=state.epoch,
    )


@pytest.fixture
async def shared(
    auth_client: Any,
    auth_app: FastAPI,
    db_uri: str,
) -> SimpleNamespace:
    """Alice's Otto and a worker session on one runner; Otto needs its credential."""
    otto = (await _create_session_as(auth_client, "", "alice", title="Otto"))["id"]
    worker = (await _create_session_as(auth_client, "", "alice", title="worker"))["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    for session in (otto, worker):
        assert conversations.set_runner_id(session, token_bound_runner_id(_TOKEN))
    conversations.mark_requires_session_credential(otto)
    auth_client.headers.update({"X-Forwarded-Email": "alice"})
    auth_app.state.assistant_sessions = _Assistants("alice", otto)
    return SimpleNamespace(
        otto=otto,
        worker=worker,
        credentials={
            "otto": _credential(conversations, otto),
            "worker": _credential(conversations, worker),
        },
    )


def _headers(shared: SimpleNamespace, *, token: bool, credential: str | None) -> dict[str, str]:
    headers = {RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN} if token else {}
    if credential is not None:
        headers[SESSION_CREDENTIAL_HEADER] = shared.credentials[credential]
    return headers


_ATTEMPTS = {
    "token only": {"token": True, "credential": None},
    "token and the worker's credential": {"token": True, "credential": "worker"},
    "token and Otto's credential": {"token": True, "credential": "otto"},
    "Otto's credential only": {"token": False, "credential": "otto"},
}
_ALLOWED = {"token and Otto's credential", "Otto's credential only"}


@pytest.mark.parametrize("attempt", list(_ATTEMPTS))
async def test_only_ottos_own_runner_writes_its_transcript(
    auth_client: Any, db_uri: str, shared: SimpleNamespace, attempt: str
) -> None:
    response = await auth_client.post(
        f"/v1/sessions/{shared.otto}/events",
        headers=_headers(shared, **_ATTEMPTS[attempt]),
        json=_AGENT_WRITES["external_assistant_message"],
    )

    if attempt in _ALLOWED:
        assert response.status_code == 202, response.text
        assert _INJECTED in _texts(db_uri, shared.otto)
    else:
        assert response.status_code == 403, response.text
        assert _INJECTED not in _texts(db_uri, shared.otto)


_SESSION_ROUTES = {
    "mcp": ("/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
    "policy evaluate": (
        "/policies/evaluate",
        {"event": {"type": "PHASE_TOOL_RESULT", "data": {"tool_name": "Read"}}},
    ),
    "route-turn": ("/hooks/route-turn", {"harness": "claude", "prompt": "hello"}),
    "extension-ui": ("/hooks/pi-extension-ui", {"method": "notify", "message": "hi"}),
}


@pytest.mark.parametrize("route", list(_SESSION_ROUTES))
async def test_a_route_acting_as_otto_refuses_another_sessions_credential(
    auth_client: Any, shared: SimpleNamespace, route: str
) -> None:
    path, body = _SESSION_ROUTES[route]

    refused = await auth_client.post(
        f"/v1/sessions/{shared.otto}{path}",
        headers=_headers(shared, token=True, credential="worker"),
        json=body,
    )
    missing = await auth_client.post(
        f"/v1/sessions/{shared.otto}{path}",
        headers=_headers(shared, token=True, credential=None),
        json=body,
    )
    own = await auth_client.post(
        f"/v1/sessions/{shared.otto}{path}",
        headers=_headers(shared, token=True, credential="otto"),
        json=body,
    )

    assert refused.status_code == 403, refused.text
    assert missing.status_code == 403, missing.text
    assert "credential" in refused.text
    assert own.status_code != 403 or "credential" not in own.text, own.text


@pytest.mark.parametrize("route", ["mcp", "policy evaluate"])
async def test_a_runners_session_credential_survives_a_server_restart(
    auth_client: Any, shared: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """A runner that outlives a server restart keeps the credential it was sent.

    An idle session's re-initialization waits for its next use, so nothing would bring the
    runner a new credential; the key stays the same instead, and its calls keep working.
    """
    from omnigent.server import session_credentials

    path, body = _SESSION_ROUTES[route]
    url = f"/v1/sessions/{shared.otto}{path}"
    headers = _headers(shared, token=True, credential="otto")
    before = await auth_client.post(url, headers=headers, json=body)

    monkeypatch.setattr(session_credentials, "_process_secret", None)  # a server restart
    after = await auth_client.post(url, headers=headers, json=body)
    stranger = await auth_client.post(
        url, headers=_headers(shared, token=True, credential="worker"), json=body
    )

    assert before.status_code != 403, before.text
    assert after.status_code == before.status_code, after.text
    # The credential is still the session's own: another session's stays refused.
    assert stranger.status_code == 403, stranger.text


@pytest.mark.parametrize("attempt", list(_ATTEMPTS))
async def test_only_ottos_runner_writes_its_runner_owned_labels(
    auth_client: Any, shared: SimpleNamespace, attempt: str
) -> None:
    response = await auth_client.patch(
        f"/v1/sessions/{shared.otto}",
        headers=_headers(shared, **_ATTEMPTS[attempt]),
        json={"labels": {_BRIDGE_ID: "bridge-1"}},
    )

    assert response.status_code == (200 if attempt in _ALLOWED else 403), response.text


async def test_a_credential_adds_nothing_to_a_reserved_label_write(
    auth_client: Any, shared: SimpleNamespace
) -> None:
    body = {"labels": {"omnigent.assistant": "1"}}
    path = f"/v1/sessions/{shared.otto}"

    with_token = await auth_client.patch(
        path, headers=_headers(shared, token=True, credential=None), json=body
    )
    with_credential = await auth_client.patch(
        path, headers=_headers(shared, token=False, credential="otto"), json=body
    )

    assert with_token.status_code >= 400
    assert (with_credential.status_code, with_credential.json()) == (
        with_token.status_code,
        with_token.json(),
    )


async def test_an_older_runner_cannot_load_a_session_that_needs_a_credential(
    auth_client: Any, shared: SimpleNamespace
) -> None:
    fetch = {MCP_SELECTION_HEADER: "1", MCP_PIN_HEADER: "1", RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}

    older = await auth_client.get(f"/v1/sessions/{shared.otto}/agent/contents", headers=fetch)
    current = await auth_client.get(
        f"/v1/sessions/{shared.otto}/agent/contents",
        headers={**fetch, SESSION_CREDENTIALS_CAPABILITY_HEADER: "1"},
    )
    # An ordinary session on the same runner, never marked, still loads on the older runner.
    ordinary = await auth_client.get(f"/v1/sessions/{shared.worker}/agent/contents", headers=fetch)

    assert older.status_code == 409, older.text
    assert "prove which session" in older.text
    assert current.status_code == 200, current.text
    assert ordinary.status_code == 200, ordinary.text


@pytest.fixture
def runner_server_client(auth_app: FastAPI) -> Any:
    """The runner's own client for this server: its token, and the credential hook."""
    from omnigent.cli_auth import open_server_client

    return open_server_client(
        "http://server.example.com",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN, "X-Forwarded-Email": "alice"},
        transport=httpx.ASGITransport(app=auth_app),
    )


async def test_a_launch_during_init_reads_memory_and_writes_its_bridge_id(
    db_uri: str, shared: SimpleNamespace, runner_server_client: Any
) -> None:
    """The memory-guidance race: a native launch inside session-init, on a marked session.

    The runner acts for the session it's initializing, so its launch-time calls carry the
    session's credential. Outside that, the same calls are refused.
    """
    from omnigent.runner.memory_guidance import memory_startup_guidance
    from omnigent.runner.session_credentials import (
        acting_for_session,
        forget_session_credential,
        remember_session_credential,
    )
    from omnigent.spec import AgentSpec
    from omnigent.spec.types import ToolGroupsConfig

    SqlAlchemyConversationStore(db_uri).mark_requires_session_credential(shared.worker)
    remember_session_credential(shared.worker, shared.credentials["worker"])
    spec = AgentSpec(spec_version=1, name="worker", tool_groups=ToolGroupsConfig(memory=True))
    bridge = {"labels": {_BRIDGE_ID: "bridge-rekeyed"}}

    async def launch() -> tuple[str | None, int]:
        guidance = await memory_startup_guidance(runner_server_client, shared.worker, spec)
        patched = await runner_server_client.patch(f"/v1/sessions/{shared.worker}", json=bridge)
        return guidance, patched.status_code

    try:
        async with runner_server_client:
            outside = await launch()
            with acting_for_session(shared.worker):
                during_init = await launch()
    finally:
        forget_session_credential(shared.worker)

    assert outside == (None, 403)
    guidance, status = during_init
    assert guidance, "a launch during init lost its memory guidance"
    assert status == 200


_TOOL_CALL = {"event": {"type": "PHASE_TOOL_CALL", "data": {"name": "echo", "arguments": {}}}}


async def test_a_markerless_hook_keeps_working_across_a_restart_and_a_rebind(
    auth_client: Any,
    db_uri: str,
    shared: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude, Codex, Kimi and OpenCode hooks send the person's headers and no runner marker.

    They hold no credential, so nothing in them goes stale. Pi's extension does send a
    marker, and its copy must follow the runner's: an old one is refused.
    """
    from omnigent.server import session_credentials

    conversations = SqlAlchemyConversationStore(db_uri)
    path = f"/v1/sessions/{shared.otto}/policies/evaluate"
    before_restart = shared.credentials["otto"]

    async def hook_status() -> int:
        return (await auth_client.post(path, json=_TOOL_CALL)).status_code

    assert await hook_status() == 200
    monkeypatch.setattr(session_credentials, "_process_secret", None)  # a server restart
    assert await hook_status() == 200
    conversations.replace_runner_id(shared.otto, token_bound_runner_id("another-runner-token"))
    conversations.replace_runner_id(shared.otto, token_bound_runner_id(_TOKEN))  # a rebind
    assert await hook_status() == 200

    stale = await auth_client.post(
        path,
        headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN, SESSION_CREDENTIAL_HEADER: before_restart},
        json=_TOOL_CALL,
    )
    current = await auth_client.post(
        path,
        headers={
            RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN,
            SESSION_CREDENTIAL_HEADER: _credential(conversations, shared.otto),
        },
        json=_TOOL_CALL,
    )
    assert stale.status_code == 403
    assert current.status_code == 200, current.text


class _RunnerServerTransport(httpx.AsyncBaseTransport):
    """The runner's view of the server: Otto's checked routes are real, the rest stubbed.

    The relay's tool call and hook evaluation reach the server that checks Otto's
    credential; the launch's other reads get the stub answers the comment-relay tests use.
    """

    def __init__(self, app: FastAPI, checked: set[str]) -> None:
        self._server = httpx.ASGITransport(app=app)
        self._checked = checked
        self.statuses: list[tuple[str, int]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path in self._checked:
            response = await self._server.handle_async_request(request)
            self.statuses.append((request.url.path.rsplit("/", 1)[-1], response.status_code))
            return response
        if request.method == "GET":
            return httpx.Response(200, json={"labels": {}}, request=request)
        text = '{"items": []}'
        result = {"content": [{"type": "text", "text": text}], "isError": False}
        return httpx.Response(200, json={"result": result}, request=request)


async def test_a_claude_relay_call_from_its_own_thread_acts_for_its_session(
    auth_app: FastAPI,
    shared: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude Code reaches the runner's tool relay, which serves each call on its own thread.

    That thread carries no session, so the relay sets Otto's again for the tool call and
    the hook evaluation; the server, which requires Otto's credential, accepts both.
    """
    from omnigent.cli_auth import open_server_client
    from omnigent.harnesses.claude_native import bridge
    from omnigent.runner import create_runner_app
    from omnigent.runner.session_credentials import (
        forget_session_credential,
        remember_session_credential,
    )
    from tests.runner.test_comment_relay import _StubResourceRegistry

    otto = shared.otto
    transport = _RunnerServerTransport(
        auth_app, {f"/v1/sessions/{otto}/mcp", f"/v1/sessions/{otto}/policies/evaluate"}
    )
    server_client = open_server_client(
        "http://server.example.com",
        headers={RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN, "X-Forwarded-Email": "alice"},
        transport=transport,
    )
    executors: list[Any] = []
    start_relay = bridge.start_tool_relay

    def capture_executor(**kwargs: Any) -> Any:
        executors.append(kwargs["tool_executor"])
        return start_relay(**kwargs)

    monkeypatch.setattr(bridge, "start_tool_relay", capture_executor)
    monkeypatch.setattr(bridge, "post_tools_changed", lambda *args, **kwargs: None)
    bridge_dir = bridge.bridge_dir_for_bridge_id(otto)
    bridge.prepare_bridge_dir(otto, workspace=tmp_path)
    remember_session_credential(otto, shared.credentials["otto"])
    hook_event = {
        "hook_event_name": "PreToolUse",
        "session_id": "claude-session",
        "tool_name": "Read",
        "tool_input": {"file_path": str(tmp_path / "notes.txt")},
    }
    try:
        runner_app = create_runner_app(
            resource_registry=_StubResourceRegistry(tmp_path), server_client=server_client
        )
        runner = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
        )
        async with runner, server_client:
            launched = await runner.post(
                f"/v1/sessions/{otto}/resources/terminals",
                json={"terminal": "claude", "session_key": "main", "bridge_inject_dir": True},
            )
            assert launched.status_code == 200, launched.text
            (executor,) = executors
            loop = asyncio.get_running_loop()
            tool_result: list[Any] = []
            thread = threading.Thread(
                target=lambda: tool_result.append(
                    bridge._run_relay_tool(executor, loop, "list_comments", {})
                )
            )
            thread.start()
            while thread.is_alive():
                await asyncio.sleep(0.02)
            relay = json.loads((bridge_dir / "tool_relay.json").read_text())
            hook = await asyncio.to_thread(
                httpx.post,
                f"{relay['url']}/hook/claude/evaluate-policy",
                headers={"Authorization": f"Bearer {relay['token']}"},
                json=hook_event,
                timeout=30.0,
            )
    finally:
        forget_session_credential(otto)
        shutil.rmtree(bridge_dir, ignore_errors=True)

    assert ("mcp", 200) in transport.statuses, transport.statuses
    assert ("evaluate", 200) in transport.statuses, transport.statuses
    assert not any(status == 403 for _, status in transport.statuses), transport.statuses
    assert "credential" not in json.dumps(tool_result), tool_result
    assert hook.status_code == 200, hook.text
