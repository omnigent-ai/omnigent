"""Unified discovery authorizes either a session editor or the host owner."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.host.frames import (
    CAP_MEMORY_IMPORT_SKILL,
    CAP_ORCHESTRATOR_SKILL,
    CAP_SESSION_SKILLS,
    CAP_WORKFLOWS,
    HostHelloFrame,
    HostSkillsFrame,
    HostSkillsResultFrame,
    decode_host_frame,
)
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.host.skills import HostSkillDiscovery
from omnigent.memory_availability import without_memory_tools
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import session_instructions
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.sessions.routes_agent import register_agent_routes
from omnigent.server.routes.skills import create_skills_router
from omnigent.server.single_flight import PollSingleFlightMiddleware
from omnigent.spec.skill_sources import resolve_session_skills
from omnigent.spec.types import SkillSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.budgets import budget
from tests.server.helpers import build_agent_bundle
from tests.server.test_single_flight import _Poll


class _Auth:
    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("x-test-user")


@pytest.fixture
def skills_app(db_uri: str, tmp_path: Path):
    registry = HostRegistry()
    hosts = HostStore(db_uri)
    agents = SqlAlchemyAgentStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    artifacts.put("bundle", build_agent_bundle("menu-test"))
    agent = agents.create(
        "735f0aa173274531aaf7eb203ca4aa31", name="menu-test", bundle_location="bundle"
    )
    conv = conversations.create_conversation(
        agent_id=agent.id,
        host_id="a828988dc0b441fb8d04dad3761773b9",
        workspace="/actual/workspace",
        sub_agent_name="child",
    )
    permissions.ensure_user("owner")
    permissions.ensure_user("reader")
    permissions.ensure_user("editor")
    permissions.grant("owner", conv.id, LEVEL_OWNER)
    permissions.grant("reader", conv.id, LEVEL_READ)
    permissions.grant("editor", conv.id, LEVEL_EDIT)
    conn = registry.register(
        "a828988dc0b441fb8d04dad3761773b9",
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="host"),
        owner="owner",
    )
    app = FastAPI()
    app.state.host_store = hosts
    app.state.agent_cache = AgentCache(artifacts, tmp_path / "cache")
    app.state.agent_store = agents
    router = APIRouter()
    register_agent_routes(
        router,
        conversation_store=conversations,
        agent_store=agents,
        artifact_store=artifacts,
        host_registry=registry,
        auth_provider=_Auth(),
        permission_store=permissions,
    )
    app.include_router(router, prefix="/v1")
    app.include_router(
        create_skills_router(
            registry,
            hosts,
            conversations,
            agent_store=agents,
            agent_cache=app.state.agent_cache,
            auth_provider=_Auth(),
            permission_store=permissions,
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    return app, registry, conn, conv, agent, hosts


@pytest.fixture
def presession_app(skills_app):
    _, _, conn, _, _, hosts = skills_app
    hosts.upsert_on_connect(conn.host_id, "host", "owner")
    return skills_app


@pytest.mark.parametrize(
    "boundary", ["same", "session", "session_editor", "target", "viewer", "disabled", "failure"]
)
async def test_skill_poll_bursts_share_only_identical_authorized_discoveries(
    presession_app, boundary: str
) -> None:
    app, _, conn, conv, _, _ = presession_app
    app.state.feature_flags = resolve_feature_flags(
        {
            "OMNIGENT_FEATURES": "-serving_capacity"
            if boundary == "disabled"
            else "serving_capacity"
        }
    )
    app.add_middleware(
        PollSingleFlightMiddleware,
        enabled=lambda: app.state.feature_flags.enabled(Feature.SERVING_CAPACITY),
    )
    params = (
        {"session_id": conv.id}
        if boundary in {"session", "session_editor"}
        else {"host_id": conn.host_id, "harness": "claude-native", "path": "/repo"}
    )
    polls = [
        _Poll(
            app,
            "/v1/skills",
            headers=[(b"host", b"test"), (b"x-test-user", b"owner")],
            query_string=str(httpx.QueryParams(params)).encode(),
        )
        for _ in range(20)
    ]
    if boundary == "target":
        polls[-1].query_string = str(httpx.QueryParams({**params, "path": "/other"})).encode()
    elif boundary in {"viewer", "session_editor"}:
        polls[-1].headers = [(b"host", b"test"), (b"x-test-user", b"editor")]
    entered, release = asyncio.Event(), asyncio.Event()
    frames: list[HostSkillsFrame] = []

    async def answer_host() -> None:
        # Only the host is substituted; real routing, authorization, and sharing run above it.
        while True:
            outbound = await conn.outbound_queue.get()
            frame = decode_host_frame(outbound.data)
            assert isinstance(frame, HostSkillsFrame)
            frames.append(frame)
            entered.set()
            await release.wait()
            conn.pending_skills[frame.request_id].set_result(
                HostSkillsResultFrame(
                    frame.request_id,
                    "error" if boundary == "failure" else "ok",
                    skills=[{"name": "review", "description": frame.path}],
                    session_id=frame.session_id,
                    error="Skill discovery failed" if boundary == "failure" else None,
                )
            )

    responder = asyncio.create_task(answer_host())
    tasks = [asyncio.create_task(poll.run()) for poll in polls]
    try:
        await asyncio.gather(*(poll.started.wait() for poll in polls))
        await asyncio.wait_for(entered.wait(), budget(5))
        release.set()
        await asyncio.wait_for(asyncio.gather(*tasks), budget(10))
        expected_reads = (
            20
            if boundary in {"disabled", "failure"}
            else 2
            if boundary in {"target", "session_editor"}
            else 1
        )
        assert len(frames) == expected_reads
        for index, poll in enumerate(polls):
            if boundary == "failure":
                assert poll.messages[0]["status"] == 502
            elif boundary == "viewer" and index == len(polls) - 1:
                assert poll.messages[0]["status"] == 403
            else:
                path = (
                    conv.workspace
                    if "session_id" in params
                    else "/other"
                    if boundary == "target" and index == len(polls) - 1
                    else "/repo"
                )
                assert poll.body() == {
                    "skills": [{"name": "review", "description": path, "display_name": None}],
                    "warnings": [],
                }
        # A later poll must discover again, not reuse a completed host response.
        later = _Poll(
            app, "/v1/skills", headers=polls[0].headers, query_string=polls[0].query_string
        )
        await asyncio.wait_for(later.run(), budget(5))
        assert later.messages[0]["status"] == (502 if boundary == "failure" else 200)
        assert len(frames) == expected_reads + 1
        assert not conn.pending_skills
    finally:
        release.set()
        for task in [*tasks, responder]:
            task.cancel()
        await asyncio.gather(*tasks, responder, return_exceptions=True)


@pytest.mark.parametrize("user", ["owner", "editor"])
@pytest.mark.parametrize("acknowledged", [True, False])
@pytest.mark.parametrize(
    "workflows_enabled,host_supports_workflows", [(False, True), (True, True), (True, False)]
)
async def test_session_catalog_needs_no_runner_and_allows_shared_editors(
    skills_app,
    user: str,
    acknowledged: bool,
    workflows_enabled: bool,
    host_supports_workflows: bool,
) -> None:
    app, _, conn, conv, agent, _ = skills_app

    async def refuse(request: Request, user_id: str, host_id: str) -> None:
        raise HTTPException(status_code=451)

    app.state.host_access_check = refuse
    conn.hello.capabilities = [CAP_WORKFLOWS] if host_supports_workflows else []
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "workflows" if workflows_enabled else "-workflows"}
    )
    assert conv.runner_id is None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get("/v1/skills", params={"session_id": conv.id}, headers={"x-test-user": user})
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        assert frame.workflows_enabled is (workflows_enabled and host_supports_workflows)
        assert (
            frame.session_id,
            frame.path,
            frame.agent_id,
            frame.agent_version,
            frame.sub_agent_name,
        ) == (conv.id, conv.workspace, agent.id, str(agent.version), "child")
        warning = "Codex plugin skills unavailable: `codex plugin list` exited 1"
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(
                frame.request_id,
                "ok",
                skills=[{"name": "child-review", "description": "Review"}],
                session_id=conv.id if acknowledged else None,
                warnings=[warning],
            )
        )
        response = await task
    assert response.status_code == (200 if acknowledged else 502)
    if acknowledged:
        assert response.json() == {
            "skills": [{"name": "child-review", "description": "Review", "display_name": None}],
            "warnings": [warning],
        }
    else:
        assert "update the host" in response.json()["detail"]
    assert not conn.pending_skills


@pytest.mark.parametrize("user,status", [("reader", 403), ("stranger", 404), (None, 401)])
async def test_unauthorized_session_does_not_send_discovery(
    skills_app, user: str | None, status: int
) -> None:
    app, _, conn, conv, _, _ = skills_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/skills",
            params={"session_id": conv.id},
            headers={"x-test-user": user} if user else {},
        )
    assert response.status_code == status
    assert conn.outbound_queue.empty()
    assert not conn.pending_skills


@pytest.mark.parametrize(
    "overrides",
    [
        {"host_id": "other-host"},
        {"path": "/other"},
        {"harness": "codex-native"},
        {"agent_id": "other-agent"},
    ],
)
async def test_session_target_cannot_be_overridden(skills_app, overrides: dict[str, str]) -> None:
    app, _, conn, conv, _, _ = skills_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/skills",
            params={"session_id": conv.id, **overrides},
            headers={"x-test-user": "editor"},
        )
    assert response.status_code == 422
    assert conn.outbound_queue.empty()


@pytest.mark.parametrize("skill_filter", ["all", "none", ["allowed"]])
@pytest.mark.parametrize(
    "workflows_enabled,host_supports_workflows", [(False, True), (True, True), (True, False)]
)
@pytest.mark.parametrize("memory_on", [False, True])
@pytest.mark.parametrize("host_ships_memory_skill", [True, False], ids=["host", "older-host"])
async def test_presession_catalog_matches_filtered_invocations(
    presession_app,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    skill_filter: str | list[str],
    workflows_enabled: bool,
    host_supports_workflows: bool,
    memory_on: bool,
    host_ships_memory_skill: bool,
) -> None:
    app, _, conn, _, agent, _ = presession_app
    conn.hello.capabilities = [
        *([CAP_WORKFLOWS] if host_supports_workflows else []),
        # An older host's runner has no import-memory skill to load.
        *([CAP_MEMORY_IMPORT_SKILL] if host_ships_memory_skill else []),
    ]
    memory_listed = memory_on and host_ships_memory_skill
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "workflows" if workflows_enabled else "-workflows"}
    )
    app.state.memory_available = lambda: memory_on
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    for name in ("bundled", "hidden", "allowed", "denied", "save-workflow"):
        directory = tmp_path / ".claude" / "skills" / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Host {name}\n---\nInstructions\n"
        )
    loaded = app.state.agent_cache.load(agent.id, agent.bundle_location)
    spec = replace(
        loaded.spec,
        skills_filter=skill_filter,
        skills=[
            SkillSpec(name="bundled", description="Bundled precedence", content="Instructions"),
            SkillSpec(name="workflow", description="Custom workflow", content="Instructions"),
            SkillSpec(
                name="hidden", description="Hidden", content="Instructions", user_invocable=False
            ),
        ],
    )
    monkeypatch.setattr(app.state.agent_cache, "load", lambda *a, **kw: SimpleNamespace(spec=spec))
    from omnigent.server.routes.builtin_agents import _to_agent_object as builtin_agent_object
    from omnigent.server.routes.sessions.routes_permissions import (
        _to_agent_object as session_agent_object,
    )

    builtin = builtin_agent_object(agent, app.state.agent_cache)
    session = session_agent_object(agent, app.state.agent_cache, mcp_servers_editable=True)
    assert [s.name for s in builtin.skills] == ["bundled", "workflow"]
    assert [s.name for s in session.skills] == ["bundled", "workflow"]
    # `skills: none` runs claude-sdk with no setting sources, so /mcp hides user servers.
    assert builtin.loads_user_settings is session.loads_user_settings is (skill_filter != "none")
    discovery = HostSkillDiscovery(
        lambda _: pytest.fail("Pre-session discovery needs no bundle fetch")
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get(
                "/v1/skills",
                params={
                    "host_id": conn.host_id,
                    "path": str(tmp_path),
                    "harness": "omnigent",
                    "agent_id": agent.id,
                },
                headers={"x-test-user": "owner"},
            )
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        assert frame.skills_filter == skill_filter
        assert frame.agent_version == str(agent.version)
        catalog = discovery.discover(frame, tmp_path)
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(
                frame.request_id,
                "ok",
                skills=catalog,
                agent_id=frame.agent_id,
            )
        )
        response = await task
    assert response.status_code == 200
    # Without memory on the server, the runner's copy of the spec has the memory group off.
    expected = resolve_session_skills(
        spec if memory_listed else without_memory_tools(spec),
        (tmp_path,),
        None,
        workflows_enabled=workflows_enabled and host_supports_workflows,
    )
    assert response.json()["skills"] == [
        {"name": s.name, "description": s.description, "display_name": s.display_name}
        for s in expected
    ]
    names = [s["name"] for s in response.json()["skills"]]
    assert ("import-memory" in names) is memory_listed
    assert "hidden" not in set(names)
    assert response.json()["warnings"] == []


async def test_agent_object_without_loadable_bundle_keeps_user_settings(
    presession_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, _, _, agent, _ = presession_app

    def fail_load(*args: object, **kwargs: object) -> object:
        raise RuntimeError("bundle unavailable")

    monkeypatch.setattr(app.state.agent_cache, "load", fail_load)
    from omnigent.server.routes.builtin_agents import _to_agent_object as builtin_agent_object
    from omnigent.server.routes.sessions.routes_permissions import (
        _to_agent_object as session_agent_object,
    )

    for agent_object in (
        builtin_agent_object(agent, app.state.agent_cache),
        session_agent_object(agent, app.state.agent_cache, mcp_servers_editable=True),
    ):
        # Without the spec, `skills: none` can't be told apart, so /mcp keeps user servers.
        assert agent_object.loads_user_settings is True
        assert agent_object.harness is None
        assert agent_object.mcp_servers == []
        assert agent_object.skills == []


async def test_presession_discovery_rejects_private_agent(
    presession_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _, conn, conv, agent, hosts = presession_app
    private = replace(agent, session_id=conv.id)
    monkeypatch.setattr(app.state.agent_store, "get", lambda _: private)
    other_host = "cafc32c79cdf4b55b786c1692e9e6c30"
    hosts.upsert_on_connect(other_host, "other", "stranger")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/v1/skills",
            params={
                "host_id": other_host,
                "path": "/repo",
                "harness": "claude-sdk",
                "agent_id": private.id,
            },
            headers={"x-test-user": "stranger"},
        )
    assert response.status_code == 404
    assert conn.outbound_queue.empty()


async def test_presession_discovery_requires_host_to_apply_agent_filter(presession_app) -> None:
    app, _, conn, _, agent, _ = presession_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get(
                "/v1/skills",
                params={
                    "host_id": conn.host_id,
                    "path": "/repo",
                    "harness": "claude-sdk",
                    "agent_id": agent.id,
                },
                headers={"x-test-user": "owner"},
            )
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(frame.request_id, "ok")
        )
        response = await task
    assert response.status_code == 502
    assert "update the host" in response.json()["detail"]


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"session_id": ""},
        {"host_id": "host"},
        {"host_id": "host", "path": "/repo"},
        {"harness": "claude-native", "path": "/repo"},
    ],
)
async def test_discovery_requires_one_complete_target(skills_app, params: dict[str, str]) -> None:
    app, _, conn, _, _, _ = skills_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/v1/skills", params=params, headers={"x-test-user": "owner"})
    assert response.status_code == 422
    assert conn.outbound_queue.empty()


@pytest.mark.parametrize(
    "token_host,expired,token,status",
    [
        ("a828988dc0b441fb8d04dad3761773b9", False, "valid", 200),
        ("661d72bbf63a42869a578d9de596577f", False, "valid", 401),
        ("a828988dc0b441fb8d04dad3761773b9", True, "valid", 401),
        ("a828988dc0b441fb8d04dad3761773b9", False, "invalid", 401),
    ],
)
async def test_managed_host_bundle_token_is_bound_to_session_host(
    skills_app, token_host: str, expired: bool, token: str, status: int
) -> None:
    app, _, _, conv, agent, hosts = skills_app
    hosts.register_managed_host(
        host_id=token_host,
        name="sandbox",
        user_id="owner",
        token="valid",
        provider="modal",
        sandbox_id="sandbox",
        token_expires_at=int(time.time()) + (-60 if expired else 3600),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/v1/sessions/{conv.id}/agent/contents", headers={MANAGED_HOST_TOKEN_HEADER: token}
        )
    assert response.status_code == status
    if status == 200:
        assert response.headers["X-Agent-Id"] == agent.id
        assert response.headers["X-Agent-Version"] == str(agent.version)
        assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize(
    "host_ships_orchestrator,triggers_available",
    [(True, True), (False, True), (True, False)],
    ids=["host", "older-host", "automations-unavailable"],
)
async def test_the_orchestrator_skill_is_listed_only_for_a_host_that_ships_it(
    presession_app,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_ships_orchestrator: bool,
    triggers_available: bool,
) -> None:
    app, _, conn, _, agent, _ = presession_app
    # An older host's runner has neither the skill nor its subscription tool.
    conn.hello.capabilities = [CAP_ORCHESTRATOR_SKILL] if host_ships_orchestrator else []
    # The server's live predicate, which /v1/info reads too: false when, for example,
    # the flags are on but the server has no automations store.
    app.state.session_triggers_available = lambda: triggers_available
    want = host_ships_orchestrator and triggers_available
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    discovery = HostSkillDiscovery(lambda _: pytest.fail("Pre-session discovery needs no bundle"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get(
                "/v1/skills",
                params={
                    "host_id": conn.host_id,
                    "path": str(tmp_path),
                    "harness": "omnigent",
                    "agent_id": agent.id,
                },
                headers={"x-test-user": "owner"},
            )
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        assert frame.session_triggers_enabled is want
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(
                frame.request_id,
                "ok",
                skills=discovery.discover(frame, tmp_path),
                agent_id=frame.agent_id,
            )
        )
        response = await task
    assert response.status_code == 200
    names = {skill["name"] for skill in response.json()["skills"]}
    assert ("orchestrator" in names) is want


class _OffersSetupProject:
    """A feature that offers its own skill to one session, as Factory does its Lead."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id

    def current_instructions(self, _conversation: object) -> None:
        return None

    def current_skills(self, conversation: SimpleNamespace) -> frozenset[str]:
        return frozenset({"setup-project"}) if conversation.id == self.session_id else frozenset()


