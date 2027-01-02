"""Session metadata and native launch must not wait for display usage."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.runner.native.orchestration import (
    _codex_native_launch_config,
    _load_legacy_claude_launch_metadata,
    _pi_native_launch_config,
)
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.budgets import budget

_OWNER = "owner@example.com"
_READER = "reader@example.com"
_USAGE_SNAPSHOT_PARAMS = {
    "include_usage": "true",
    "include_items": "false",
    "include_liveness": "false",
    "refresh_state": "false",
}


@dataclass
class _UsageApp:
    app: FastAPI
    conversations: SqlAlchemyConversationStore
    permissions: SqlAlchemyPermissionStore
    parent_id: str
    child_id: str
    workspace: Path


def _make_app(
    conversations: SqlAlchemyConversationStore,
    agents: SqlAlchemyAgentStore,
    permissions: SqlAlchemyPermissionStore | None,
) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(
        create_sessions_router(
            conversation_store=conversations,
            agent_store=agents,
            permission_store=permissions,
            auth_provider=UnifiedAuthProvider(
                source="header",
                local_single_user=permissions is None,
                header_name="X-Forwarded-Email",
                header_strip_prefix="",
            ),
        ),
        prefix="/v1",
    )
    return app


@pytest.fixture
def usage_app(db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _UsageApp:
    """A real authorized session route with a priced, partially archived tree."""
    conversations = SqlAlchemyConversationStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    agent = agents.create(
        agent_id="087b7cb7ac30abf4debfaa578d052ec6", name="usage-agent", bundle_location="unused"
    )
    parent = conversations.create_conversation(agent_id=agent.id, workspace=str(tmp_path))
    child = conversations.create_conversation(
        agent_id=agent.id, kind="sub_agent", parent_conversation_id=parent.id
    )
    grandchild = conversations.create_conversation(
        agent_id=agent.id, kind="sub_agent", parent_conversation_id=child.id
    )
    sibling = conversations.create_conversation(
        agent_id=agent.id, kind="sub_agent", parent_conversation_id=parent.id
    )
    for conv, model, cost in (
        (parent, "model-a", 1.0),
        (child, "model-a", 2.5),
        (grandchild, "model-b", 0.25),
        (sibling, "model-b", 4.0),
    ):
        conversations.set_session_usage(
            conv.id,
            {
                "total_cost_usd": cost,
                "by_model": {model: {"input_tokens": 10, "total_cost_usd": cost}},
            },
        )
    conversations.update_conversation(grandchild.id, archived=True)
    permissions.ensure_user(_OWNER)
    permissions.grant(_OWNER, parent.id, LEVEL_OWNER)
    monkeypatch.setattr("omnigent.runtime.get_runner_client", lambda: None)
    monkeypatch.setattr("omnigent.runtime.get_runner_router", lambda: None)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://test")
    app = _make_app(conversations, agents, permissions)
    return _UsageApp(app, conversations, permissions, parent.id, child.id, tmp_path)


@pytest.fixture
async def usage_client(usage_app: _UsageApp) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=usage_app.app, raise_app_exceptions=False),
        base_url="http://test",
        headers={"X-Forwarded-Email": _OWNER},
    ) as client:
        yield client


@pytest.mark.parametrize("method", ["GET", "PATCH"])
async def test_snapshot_can_skip_usage_without_exposing_parent_only_cost(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    """Opting out never calls the loader or substitutes the parent's $1 spend."""
    load_usage = Mock(side_effect=AssertionError("metadata must not load usage"))
    monkeypatch.setattr(orchestration, "load_session_usage", load_usage)
    monkeypatch.setattr(
        usage_app.conversations,
        "list_conversations",
        Mock(side_effect=AssertionError("metadata must not enumerate the usage tree")),
    )
    response = await usage_client.request(
        method,
        f"/v1/sessions/{usage_app.parent_id}",
        params={"include_items": "false", "include_liveness": "false", "include_usage": "false"},
        json={"external_session_id": "thread-resumed"} if method == "PATCH" else None,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == usage_app.parent_id
    assert body["workspace"] == str(usage_app.workspace)
    assert body["usage_included"] is False
    assert body["total_cost_usd"] is None
    assert body["usage_by_model"] is None
    if method == "PATCH":
        assert body["external_session_id"] == "thread-resumed"
        stored = usage_app.conversations.get_conversation(usage_app.parent_id)
        assert stored is not None and stored.external_session_id == "thread-resumed"
    load_usage.assert_not_called()


@pytest.mark.parametrize("complete", [True, False, None])
async def test_pi_launch_restores_only_own_usage_without_loading_display_usage(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    complete: bool | None,
) -> None:
    """Real HTTP snapshot and runner decoding exclude the parent's children."""
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda *_args, **_kwargs: "pi-native")
    monkeypatch.setattr(
        orchestration,
        "load_session_usage",
        Mock(side_effect=AssertionError("native launch must not aggregate the tree")),
    )
    usage_app.conversations.set_session_usage(
        usage_app.parent_id,
        {
            "input_tokens": 100,
            "output_tokens": 20,
            "cache_read_input_tokens": 30,
            "total_cost_usd": 0.25,
            "native_cost_complete": complete,
        },
    )
    usage_app.conversations.set_session_usage(
        usage_app.child_id,
        {
            "input_tokens": 9000,
            "output_tokens": 8000,
            "cache_read_input_tokens": 7000,
            "total_cost_usd": 99.5,
        },
    )
    launch = await _pi_native_launch_config(
        session_id=usage_app.parent_id, server_client=usage_client
    )
    expected = {
        "cumulative_input_tokens": 130,
        "cumulative_output_tokens": 20,
        "cumulative_cache_read_input_tokens": 30,
    }

    if complete is True:
        expected["cumulative_cost_usd"] = 0.25
    assert launch.native_usage_baseline == expected