@pytest.mark.parametrize("host_keeps_session_skills", [True, False], ids=["host", "older-host"])
async def test_a_session_s_offered_skills_go_only_to_a_host_whose_runners_keep_them(
    skills_app, monkeypatch: pytest.MonkeyPatch, host_keeps_session_skills: bool
) -> None:
    app, _, conn, conv, _, _ = skills_app
    # An older host's runner never kept the skill, so it couldn't load it.
    conn.hello.capabilities = [CAP_SESSION_SKILLS] if host_keeps_session_skills else []
    monkeypatch.setattr(session_instructions, "_providers", [_OffersSetupProject(conv.id)])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(
            client.get(
                "/v1/skills", params={"session_id": conv.id}, headers={"x-test-user": "owner"}
            )
        )
        frame = decode_host_frame(
            (await asyncio.wait_for(conn.outbound_queue.get(), budget(2))).data
        )
        assert isinstance(frame, HostSkillsFrame)
        assert frame.session_skills == (["setup-project"] if host_keeps_session_skills else [])
        conn.pending_skills[frame.request_id].set_result(
            HostSkillsResultFrame(frame.request_id, "ok", session_id=conv.id)
        )
        assert (await task).status_code == 200


@pytest.mark.parametrize("offer", [None, [], ["setup-project"]], ids=["older", "off", "on"])
async def test_an_invocation_sends_the_runner_the_live_offer_it_is_given(
    offer: list[str] | None,
) -> None:
    """The runner saves this offer before it resolves; without one it keeps its own."""
    from omnigent.server.routes._sessions.helpers import _resolve_skill_meta_text_via_runner

    bodies: list[dict[str, object]] = []

    def runner(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"meta_text": "<skill>Set up.</skill>"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(runner), base_url="http://runner"
    ) as client:
        text = await _resolve_skill_meta_text_via_runner(
            "conv", "setup-project", "", client, session_skills=offer
        )

    assert text == "<skill>Set up.</skill>"
    [body] = bodies
    assert body.get("session_skills") == offer
    assert ("session_skills" in body) is (offer is not None)