async def test_claude_launch_restores_only_own_cost_without_loading_display_usage(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cold resume seeds Claude with the parent's own cost, not its tree's.

    Claude-native stores Claude Code's own billing total, so the cost needs no
    completeness flag. A child's spend is already counted under the child.
    """
    monkeypatch.setattr(
        orchestration, "_resolve_harness", lambda *_args, **_kwargs: "claude-native"
    )
    monkeypatch.setattr(
        orchestration,
        "load_session_usage",
        Mock(side_effect=AssertionError("native launch must not aggregate the tree")),
    )
    usage_app.conversations.set_session_usage(usage_app.parent_id, {"total_cost_usd": 0.25})
    usage_app.conversations.set_session_usage(usage_app.child_id, {"total_cost_usd": 99.5})

    metadata = await _load_legacy_claude_launch_metadata(usage_client, usage_app.parent_id)

    assert metadata.resume_cost_usd == 0.25


@pytest.mark.parametrize("side_chat", [True, False], ids=["side-chat", "worker"])
async def test_codex_side_chat_restores_own_usage_without_loading_display_usage(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    side_chat: bool,
) -> None:
    load_usage = Mock(side_effect=AssertionError("side-chat recovery must not aggregate usage"))
    monkeypatch.setattr(orchestration, "load_session_usage", load_usage)
    usage_app.conversations.set_labels(
        usage_app.child_id,
        {
            "omnigent.wrapper": "codex-native-ui-subagent",
            "omnigent.codex_native.agent_nickname": "Side chat" if side_chat else "Worker",
        },
    )
    usage_app.conversations.set_session_usage(
        usage_app.child_id,
        {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 30},
    )
    response = await usage_client.get(
        f"/v1/sessions/{usage_app.child_id}",
        params={**_USAGE_SNAPSHOT_PARAMS, "include_usage": "false"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    resume_label = "omnigent.codex_native.side_chat_resume"
    assert body["labels"].get(resume_label) == ("false" if side_chat else None)
    assert resume_label not in usage_app.conversations.get_conversation(usage_app.child_id).labels
    if side_chat:
        baseline = body["native_usage_baseline"]
        assert baseline["cumulative_input_tokens"] == 130
        assert baseline["cumulative_output_tokens"] == 20
        assert baseline["cumulative_cache_read_input_tokens"] == 30
    else:
        assert body["native_usage_baseline"] is None
    assert body["usage_included"] is False
    assert body["usage_by_model"] is None
    load_usage.assert_not_called()


async def test_real_codex_launch_config_does_not_load_usage(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Legacy clients can still fetch launch fields from the authorized route."""
    load_usage = Mock(side_effect=AssertionError("Codex launch must not load usage"))
    monkeypatch.setattr(orchestration, "load_session_usage", load_usage)
    usage_app.conversations.update_conversation(
        usage_app.parent_id,
        model_override="gpt-5",
        reasoning_effort="high",
        terminal_launch_args=["--config", "approval_policy=on-request"],
    )
    usage_app.conversations.set_external_session_id(usage_app.parent_id, "thread-resumed")
    config = await _codex_native_launch_config(
        session_id=usage_app.parent_id, server_client=usage_client
    )
    assert config.workspace == usage_app.workspace
    assert config.model_override == "gpt-5"
    assert config.reasoning_effort == "high"
    assert config.terminal_launch_args == ["--config", "approval_policy=on-request"]
    assert config.external_session_id == "thread-resumed"
    load_usage.assert_not_called()


@pytest.mark.parametrize("include_usage", [None, "true"])
@pytest.mark.parametrize("method", ["GET", "PATCH"])
async def test_default_snapshot_still_includes_complete_usage(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    include_usage: str | None,
    method: str,
) -> None:
    params = {} if include_usage is None else {"include_usage": include_usage}
    response = await usage_client.request(
        method,
        f"/v1/sessions/{usage_app.parent_id}",
        params=params,
        json={"title": "Updated title"} if method == "PATCH" else None,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["usage_included"] is True
    assert body["total_cost_usd"] == 7.75
    assert body["usage_by_model"]["model-a"]["total_cost_usd"] == 3.5
    assert body["usage_by_model"]["model-b"]["total_cost_usd"] == 4.25


@pytest.mark.parametrize("node, expected_cost", [("parent_id", 7.75), ("child_id", 2.75)])
async def test_usage_snapshot_sums_only_authorized_session_subtree(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    node: str,
    expected_cost: float,
) -> None:
    """A child includes archived descendants, but not its parent or siblings."""
    session_id = getattr(usage_app, node)
    response = await usage_client.get(f"/v1/sessions/{session_id}", params=_USAGE_SNAPSHOT_PARAMS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == session_id
    assert body["usage_included"] is True
    assert body["items"] == []
    assert body["total_cost_usd"] == expected_cost
    assert (
        sum(model["total_cost_usd"] for model in body["usage_by_model"].values()) == expected_cost
    )
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize("cost", [None, 0.0])
async def test_usage_snapshot_distinguishes_unpriced_from_zero(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    cost: float | None,
) -> None:
    parent = usage_app.conversations.get_conversation(usage_app.parent_id)
    assert parent is not None
    solo = usage_app.conversations.create_conversation(agent_id=parent.agent_id)
    usage_app.permissions.grant(_OWNER, solo.id, LEVEL_OWNER)
    usage_app.conversations.set_session_usage(
        solo.id, {} if cost is None else {"total_cost_usd": cost}
    )
    response = await usage_client.get(f"/v1/sessions/{solo.id}", params=_USAGE_SNAPSHOT_PARAMS)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == solo.id
    assert body["usage_included"] is True
    assert body["total_cost_usd"] == cost
    assert body["usage_by_model"] is None


@pytest.mark.parametrize("include_usage", ["false", "true"])
async def test_usage_reads_require_session_access(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    include_usage: str,
) -> None:
    load_usage = Mock(side_effect=AssertionError("must authorize before loading usage"))
    monkeypatch.setattr(orchestration, "load_session_usage", load_usage)
    response = await usage_client.get(
        f"/v1/sessions/{usage_app.parent_id}",
        params={**_USAGE_SNAPSHOT_PARAMS, "include_usage": include_usage},
        headers={"X-Forwarded-Email": _READER},
    )
    assert response.status_code == 404, response.text
    load_usage.assert_not_called()


async def test_first_rejection_restores_only_valid_quota_on_reconnect(
    usage_app: _UsageApp, usage_client: httpx.AsyncClient
) -> None:
    session_id = usage_app.parent_id
    store = usage_app.conversations
    store.set_session_usage(session_id, {})
    limits = [{"used_percent": 100}]
    assert (
        orchestration._accumulate_session_usage(
            {"usage": {"rate_limits": limits}}, session_id, store
        )
        is None
    )
    orchestration._accumulate_session_usage(
        {"usage": {"total_tokens": 0, "rate_limits": [{"used_percent": 101}]}}, session_id, store
    )

    response = await usage_client.get(f"/v1/sessions/{session_id}", params=_USAGE_SNAPSHOT_PARAMS)
    assert response.status_code == 200, response.text
    assert response.json()["rate_limits"] == limits
    assert store.get_conversation(session_id).session_usage == {"rate_limits": limits}


@pytest.mark.parametrize("node, expected_cost", [("parent_id", 7.75), ("child_id", 2.75)])
async def test_usage_snapshot_accepts_read_only_collaborator(
    usage_app: _UsageApp, usage_client: httpx.AsyncClient, node: str, expected_cost: float
) -> None:
    session_id = getattr(usage_app, node)
    usage_app.permissions.ensure_user(_READER)
    usage_app.permissions.grant(_READER, usage_app.parent_id, LEVEL_READ)
    usage_app.permissions.grant(_READER, usage_app.child_id, LEVEL_OWNER)
    usage_app.conversations.increment_session_usage(
        session_id, {"rate_limits": [{"used_percent": 95}, {"used_percent": 50}]}
    )
    usage_app.conversations.increment_session_usage(
        session_id, {"rate_limits": [{"used_percent": 84}]}
    )
    owner = await usage_client.get(f"/v1/sessions/{session_id}", params=_USAGE_SNAPSHOT_PARAMS)
    assert owner.json()["rate_limits"] == [{"used_percent": 84}]
    response = await usage_client.get(
        f"/v1/sessions/{session_id}",
        params=_USAGE_SNAPSHOT_PARAMS,
        headers={"X-Forwarded-Email": _READER},
    )
    assert response.status_code == 200, response.text
    assert response.json()["total_cost_usd"] == expected_cost
    assert response.json().get("rate_limits") is None


@pytest.mark.parametrize(
    ("node", "expected_cost", "expected_input_tokens"),
    [("parent_id", 7.75, 40), ("child_id", 2.75, 20)],
)
async def test_session_get_info_tool_reports_the_cost_badge_totals(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    node: str,
    expected_cost: float,
    expected_input_tokens: int,
) -> None:
    """The agent tool reads the same subtree totals the session's cost badge shows."""
    from omnigent.runner.tool_dispatch import execute_tool

    session_id = getattr(usage_app, node)
    info = json.loads(
        await execute_tool(
            tool_name="sys_session_get_info",
            arguments=json.dumps({"session_id": session_id, "include_usage": True}),
            server_client=usage_client,
            conversation_id=usage_app.parent_id,
        )
    )
    badge = (
        await usage_client.get(f"/v1/sessions/{session_id}", params=_USAGE_SNAPSHOT_PARAMS)
    ).json()

    assert info["session_id"] == session_id
    assert info["usage"]["total_cost_usd"] == badge["total_cost_usd"] == expected_cost
    assert info["usage"]["by_model"] == badge["usage_by_model"]
    assert info["usage"]["input_tokens"] == expected_input_tokens
    assert info["usage"]["cost_hidden"] is False


async def test_session_get_info_tool_keeps_tokens_when_the_operator_hides_cost(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner.tool_dispatch import execute_tool

    monkeypatch.setenv("OMNIGENT_HIDE_COST", "1")
    info = json.loads(
        await execute_tool(
            tool_name="sys_session_get_info",
            arguments=json.dumps({"include_usage": True}),
            server_client=usage_client,
            conversation_id=usage_app.parent_id,
        )
    )

    assert info["usage"]["total_cost_usd"] is None
    assert info["usage"]["cost_hidden"] is True
    assert info["usage"]["input_tokens"] == 40


async def test_session_get_info_tool_reveals_no_usage_without_session_access(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runner.tool_dispatch import execute_tool

    load_usage = Mock(side_effect=AssertionError("must authorize before loading usage"))
    monkeypatch.setattr(orchestration, "load_session_usage", load_usage)
    usage_client.headers["X-Forwarded-Email"] = _READER
    info = json.loads(
        await execute_tool(
            tool_name="sys_session_get_info",
            arguments=json.dumps({"session_id": usage_app.parent_id, "include_usage": True}),
            server_client=usage_client,
            conversation_id="conv_other_user",
        )
    )

    assert info == {"error": "session_not_found", "session_id": usage_app.parent_id}
    load_usage.assert_not_called()


async def test_usage_opt_out_does_not_authorize_read_only_metadata_writes(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage_app.permissions.ensure_user(_READER)
    usage_app.permissions.grant(_READER, usage_app.parent_id, LEVEL_READ)
    load_usage = Mock(side_effect=AssertionError("must authorize before loading usage"))
    monkeypatch.setattr(orchestration, "load_session_usage", load_usage)
    response = await usage_client.patch(
        f"/v1/sessions/{usage_app.parent_id}",
        params={"include_usage": "false"},
        json={"external_session_id": "unauthorized-thread"},
        headers={"X-Forwarded-Email": _READER},
    )
    assert response.status_code == 403, response.text
    stored = usage_app.conversations.get_conversation(usage_app.parent_id)
    assert stored is not None and stored.external_session_id is None
    load_usage.assert_not_called()


@pytest.mark.parametrize("mode", ["admin", "single-user"])
async def test_usage_snapshot_reads_row_when_authorization_does_not(
    usage_app: _UsageApp,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Admin and single-user access still look up the row and reject missing ids."""
    if mode == "admin":
        usage_app.permissions.set_admin(_OWNER, True)
        app = usage_app.app
    else:
        app = _make_app(usage_app.conversations, SqlAlchemyAgentStore(db_uri), None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Forwarded-Email": _OWNER},
    ) as client:
        response = await client.get(
            f"/v1/sessions/{usage_app.parent_id}", params=_USAGE_SNAPSHOT_PARAMS
        )
        assert response.status_code == 200, response.text
        assert response.json()["total_cost_usd"] == 7.75

        load_usage = Mock(side_effect=AssertionError("missing sessions must not load usage"))
        monkeypatch.setattr(orchestration, "load_session_usage", load_usage)
        missing = await client.get(
            "/v1/sessions/00000000000000000000000000000000", params=_USAGE_SNAPSHOT_PARAMS
        )
        assert missing.status_code == 404, missing.text
        load_usage.assert_not_called()


async def test_usage_snapshot_requires_authentication(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load_usage = Mock(side_effect=AssertionError("must authenticate before loading usage"))
    monkeypatch.setattr(orchestration, "load_session_usage", load_usage)
    response = await usage_client.get(
        f"/v1/sessions/{usage_app.parent_id}",
        params=_USAGE_SNAPSHOT_PARAMS,
        headers={"X-Forwarded-Email": ""},
    )
    assert response.status_code == 401, response.text
    load_usage.assert_not_called()


async def test_usage_snapshot_preserves_failures_instead_of_fabricating_zero(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        orchestration, "load_session_usage", Mock(side_effect=RuntimeError("tree unavailable"))
    )
    failed = await usage_client.get(
        f"/v1/sessions/{usage_app.parent_id}", params=_USAGE_SNAPSHOT_PARAMS
    )
    assert failed.status_code == 500
    snapshot = await usage_client.get(
        f"/v1/sessions/{usage_app.parent_id}",
        params={**_USAGE_SNAPSHOT_PARAMS, "include_usage": "false"},
    )
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["total_cost_usd"] is None
    assert snapshot.json()["usage_included"] is False


async def test_slow_usage_request_does_not_hold_session_metadata(
    usage_app: _UsageApp,
    usage_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A separate, blocked tree read leaves the metadata response available."""
    usage_started = asyncio.Event()
    release_usage = threading.Event()
    loop = asyncio.get_running_loop()
    original_loader = orchestration.load_session_usage

    def delayed_usage(*args: Any, **kwargs: Any) -> dict[str, Any]:
        loop.call_soon_threadsafe(usage_started.set)
        assert release_usage.wait(timeout=budget(10)), "test did not release the usage read"
        return original_loader(*args, **kwargs)

    monkeypatch.setattr(orchestration, "load_session_usage", delayed_usage)
    usage_task = asyncio.create_task(
        usage_client.get(f"/v1/sessions/{usage_app.parent_id}", params=_USAGE_SNAPSHOT_PARAMS)
    )
    try:
        await asyncio.wait_for(usage_started.wait(), timeout=budget(3))
        snapshot = await asyncio.wait_for(
            usage_client.get(
                f"/v1/sessions/{usage_app.parent_id}",
                params={**_USAGE_SNAPSHOT_PARAMS, "include_usage": "false"},
            ),
            timeout=budget(3),
        )
        assert snapshot.status_code == 200, snapshot.text
        assert snapshot.json()["usage_included"] is False
        assert not usage_task.done()
    finally:
        release_usage.set()
        usage_response = await usage_task
    assert usage_response.status_code == 200, usage_response.text
    assert usage_response.json()["total_cost_usd"] == 7.75
