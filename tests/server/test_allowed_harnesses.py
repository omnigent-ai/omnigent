"""Unit and ASGI route tests for ``allowed_harnesses`` parsing and enforcement."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.host.frames import (
    HostLaunchRunnerFrame,
    HostLaunchRunnerResultFrame,
    HostStatFrame,
    HostStatResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import _ensure_default_agents, create_app
from omnigent.server.server_config import parse_allowed_harnesses
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore


def _build_app(
    tmp_path: Path,
    *,
    allowed_harnesses: Any = None,
    server_config: dict[str, Any] | None = None,
    scheduled: bool = False,
) -> Any:
    tmp_path.mkdir(parents=True, exist_ok=True)
    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    scheduled_options: dict[str, Any] = {}
    if scheduled:
        from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
            SqlAlchemyScheduledTaskStore,
        )

        scheduled_options = {
            "scheduled_task_store": SqlAlchemyScheduledTaskStore(db_uri),
            "automations": True,
        }
    return create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        default_agents_seeded=True,
        allowed_harnesses=allowed_harnesses,
        server_config={} if server_config is None else server_config,
        **scheduled_options,
    )


def _count_agent_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record every agent-row read made through the SQLAlchemy agent store, in order."""
    reads: list[str] = []
    real_get = SqlAlchemyAgentStore.get

    def _counting_get(self: SqlAlchemyAgentStore, agent_id: str) -> Any:
        reads.append(agent_id)
        return real_get(self, agent_id)

    monkeypatch.setattr(SqlAlchemyAgentStore, "get", _counting_get)
    return reads


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ([], frozenset()),
        ((h for h in ["claude-native"]), frozenset({"claude-native"})),
        (["claude-native", "codex-native"], frozenset({"claude-native", "codex-native"})),
        ([" claude ", "codex-native"], frozenset({"claude-sdk", "codex-native"})),
        (["acp:custom"], frozenset({"acp"})),
        # Malformed or partially malformed non-None inputs fail closed entirely.
        ("claude-native", frozenset()),
        (123, frozenset()),
        ({"claude-native": True}, frozenset()),
        (["", "   ", 42], frozenset()),
        (["codex", 42], frozenset()),
        (["codex", ""], frozenset()),
    ],
)
def test_parse_allowed_harnesses(raw: object, expected: frozenset[str] | None) -> None:
    assert parse_allowed_harnesses(raw) == expected


async def test_callable_allowed_harnesses_evaluates_per_request_and_fails_closed(
    tmp_path: Path,
) -> None:
    """A callable allowlist is evaluated per request and fails closed on errors."""
    state: dict[str, Any] = {"value": ["claude-native"], "raise": False}

    def _policy() -> list[str] | None:
        if state["raise"]:
            raise RuntimeError("config backend unavailable")
        return state["value"]

    app = _build_app(tmp_path, allowed_harnesses=_policy)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}

        # Only claude-native allowed initially.
        assert (
            await client.post("/v1/sessions", json={"agent_id": agents["claude-native-ui"]})
        ).status_code == 201
        assert (
            await client.post("/v1/sessions", json={"agent_id": agents["codex-native-ui"]})
        ).status_code == 400

        # Resolver raising an exception fails closed (refuses even claude-native).
        state["raise"] = True
        assert (
            await client.post("/v1/sessions", json={"agent_id": agents["claude-native-ui"]})
        ).status_code == 400

        # Returning None opens all harnesses (e.g. non-restricted tenant).
        state["raise"] = False
        state["value"] = None
        assert (
            await client.post("/v1/sessions", json={"agent_id": agents["cursor-native-ui"]})
        ).status_code == 201

        # Returning [] fails closed.
        state["value"] = []
        assert (
            await client.post("/v1/sessions", json={"agent_id": agents["claude-native-ui"]})
        ).status_code == 400


async def test_explicit_kwarg_takes_precedence_over_server_config(tmp_path: Path) -> None:
    """``create_app(allowed_harnesses=...)`` overrides ``server_config['allowed_harnesses']``."""
    app = _build_app(
        tmp_path,
        allowed_harnesses=["codex-native"],
        server_config={"allowed_harnesses": ["claude-native"]},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        assert (
            await client.post("/v1/sessions", json={"agent_id": agents["codex-native-ui"]})
        ).status_code == 201
        assert (
            await client.post("/v1/sessions", json={"agent_id": agents["claude-native-ui"]})
        ).status_code == 400


async def test_fork_rejects_disallowed_source_unless_switching_to_allowed_agent(
    tmp_path: Path,
) -> None:
    """Forking a pre-existing disallowed session fails unless targeting an allowed harness."""
    state: dict[str, Any] = {"value": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["value"])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post("/v1/sessions", json={"agent_id": agents["cursor-native-ui"]})
        assert created.status_code == 201
        source_id = created.json()["id"]

        # Enable allowlist after the cursor-native session already exists.
        state["value"] = ["claude-native", "codex-native"]

        # Same-agent fork inherits cursor-native -> rejected with 400.
        same_agent_fork = await client.post(f"/v1/sessions/{source_id}/fork", json={})
        assert same_agent_fork.status_code == 400
        assert "cursor-native" in same_agent_fork.text

        # Switching to an allowed agent succeeds.
        allowed_fork = await client.post(
            f"/v1/sessions/{source_id}/fork",
            json={"agent_id": agents["claude-native-ui"]},
        )
        assert allowed_fork.status_code == 201


async def test_auto_harness_create_honors_allowlist_intersection(tmp_path: Path) -> None:
    """``harness_override='auto'`` succeeds only when at least one auto candidate is allowed."""
    state: dict[str, Any] = {"value": ["claude-native", "codex-native"]}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["value"])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}

        # Auto candidates are (claude-sdk, codex, pi) -> empty intersection -> 400.
        denied = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "auto"},
        )
        assert denied.status_code == 400

        # Adding claude-sdk makes auto-selection feasible -> 201.
        state["value"] = ["claude-sdk"]
        allowed = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "auto"},
        )
        assert allowed.status_code == 201


async def test_auto_harness_fallback_and_image_only_first_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routing fallback and textless image-only turns validate concrete harness before persist."""
    import yaml

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes._sessions.orchestration import _forward_event_to_runner
    from omnigent.server.schemas import SessionEventInput
    from tests._helpers.session import bundle_files

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )

    # Register a codex agent alongside built-in polly (claude-sdk).
    codex_bundle = bundle_files(
        {
            "config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "codex-agent",
                    "executor": {"type": "omnigent", "config": {"harness": "codex"}},
                }
            ).encode()
        }
    )
    artifact_store.put("codex-agent.tar.gz", codex_bundle)
    codex_agent = agent_store.create(
        agent_id="11111111111111111111111111111111",
        name="codex-agent",
        bundle_location="codex-agent.tar.gz",
    )
    polly_agent = agent_store.get_by_name("polly")
    assert polly_agent is not None

    forwarded: list[dict[str, Any]] = []

    def _runner_handler(req: httpx.Request) -> httpx.Response:
        import json

        forwarded.append(json.loads(req.content))
        return httpx.Response(200, json={"status": "accepted"})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler),
        base_url="http://runner",
    )

    async def _no_route(*_args: Any, **_kwargs: Any) -> tuple[None, None, None, str]:
        return None, None, None, "router unavailable"

    monkeypatch.setattr("omnigent.server.smart_routing.route_session_harness", _no_route)

    allowed = frozenset({"codex"})
    text_event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    )
    image_only_event = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_image", "image_url": "data:image/png;base64,AAAA"}],
        },
    )

    # 1. Routing outage on an ALLOWED codex agent clears 'auto' and forwards cleanly.
    codex_conv = conversation_store.create_conversation(
        title="auto-codex", agent_id=codex_agent.id, harness_override="auto"
    )
    await _forward_event_to_runner(
        codex_conv.id,
        codex_conv,
        text_event,
        conversation_store,
        runner_client,
        allowed_harnesses=allowed,
    )
    reloaded = conversation_store.get_conversation(codex_conv.id)
    assert reloaded is not None and reloaded.harness_override is None
    assert len(forwarded) == 1
    assert [item.type for item in conversation_store.list_items(codex_conv.id).data] == [
        "message",
        "routing_decision",
    ]

    # 2. Routing outage on a DISALLOWED claude-sdk agent rejects BEFORE persisting or forwarding.
    polly_conv = conversation_store.create_conversation(
        title="auto-polly-outage", agent_id=polly_agent.id, harness_override="auto"
    )
    with pytest.raises(OmnigentError) as exc_outage:
        await _forward_event_to_runner(
            polly_conv.id,
            polly_conv,
            text_event,
            conversation_store,
            runner_client,
            allowed_harnesses=allowed,
        )
    assert exc_outage.value.code == ErrorCode.INVALID_INPUT
    assert "claude-sdk" in exc_outage.value.message
    assert len(conversation_store.list_items(polly_conv.id).data) == 0
    assert len(forwarded) == 1

    # 3. Image-only turn on DISALLOWED claude-sdk agent rejects before persist/forward.
    polly_img_conv = conversation_store.create_conversation(
        title="auto-polly-image", agent_id=polly_agent.id, harness_override="auto"
    )
    with pytest.raises(OmnigentError) as exc_img:
        await _forward_event_to_runner(
            polly_img_conv.id,
            polly_img_conv,
            image_only_event,
            conversation_store,
            runner_client,
            allowed_harnesses=allowed,
        )
    assert exc_img.value.code == ErrorCode.INVALID_INPUT
    assert "claude-sdk" in exc_img.value.message
    assert len(conversation_store.list_items(polly_img_conv.id).data) == 0
    assert len(forwarded) == 1

    # 4. Image-only first message on ALLOWED codex agent succeeds.
    codex_img_conv = conversation_store.create_conversation(
        title="auto-codex-image", agent_id=codex_agent.id, harness_override="auto"
    )
    await _forward_event_to_runner(
        codex_img_conv.id,
        codex_img_conv,
        image_only_event,
        conversation_store,
        runner_client,
        allowed_harnesses=allowed,
    )
    assert len(forwarded) == 2
    assert len(conversation_store.list_items(codex_img_conv.id).data) == 1
    await runner_client.aclose()


async def test_scheduled_task_creation_and_fire_enforce_allowed_harnesses(tmp_path: Path) -> None:
    """Scheduled task creation and fire-time execution both enforce ``allowed_harnesses``."""
    from omnigent.entities import ScheduledTask
    from omnigent.server.scheduled.fire import (
        FireDeps,
        _CannotLaunchScheduledFire,
        _create_session_resources,
    )
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )

    state: dict[str, Any] = {"value": ["claude-native", "codex-native"]}
    app = create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        scheduled_task_store=task_store,
        automations=True,
        default_agents_seeded=True,
        allowed_harnesses=lambda: state["value"],
        server_config={},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}

        # Creating a scheduled task with a disallowed harness is rejected with 400.
        denied = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "denied-cursor-task",
                "agent_id": agents["cursor-native-ui"],
                "prompt": "run check",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            },
        )
        assert denied.status_code == 400, denied.text
        assert "cursor-native" in denied.text

        # A task saved before the policy was tightened cannot create a session when fired.
        saved_task = ScheduledTask(
            id="task_preexisting_cursor",
            name="preexisting-cursor-task",
            prompt="run check",
            rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            user_id=None,
            agent_id=agents["cursor-native-ui"],
            timezone="UTC",
            created_at=1,
        )
        fire_deps = FireDeps(
            scheduled_task_store=task_store,
            agent_store=agent_store,
            conversation_store=conversation_store,
            permission_store=None,
            host_store=None,
            host_registry=None,
            agent_cache=agent_cache,
            file_store=file_store,
            artifact_store=artifact_store,
            app_state=app.state,
        )
        with pytest.raises(_CannotLaunchScheduledFire) as exc_fire:
            await _create_session_resources(fire_deps, saved_task, labels={}, workflow=None)
        assert exc_fire.value.error_code == "harness_not_allowed"
        assert "cursor-native" in str(exc_fire.value)
        assert conversation_store.list_conversations().data == []


async def test_dynamic_allowlist_evaluated_once_per_request(tmp_path: Path) -> None:
    """A callable allowlist is cached on request.state across multiple checks in one request."""
    calls = 0

    def _policy() -> list[str]:
        nonlocal calls
        calls += 1
        return ["claude-sdk"]

    app = _build_app(tmp_path, allowed_harnesses=_policy)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        calls = 0
        # Auto-harness create calls both resolve_allowed_harnesses and filter_allowed_harnesses.
        resp = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "auto"},
        )
        assert resp.status_code == 201
        assert calls == 1


async def test_local_import_all_source_returns_400_when_no_source_allowed(tmp_path: Path) -> None:
    """Local import authenticates and authorizes host before evaluating harness allowlist."""
    import uuid

    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.stores.host_store import HostStore
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    host_store = HostStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    host = host_store.upsert_on_connect(uuid.uuid4().hex, "alice-host", "alice@example.com")
    app = create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        permission_store=permission_store,
        host_store=host_store,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        default_agents_seeded=True,
        allowed_harnesses=[],
        server_config={},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Anonymous requests must get 401 rather than disclosing allowed harnesses.
        for endpoint in ("/v1/imports/local", "/v1/imports/local/stream"):
            anon = await client.post(
                endpoint,
                json={"host_id": host.host_id, "source": "codex", "limit": 5},
            )
            assert anon.status_code == 401, (endpoint, anon.status_code, anon.text)

        # Authenticated host owner gets 400 invalid_input when no import source is allowed.
        for endpoint in ("/v1/imports/local", "/v1/imports/local/stream"):
            resp = await client.post(
                endpoint,
                headers={"X-Forwarded-Email": "alice@example.com"},
                json={"host_id": host.host_id, "source": "all", "limit": 5},
            )
            assert resp.status_code == 400, (endpoint, resp.status_code, resp.text)
            assert resp.json()["error"]["code"] == "invalid_input"


async def test_auto_harness_forwards_validated_harness_even_when_persist_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persist failure on auto-routing still forwards the validated harness to the runner."""
    from omnigent.server.routes._sessions.orchestration import _forward_event_to_runner
    from omnigent.server.schemas import SessionEventInput

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    conv = conversation_store.create_conversation(
        title="persist-fail-auto", agent_id=polly.id, harness_override="auto"
    )

    forwarded: list[dict[str, Any]] = []

    def _runner_handler(req: httpx.Request) -> httpx.Response:
        import json

        forwarded.append(json.loads(req.content))
        return httpx.Response(200, json={"status": "accepted"})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler), base_url="http://runner"
    )

    async def _route_to_codex(
        *_args: Any, **_kwargs: Any
    ) -> tuple[str, str, dict[str, Any], None]:
        return "codex", "gpt-5", {"harness": "codex", "model": "gpt-5", "rationale": "ok"}, None

    monkeypatch.setattr("omnigent.server.smart_routing.route_session_harness", _route_to_codex)
    monkeypatch.setattr(
        conversation_store,
        "update_conversation",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("transient DB error")),
    )

    text_event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    )
    await _forward_event_to_runner(
        conv.id,
        conv,
        text_event,
        conversation_store,
        runner_client,
        allowed_harnesses=frozenset({"codex"}),
    )
    assert len(forwarded) == 1
    assert forwarded[0]["harness_override"] == "codex"

    # Also verify no routing selection (router returns None) when clearing the 'auto'
    # sentinel fails with OSError: the validated concrete fallback (claude-sdk) is still
    # accepted by the final dispatch guard and forwarded cleanly.
    async def _route_none(*_args: Any, **_kwargs: Any) -> tuple[None, None, None, str]:
        return None, None, None, "router unavailable"

    monkeypatch.setattr("omnigent.server.smart_routing.route_session_harness", _route_none)
    await _forward_event_to_runner(
        conv.id,
        conv,
        text_event,
        conversation_store,
        runner_client,
        allowed_harnesses=frozenset({"claude-sdk"}),
    )
    assert len(forwarded) == 2
    assert "harness_override" not in forwarded[1]

    # Unrestricted servers keep main's behavior: a pick that failed to persist is not
    # forwarded, so the runner keeps the session's persisted (declared) harness.
    monkeypatch.setattr("omnigent.server.smart_routing.route_session_harness", _route_to_codex)
    await _forward_event_to_runner(
        conv.id,
        conv,
        text_event,
        conversation_store,
        runner_client,
    )
    assert len(forwarded) == 3
    assert "harness_override" not in forwarded[2]
    await runner_client.aclose()


async def test_claude_sdk_executor_type_bundle_matches_canonical_allowlist(tmp_path: Path) -> None:
    """A bundle with ``executor.type: claude_sdk`` normalizes to ``claude-sdk`` for allowlist."""
    import json

    import yaml

    from tests._helpers.session import bundle_files

    state: dict[str, Any] = {"value": ["claude-sdk"]}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["value"])
    bundle = bundle_files(
        {
            "config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "legacy-claude-sdk-bundle",
                    "executor": {"type": "claude_sdk"},
                },
                sort_keys=False,
            ).encode()
        }
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        allowed_resp = await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"title": "claude-sdk-allowed"})},
            files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        )
        assert allowed_resp.status_code == 201, allowed_resp.text

        state["value"] = ["codex"]
        denied_resp = await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"title": "claude-sdk-denied"})},
            files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        )
        assert denied_resp.status_code == 400, denied_resp.text
        assert "claude-sdk" in denied_resp.text


async def test_continuing_scheduled_task_uses_continued_session_harness_override(
    tmp_path: Path,
) -> None:
    """Continuing a Codex-overridden session on a Claude-default agent is allowed under Codex."""
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    app = create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        scheduled_task_store=task_store,
        automations=True,
        default_agents_seeded=True,
        allowed_harnesses=["codex"],
        server_config={},
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "codex"},
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]

        task_resp = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "continue-codex-session",
                "agent_id": agents["polly"],
                "session_id": session_id,
                "session_mode": "continue",
                "prompt": "check progress",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            },
        )
        assert task_resp.status_code == 200, task_resp.text
        task_id = task_resp.json()["id"]

        # A metadata-only update keeps the continued binding, so it is admitted.
        renamed = await client.patch(
            f"/v1/scheduled-tasks/{task_id}", json={"name": "renamed-continuation"}
        )
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["session_id"] == session_id

        # Clearing the binding leaves the Claude-default agent, which codex excludes.
        cleared = await client.patch(f"/v1/scheduled-tasks/{task_id}", json={"session_id": None})
        assert cleared.status_code == 400, cleared.text


async def test_host_launch_refusal_reads_the_session_agent_once(monkeypatch) -> None:
    """A runner-launch refusal reads the agent row once, whether absent or unreadable."""
    from types import SimpleNamespace

    from omnigent.entities import Conversation
    from omnigent.runtime import _globals
    from omnigent.server.routes._sessions.helpers import _host_launch_harness_refusal

    class _CountingAgentStore:
        def __init__(self, result: object) -> None:
            self._result = result
            self.reads: list[str] = []

        def get(self, agent_id: str) -> object:
            self.reads.append(agent_id)
            if isinstance(self._result, Exception):
                raise self._result
            return self._result

    session = Conversation(
        id="conv_refusal_reads",
        created_at=1,
        updated_at=1,
        root_conversation_id="conv_refusal_reads",
        agent_id="agent_gone_or_unreadable",
    )
    state = SimpleNamespace(allowed_harnesses=lambda: frozenset({"codex"}))

    absent_store = _CountingAgentStore(None)
    monkeypatch.setattr(_globals, "_agent_store", absent_store)
    absent = await _host_launch_harness_refusal(session, state)
    assert absent is not None and absent.message == "The session's agent no longer exists"
    assert absent_store.reads == ["agent_gone_or_unreadable"]

    failing_store = _CountingAgentStore(OSError("agent store offline"))
    monkeypatch.setattr(_globals, "_agent_store", failing_store)
    unreadable = await _host_launch_harness_refusal(session, state)
    assert unreadable is not None and unreadable.unresolved is True
    assert failing_store.reads == ["agent_gone_or_unreadable"]


async def test_admission_reads_a_deleted_agent_row_once(tmp_path: Path) -> None:
    """Admitting a session whose agent row is gone issues one agent SELECT, then refuses."""
    from sqlalchemy import event

    from omnigent.entities import Conversation
    from omnigent.errors import OmnigentError
    from omnigent.server.routes._sessions.helpers import admit_session_harness

    agent_store = SqlAlchemyAgentStore(f"sqlite:///{tmp_path / 'chat.db'}")
    agent_selects: list[str] = []

    def _count_agent_selects(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if statement.lstrip().upper().startswith("SELECT") and "agents" in statement:
            agent_selects.append(statement)

    event.listen(agent_store._engine, "before_cursor_execute", _count_agent_selects)
    session = Conversation(
        id="conv_deleted_agent",
        created_at=1,
        updated_at=1,
        root_conversation_id="conv_deleted_agent",
        agent_id="0" * 32,
    )

    with pytest.raises(OmnigentError):
        await admit_session_harness(
            frozenset({"codex"}), session, agent_store=agent_store, agent_cache=None
        )
    assert len(agent_selects) == 1, agent_selects


async def test_caller_event_data_cannot_select_a_forbidden_harness(tmp_path: Path) -> None:
    """A message's own ``harness_override`` never reaches the runner under an allowlist."""
    import json

    from omnigent.server.routes._sessions.orchestration import _forward_event_to_runner
    from omnigent.server.schemas import SessionEventInput

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly_agent = agent_store.get_by_name("polly")
    assert polly_agent is not None
    conv = conversation_store.create_conversation(title="smuggled", agent_id=polly_agent.id)

    forwarded: list[dict[str, Any]] = []

    def _runner_handler(req: httpx.Request) -> httpx.Response:
        forwarded.append(json.loads(req.content))
        return httpx.Response(200, json={"status": "accepted"})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler), base_url="http://runner"
    )
    smuggled = SessionEventInput(
        type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": "hello"}],
            "harness_override": "codex",
        },
    )
    # Only the declared claude-sdk harness is allowed, and the session has no override.
    await _forward_event_to_runner(
        conv.id,
        conv,
        smuggled,
        conversation_store,
        runner_client,
        allowed_harnesses=frozenset({"claude-sdk"}),
    )
    assert len(forwarded) == 1
    assert "harness_override" not in forwarded[0], forwarded[0]


async def test_scheduled_continue_refuses_forbidden_wrapper_label_on_create_and_patch(
    tmp_path: Path,
) -> None:
    """A continued session's forbidden native wrapper label is refused by create and PATCH.

    The session's declared harness (codex) is allowed, so only the stored
    ``omnigent.wrapper`` label is outside the allowlist.
    """
    from omnigent.native.native_coding_agents import CURSOR_NATIVE_CODING_AGENT
    from omnigent.runtime import get_conversation_store

    state: dict[str, Any] = {"allowed": ["codex"]}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"], scheduled=True)
    store = get_conversation_store()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        clean = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "codex", "title": "clean"},
        )
        labelled = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "codex", "title": "labelled"},
        )
        assert clean.status_code == 201, clean.text
        assert labelled.status_code == 201, labelled.text
        clean_id, labelled_id = clean.json()["id"], labelled.json()["id"]

        # A task saved before the label exists continues the clean session.
        task_resp = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "continue-clean",
                "agent_id": agents["polly"],
                "session_id": clean_id,
                "session_mode": "continue",
                "prompt": "check progress",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            },
        )
        assert task_resp.status_code == 200, task_resp.text
        task_id = task_resp.json()["id"]

        store.set_labels(
            labelled_id, {"omnigent.wrapper": CURSOR_NATIVE_CODING_AGENT.wrapper_label}
        )

        created = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "continue-labelled",
                "agent_id": agents["polly"],
                "session_id": labelled_id,
                "session_mode": "continue",
                "prompt": "check progress",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            },
        )
        assert created.status_code == 400, created.text
        assert "cursor-native" in created.text

        patched = await client.patch(
            f"/v1/scheduled-tasks/{task_id}", json={"session_id": labelled_id}
        )
        assert patched.status_code == 400, patched.text
        assert "cursor-native" in patched.text

        still_clean = await client.get(f"/v1/scheduled-tasks/{task_id}")
        assert still_clean.status_code == 200, still_clean.text
        assert still_clean.json()["session_id"] == clean_id


async def test_continuing_fire_refuses_forbidden_wrapper_label_before_runner_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task saved before tightening never wakes the runner for a forbidden-label session."""
    from omnigent.native.native_coding_agents import CURSOR_NATIVE_CODING_AGENT
    from omnigent.runtime import get_agent_cache, get_agent_store, get_conversation_store
    from omnigent.server.routes import sessions as routes_sessions
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.scheduled import fire as fire_module
    from omnigent.server.scheduled.fire import FireDeps
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"], scheduled=True)
    store = get_conversation_store()
    task_store = SqlAlchemyScheduledTaskStore(f"sqlite:///{tmp_path / 'chat.db'}")

    runner_requests: list[httpx.Request] = []
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (runner_requests.append(req), httpx.Response(202, json={}))[1]
        ),
        base_url="http://runner",
    )
    launches: list[str] = []
    initializations: list[str] = []
    real_launch = routes_sessions.ensure_runner_connected
    real_init = routes_sessions._ensure_runner_session_initialized

    async def _fake_runner_lookup(*_a: Any, **_kw: Any) -> Any:
        return runner_client

    async def _spy_launch(**kwargs: Any) -> Any:
        launches.append(kwargs["session_id"])
        return await real_launch(**kwargs)

    async def _spy_init(*args: Any, **kwargs: Any) -> Any:
        initializations.append("init")
        return await real_init(*args, **kwargs)

    monkeypatch.setattr(orchestration, "_get_runner_client", _fake_runner_lookup)
    monkeypatch.setattr(routes_sessions, "ensure_runner_connected", _spy_launch)
    monkeypatch.setattr(routes_sessions, "_ensure_runner_session_initialized", _spy_init)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            created = await client.post(
                "/v1/sessions",
                json={"agent_id": agents["polly"], "harness_override": "codex", "title": "fire"},
            )
            assert created.status_code == 201, created.text
            sid = created.json()["id"]
            task_resp = await client.post(
                "/v1/scheduled-tasks",
                json={
                    "name": "fire-continue-codex",
                    "agent_id": agents["polly"],
                    "session_id": sid,
                    "session_mode": "continue",
                    "prompt": "check progress",
                    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                },
            )
            assert task_resp.status_code == 200, task_resp.text
            task_id = task_resp.json()["id"]

        # The label lands after the task is saved, then the policy tightens.
        store.set_labels(sid, {"omnigent.wrapper": CURSOR_NATIVE_CODING_AGENT.wrapper_label})
        state["allowed"] = ["codex"]
        items_before = store.list_items(sid).data

        task = task_store.get(task_id)
        assert task is not None
        deps = FireDeps(
            scheduled_task_store=task_store,
            agent_store=get_agent_store(),
            conversation_store=store,
            permission_store=None,
            host_store=None,
            host_registry=None,
            agent_cache=get_agent_cache(),
            file_store=None,
            artifact_store=None,
            app_state=app.state,
        )
        await fire_module.build_run_now(deps)(task.workspace_id, task.id)
        await asyncio.gather(*list(fire_module._PENDING_FIRES), return_exceptions=True)

        assert launches == [], launches
        assert initializations == [], initializations
        assert runner_requests == [], [req.url for req in runner_requests]
        assert store.list_items(sid).data == items_before
        runs, _ = task_store.list_runs(task_id)
        assert len(runs) == 1, runs
        assert runs[0].status == "failed", runs[0]
        assert runs[0].error_code == "harness_not_allowed", runs[0]
    finally:
        await runner_client.aclose()


async def test_multi_app_isolation_and_explicit_unrestricted_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """App-bound policies stay isolated across apps and preserve explicit None through dispatch."""
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes._sessions.orchestration import (
        _dispatch_session_event_to_runner,
        _wake_parent_for_blocked_child,
    )
    from omnigent.server.schemas import SessionEventInput
    from omnigent.server.server_config import resolve_allowed_harnesses_from_state

    # 1. Restricted app A constructed, then unrestricted app B constructed:
    # A's internal wake still enforces A's policy (never weakened by B).
    app_a = _build_app(tmp_path / "app_a", allowed_harnesses=["claude-sdk"])
    app_b = _build_app(tmp_path / "app_b", allowed_harnesses=None)
    assert resolve_allowed_harnesses_from_state(app_a.state) == frozenset({"claude-sdk"})
    assert resolve_allowed_harnesses_from_state(app_b.state) is None

    db_uri = f"sqlite:///{tmp_path / 'shared.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    parent_conv = conversation_store.create_conversation(
        title="parent-auto", agent_id=polly.id, harness_override="auto"
    )
    child_conv = conversation_store.create_conversation(
        title="child-blocked",
        agent_id=polly.id,
        parent_conversation_id=parent_conv.id,
    )

    forwarded: list[dict[str, Any]] = []

    def _runner_handler(req: httpx.Request) -> httpx.Response:
        import json

        forwarded.append(json.loads(req.content))
        return httpx.Response(200, json={"status": "accepted"})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler), base_url="http://runner"
    )

    from types import SimpleNamespace

    class _FakeRouter:
        def client_for_session_resources(self, *_a: Any, **_kw: Any) -> Any:
            return SimpleNamespace(client=runner_client)

        def require_runtime_support(self, *_a: Any, **_kw: Any) -> None:
            return None

    async def _route_to_codex(*_a: Any, **_kw: Any):
        return "codex", "gpt-5", {"harness": "codex", "model": "gpt-5", "rationale": "ok"}, None

    monkeypatch.setattr("omnigent.server.smart_routing.route_session_harness", _route_to_codex)
    try:
        # App A's blocked-child wake passes app_a.state -> rejects forbidden codex (returns False).
        woke = await _wake_parent_for_blocked_child(
            parent_conv.id,
            child_conv,
            "[System: child blocked]",
            conversation_store=conversation_store,
            runner_router=_FakeRouter(),  # type: ignore[arg-type]
            agent_store=agent_store,
            app_state=app_a.state,
        )
        assert woke is False
        assert forwarded == []

        # 2. Unrestricted app C constructed, then deny-all app D constructed:
        # explicit allowed_harnesses=None from app C is preserved and NOT replaced by D's [].
        app_c = _build_app(tmp_path / "app_c", allowed_harnesses=None)
        app_d = _build_app(tmp_path / "app_d", allowed_harnesses=[])
        assert resolve_allowed_harnesses_from_state(app_d.state) == frozenset()

        event = SessionEventInput(
            type="message",
            data={"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
        )
        res = await _dispatch_session_event_to_runner(
            parent_conv.id,
            parent_conv,
            event,
            conversation_store,
            runner_client,
            agent_name=polly.name,
            file_store=file_store,
            artifact_store=artifact_store,
            allowed_harnesses=resolve_allowed_harnesses_from_state(app_c.state),
        )
        assert res.item_id is not None
        assert len(forwarded) == 1

        # 3. Omitting allowed_harnesses with app_state=app_d.state still enforces deny-all.
        parent_auto_2 = conversation_store.create_conversation(
            title="parent-auto-2", agent_id=polly.id, harness_override="auto"
        )
        with pytest.raises(OmnigentError) as exc:
            await _dispatch_session_event_to_runner(
                parent_auto_2.id,
                parent_auto_2,
                event,
                conversation_store,
                runner_client,
                agent_name=polly.name,
                file_store=file_store,
                artifact_store=artifact_store,
                app_state=app_d.state,
            )
        assert exc.value.code == ErrorCode.INVALID_INPUT
    finally:
        await runner_client.aclose()


async def test_callable_returning_none_evaluated_once_per_request(tmp_path: Path) -> None:
    """A callable returning None then [] stays unrestricted for that whole request."""
    responses: list[Any] = [None, []]
    calls = 0

    def _policy() -> Any:
        nonlocal calls
        calls += 1
        return responses[min(calls - 1, len(responses) - 1)]

    app = _build_app(tmp_path, allowed_harnesses=_policy)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "auto", "title": "once-none"},
        )
        assert created.status_code == 201, created.text
        assert calls == 1

        # Next request sees [] and fails closed.
        denied = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "title": "second-denied"},
        )
        assert denied.status_code == 400, denied.text
        assert calls == 2


async def test_continuing_scheduled_task_masks_unauthorized_session_before_harness_check(
    tmp_path: Path,
) -> None:
    """Inaccessible sessions return the same 404 as missing ones, regardless of override."""
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    policy: dict[str, Any] = {"value": None}
    app = create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header"),
        scheduled_task_store=task_store,
        automations=True,
        default_agents_seeded=True,
        allowed_harnesses=lambda: policy["value"],
        server_config={},
    )
    alice = {"X-Forwarded-Email": "alice@example.test"}
    bob = {"X-Forwarded-Email": "bob@example.test"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {
            a["name"]: a["id"]
            for a in (await client.get("/v1/agents", headers=alice)).json()["data"]
        }
        # Alice creates a codex-overridden session while unrestricted, then restrict policy.
        created = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "codex"},
            headers=alice,
        )
        assert created.status_code == 201, created.text
        alice_session_id = created.json()["id"]

        policy["value"] = ["claude-sdk"]

        # Bob attempts to continue Alice's forbidden-override session vs a missing session.
        inaccessible = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "bob-probe-alice",
                "agent_id": agents["polly"],
                "session_id": alice_session_id,
                "session_mode": "continue",
                "prompt": "probe",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            },
            headers=bob,
        )
        missing = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "bob-probe-missing",
                "agent_id": agents["polly"],
                "session_id": "00000000000000000000000000000000",
                "session_mode": "continue",
                "prompt": "probe",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            },
            headers=bob,
        )
        assert inaccessible.status_code == 404, inaccessible.text
        assert missing.status_code == 404, missing.text
        assert inaccessible.json() == missing.json()


async def test_put_session_agent_enforces_effective_harness(tmp_path: Path) -> None:
    """Bundle replacement checks effective harness and preserves allowed overrides."""
    import json

    import yaml

    from tests._helpers.session import bundle_files

    app = _build_app(tmp_path, allowed_harnesses=["claude-native", "codex"])
    allowed_bundle = bundle_files(
        {
            "config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "swap-test-agent",
                    "executor": {"type": "omnigent", "config": {"harness": "claude-native"}},
                },
                sort_keys=False,
            ).encode()
        }
    )
    disallowed_bundle = bundle_files(
        {
            "config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "swap-test-agent",
                    "executor": {"type": "omnigent", "config": {"harness": "cursor-native"}},
                },
                sort_keys=False,
            ).encode()
        }
    )
    claude_sdk_bundle = bundle_files(
        {
            "config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "override-agent",
                    "executor": {"type": "omnigent", "config": {"harness": "claude"}},
                },
                sort_keys=False,
            ).encode()
        }
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        # Without harness_override, replacing the bundle with a disallowed harness is rejected.
        created = await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"title": "swap-session"})},
            files={"bundle": ("agent.tar.gz", allowed_bundle, "application/gzip")},
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["session_id"]

        put_resp = await client.put(
            f"/v1/sessions/{session_id}/agent",
            files={"bundle": ("agent.tar.gz", disallowed_bundle, "application/gzip")},
        )
        assert put_resp.status_code == 400, put_resp.text
        assert "cursor-native" in put_resp.text

        # With an allowed concrete harness_override (codex), replacing the bundle of a
        # disallowed-default custom agent (claude-sdk) succeeds because the override
        # retains precedence.
        import uuid

        from omnigent.runtime import get_agent_store
        from omnigent.server.auth import RESERVED_USER_LOCAL

        custom_id = uuid.uuid4().hex
        bundle_key = f"{custom_id}/bundle.tar.gz"
        LocalArtifactStore(str(tmp_path / "artifacts")).put(bundle_key, claude_sdk_bundle)
        custom_agent = get_agent_store().create_user_agent(
            custom_id, "override-agent", bundle_key, RESERVED_USER_LOCAL
        )
        override_created = await client.post(
            "/v1/sessions",
            json={
                "agent_id": custom_agent.id,
                "title": "override-session",
                "harness_override": "codex",
            },
        )
        assert override_created.status_code == 201, override_created.text
        override_sid = override_created.json()["id"]

        put_override_resp = await client.put(
            f"/v1/sessions/{override_sid}/agent",
            files={"bundle": ("agent.tar.gz", claude_sdk_bundle, "application/gzip")},
        )
        assert put_override_resp.status_code == 200, put_override_resp.text

        # Shared-agent bypass prevention: another session B references the same agent_id
        # without an override; session A (with allowed override=codex) cannot swap the
        # shared agent's declared harness to a newly forbidden harness ("pi").
        shared_claude_bundle = bundle_files(
            {
                "config.yaml": yaml.safe_dump(
                    {
                        "spec_version": 1,
                        "name": "shared-agent",
                        "executor": {"type": "omnigent", "config": {"harness": "claude-native"}},
                    },
                    sort_keys=False,
                ).encode()
            }
        )
        shared_pi_bundle = bundle_files(
            {
                "config.yaml": yaml.safe_dump(
                    {
                        "spec_version": 1,
                        "name": "shared-agent",
                        "executor": {"type": "omnigent", "config": {"harness": "pi"}},
                    },
                    sort_keys=False,
                ).encode()
            }
        )
        shared_id = uuid.uuid4().hex
        shared_key = f"{shared_id}/bundle.tar.gz"
        LocalArtifactStore(str(tmp_path / "artifacts")).put(shared_key, shared_claude_bundle)
        shared_agent = get_agent_store().create_user_agent(
            shared_id, "shared-agent", shared_key, RESERVED_USER_LOCAL
        )
        sess_b = await client.post(
            "/v1/sessions",
            json={"agent_id": shared_agent.id, "title": "shared-b-no-override"},
        )
        sess_a = await client.post(
            "/v1/sessions",
            json={
                "agent_id": shared_agent.id,
                "title": "shared-a-codex-override",
                "harness_override": "codex",
            },
        )
        assert sess_b.status_code == 201 and sess_a.status_code == 201
        swap_to_pi = await client.put(
            f"/v1/sessions/{sess_a.json()['id']}/agent",
            files={"bundle": ("agent.tar.gz", shared_pi_bundle, "application/gzip")},
        )
        assert swap_to_pi.status_code == 400, swap_to_pi.text
        assert "pi" in swap_to_pi.text
        # Session B still resolves to the original allowed harness (claude-native).
        from omnigent.runtime import get_conversation_store
        from omnigent.server.routes._sessions.helpers import _resolve_harness

        conv_b = get_conversation_store().get_conversation(sess_b.json()["id"])
        assert conv_b is not None
        assert _resolve_harness(conv_b) == "claude-native"


async def test_patch_continuing_scheduled_task_preserves_unresolved_auto_session(
    tmp_path: Path,
) -> None:
    """PATCH /v1/scheduled-tasks/{id} accepts switching between unresolved auto sessions.

    Both the routing candidate (codex) and the agent's declared harness
    (claude-sdk) are allowed, as an ``auto`` session needs.
    """
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    app = create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        scheduled_task_store=task_store,
        automations=True,
        default_agents_seeded=True,
        allowed_harnesses=["claude-sdk", "codex"],
        server_config={},
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        s1 = await client.post(
            "/v1/sessions",
            json={"agent_id": polly.id, "harness_override": "auto", "title": "auto-1"},
        )
        s2 = await client.post(
            "/v1/sessions",
            json={"agent_id": polly.id, "harness_override": "auto", "title": "auto-2"},
        )
        assert s1.status_code == 201 and s2.status_code == 201
        s1_id, s2_id = s1.json()["id"], s2.json()["id"]

        created = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "auto-continue-task",
                "prompt": "ping",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                "agent_id": polly.id,
                "session_mode": "continue",
                "session_id": s1_id,
            },
        )
        assert created.status_code in (200, 201), created.text
        task_id = created.json()["id"]

        patched = await client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"session_id": s2_id},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["session_id"] == s2_id
        s2_after = conversation_store.get_conversation(s2_id)
        assert s2_after is not None and s2_after.harness_override == "auto"


async def test_scheduled_source_copy_enforces_launched_agent_harness(tmp_path: Path) -> None:
    """Source-copy fires drop source.harness_override and enforce task.agent_id."""
    from omnigent.entities import MessageData, NewConversationItem, ScheduledTask
    from omnigent.server.scheduled.fire import (
        FireDeps,
        _CannotLaunchScheduledFire,
        _create_session_resources,
    )
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    app = create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        scheduled_task_store=task_store,
        automations=True,
        default_agents_seeded=True,
        allowed_harnesses=["codex", "codex-native"],
        server_config={},
    )
    polly = agent_store.get_by_name("polly")
    codex_agent = agent_store.get_by_name("codex-native-ui")
    assert polly is not None and codex_agent is not None

    fire_deps = FireDeps(
        scheduled_task_store=task_store,
        agent_store=agent_store,
        conversation_store=conversation_store,
        permission_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
        app_state=app.state,
    )

    # Direction 1 (security bypass): source has allowed override (codex) on disallowed
    # task agent (polly / claude-sdk). Because copy_model_settings=False drops the override,
    # the run would launch claude-sdk, so fire MUST reject it.
    bypass_source = conversation_store.create_conversation(
        title="src-codex-override", agent_id=polly.id, harness_override="codex"
    )
    bypass_task = ScheduledTask(
        id="task_bypass_source",
        name="bypass-source",
        prompt="run",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id=None,
        agent_id=polly.id,
        source_session_id=bypass_source.id,
        timezone="UTC",
        created_at=1,
    )
    with pytest.raises(_CannotLaunchScheduledFire) as exc:
        await _create_session_resources(fire_deps, bypass_task, labels={}, workflow=None)
    assert exc.value.error_code == "harness_not_allowed"
    assert "claude-sdk" in str(exc.value)

    # Direction 2 (no false rejection): source has disallowed override (claude-sdk) on
    # allowed task agent (codex-native-ui). Because copy_model_settings=False drops the
    # override, the copied run launches codex-native with harness_override=None and MUST succeed.
    disallowed_override_source = conversation_store.create_conversation(
        title="src-disallowed-override", agent_id=codex_agent.id, harness_override="claude-sdk"
    )
    conversation_store.append(
        disallowed_override_source.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp-done-1",
                status="completed",
                data=MessageData(
                    role="assistant",
                    agent="codex-native-ui",
                    content=[{"type": "output_text", "text": "done"}],
                ),
            )
        ],
    )
    allowed_task = ScheduledTask(
        id="task_allowed_copy",
        name="allowed-copy",
        prompt="run",
        rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        user_id=None,
        agent_id=codex_agent.id,
        source_session_id=disallowed_override_source.id,
        timezone="UTC",
        created_at=1,
    )
    copied_conv = await _create_session_resources(
        fire_deps, allowed_task, labels={}, workflow=None
    )
    assert copied_conv.agent_id == codex_agent.id
    assert copied_conv.harness_override is None


async def test_named_head_continuation_resolves_selected_sub_agent_harness(
    tmp_path: Path,
) -> None:
    """Scheduling and firing a continuation of a named-head session checks that head's harness."""
    import uuid

    import yaml

    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.scheduled.fire import FireDeps, _require_scheduled_harness_allowed
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )
    from tests._helpers.session import bundle_files

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    app = create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        scheduled_task_store=task_store,
        automations=True,
        default_agents_seeded=True,
        allowed_harnesses=["codex"],
        server_config={},
    )

    multi_head_bundle = bundle_files(
        {
            "config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "multi-head-agent",
                    "executor": {"type": "omnigent", "config": {"harness": "claude"}},
                    "sub_agents": [{"path": "agents/worker"}],
                },
                sort_keys=False,
            ).encode(),
            "agents/worker/config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "worker",
                    "executor": {"type": "omnigent", "config": {"harness": "codex"}},
                },
                sort_keys=False,
            ).encode(),
        }
    )
    agent_id = uuid.uuid4().hex
    bundle_key = f"{agent_id}/bundle.tar.gz"
    artifact_store.put(bundle_key, multi_head_bundle)
    multi_agent = agent_store.create_user_agent(
        agent_id, "multi-head-agent", bundle_key, RESERVED_USER_LOCAL
    )

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        s1 = await client.post(
            "/v1/sessions",
            json={
                "agent_id": multi_agent.id,
                "sub_agent_name": "worker",
                "title": "worker-head-1",
            },
        )
        assert s1.status_code == 201, s1.text
        s1_id = s1.json()["id"]

        s2 = await client.post(
            "/v1/sessions",
            json={
                "agent_id": multi_agent.id,
                "sub_agent_name": "worker",
                "title": "worker-head-2",
            },
        )
        assert s2.status_code == 201, s2.text
        s2_id = s2.json()["id"]

        created = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "continue-worker-head",
                "prompt": "ping",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                "agent_id": multi_agent.id,
                "session_mode": "continue",
                "session_id": s1_id,
            },
        )
        assert created.status_code in (200, 201), created.text
        task_id = created.json()["id"]

        patched = await client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"session_id": s2_id},
        )
        assert patched.status_code == 200, patched.text

    conv2 = conversation_store.get_conversation(s2_id)
    assert conv2 is not None and conv2.sub_agent_name == "worker"
    fire_deps = FireDeps(
        scheduled_task_store=task_store,
        agent_store=agent_store,
        conversation_store=conversation_store,
        permission_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
        app_state=app.state,
    )
    # Fire-time check also resolves the selected worker head (codex) and succeeds.
    await _require_scheduled_harness_allowed(fire_deps, multi_agent, conversation=conv2)

    # Head without config.harness beneath a root declaring claude-sdk inherits root's
    # harness (claude-sdk) at creation time, matching runtime _resolve_harness_impl.
    inherited_bundle = bundle_files(
        {
            "config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "inherit-root-agent",
                    "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
                    "sub_agents": [{"path": "agents/helper"}],
                },
                sort_keys=False,
            ).encode(),
            "agents/helper/config.yaml": yaml.safe_dump(
                {
                    "spec_version": 1,
                    "name": "helper",
                    "executor": {"type": "agents_sdk"},
                },
                sort_keys=False,
            ).encode(),
        }
    )
    inh_id = uuid.uuid4().hex
    inh_key = f"{inh_id}/bundle.tar.gz"
    artifact_store.put(inh_key, inherited_bundle)
    inh_agent = agent_store.create_user_agent(
        inh_id, "inherit-root-agent", inh_key, RESERVED_USER_LOCAL
    )
    # Policy only allows codex (disallows root's claude-sdk); creation must reject because
    # dispatch resolves helper to the root's claude-sdk, not agents_sdk.
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        denied_inh = await client.post(
            "/v1/sessions",
            json={
                "agent_id": inh_agent.id,
                "sub_agent_name": "helper",
                "title": "inherited-helper",
            },
        )
        assert denied_inh.status_code == 400, denied_inh.text
        assert "claude-sdk" in denied_inh.text


async def test_child_smart_routing_and_dispatch_enforce_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Child routing normalizes executor spellings and dispatch rejects disallowed harnesses."""
    import uuid

    import yaml

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes._sessions.orchestration import _dispatch_session_event_to_runner
    from omnigent.server.schemas import SessionEventInput
    from tests._helpers.session import bundle_files

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    parent = conversation_store.create_conversation(
        title="parent", agent_id=polly.id, subagent_routing_override="on"
    )
    child = conversation_store.create_conversation(
        title="child-claude-sdk",
        agent_id=polly.id,
        parent_conversation_id=parent.id,
    )
    forwarded: list[Any] = []
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (forwarded.append(req.content), httpx.Response(202, json={}))[1]
        ),
        base_url="http://runner",
    )
    try:
        # 1. Dispatch choke point rejects a non-auto child whose resolved harness (claude-sdk)
        # is excluded by the active allowlist before reaching the runner.
        with pytest.raises(OmnigentError) as exc:
            await _dispatch_session_event_to_runner(
                child.id,
                child,
                SessionEventInput(
                    type="message",
                    data={"role": "user", "content": [{"type": "input_text", "text": "go"}]},
                ),
                conversation_store,
                runner_client,
                agent_name=polly.name,
                file_store=file_store,
                artifact_store=artifact_store,
                allowed_harnesses=frozenset({"codex"}),
            )
        assert exc.value.code == ErrorCode.INVALID_INPUT
        assert "claude-sdk" in exc.value.message
        assert forwarded == []

        # 2. An allowed child declaring executor.type='claude_sdk' (no explicit config.harness)
        # passes both the initial dispatch guard AND child-routing candidate filtering under
        # allowed_harnesses={'claude-sdk'}.
        sdk_bundle = bundle_files(
            {
                "config.yaml": yaml.safe_dump(
                    {
                        "spec_version": 1,
                        "name": "legacy-sdk-child",
                        "executor": {"type": "claude_sdk"},
                    },
                    sort_keys=False,
                ).encode()
            }
        )
        sdk_id = uuid.uuid4().hex
        sdk_key = f"{sdk_id}/bundle.tar.gz"
        artifact_store.put(sdk_key, sdk_bundle)
        sdk_agent = agent_store.create_user_agent(
            sdk_id, "legacy-sdk-child", sdk_key, RESERVED_USER_LOCAL
        )
        sdk_child = conversation_store.create_conversation(
            title="child-legacy-sdk",
            agent_id=sdk_agent.id,
            parent_conversation_id=parent.id,
        )
        seen_candidates: list[Any] = []

        async def _fake_child_route(*_a: Any, **kw: Any):
            seen_candidates.append(kw.get("harness_candidates"))
            return "claude-sdk", "claude-sonnet-4-5", None, None

        monkeypatch.setattr(
            "omnigent.server.smart_routing.route_session_harness", _fake_child_route
        )
        res = await _dispatch_session_event_to_runner(
            sdk_child.id,
            sdk_child,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "route me"}]},
            ),
            conversation_store,
            runner_client,
            agent_name=sdk_agent.name,
            file_store=file_store,
            artifact_store=artifact_store,
            allowed_harnesses=frozenset({"claude-sdk"}),
        )
        assert res.item_id is not None
        assert seen_candidates == [("claude_sdk",)]
        assert len(forwarded) == 1
    finally:
        await runner_client.aclose()


async def test_wrapper_label_cannot_bypass_allowed_harnesses(tmp_path: Path) -> None:
    """Caller-supplied omnigent.wrapper labels cannot select a disallowed native runtime."""
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.native.native_coding_agents import (
        CLAUDE_NATIVE_CODING_AGENT,
        CURSOR_NATIVE_CODING_AGENT,
    )
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions.orchestration import _dispatch_session_event_to_runner
    from omnigent.server.schemas import SessionEventInput

    app = _build_app(tmp_path, allowed_harnesses=["claude-sdk"])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}

        # 1. Forged omnigent.wrapper label on JSON session creation is rejected with 400.
        forged_create = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agents["polly"],
                "title": "forged-wrapper-create",
                "labels": {"omnigent.wrapper": CLAUDE_NATIVE_CODING_AGENT.wrapper_label},
            },
        )
        assert forged_create.status_code == 400, forged_create.text
        assert "claude-native" in forged_create.text

        # 2. Valid SDK session creation succeeds, then PATCH labels trying to add a
        # disallowed omnigent.wrapper label is rejected with 400.
        ok_create = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "title": "sdk-session"},
        )
        assert ok_create.status_code == 201, ok_create.text
        sid = ok_create.json()["id"]

        forged_patch = await client.patch(
            f"/v1/sessions/{sid}",
            json={"labels": {"omnigent.wrapper": CURSOR_NATIVE_CODING_AGENT.wrapper_label}},
        )
        assert forged_patch.status_code == 400, forged_patch.text
        assert "cursor-native" in forged_patch.text

        # 3. Even if a stored row carries a disallowed omnigent.wrapper label,
        # dispatch rejects it before touching the runner.
        conv_store = get_conversation_store()
        conv_store.set_labels(sid, {"omnigent.wrapper": CURSOR_NATIVE_CODING_AGENT.wrapper_label})
        conv = conv_store.get_conversation(sid)
        assert conv is not None
        forwarded: list[Any] = []
        runner_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda req: (forwarded.append(req.content), httpx.Response(202, json={}))[1]
            ),
            base_url="http://runner",
        )
        try:
            with pytest.raises(OmnigentError) as exc:
                await _dispatch_session_event_to_runner(
                    sid,
                    conv,
                    SessionEventInput(
                        type="message",
                        data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
                    ),
                    conv_store,
                    runner_client,
                    agent_name="polly",
                    file_store=None,
                    artifact_store=None,
                    allowed_harnesses=frozenset({"claude-sdk"}),
                )
            assert exc.value.code == ErrorCode.INVALID_INPUT
            assert "cursor-native" in exc.value.message
            assert forwarded == []
        finally:
            await runner_client.aclose()


async def test_skill_slash_command_enforces_allowlist_for_concrete_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Skill slash commands enforce allowed_harnesses for concrete harnesses too."""
    from omnigent.runtime import get_conversation_store

    state: dict[str, Any] = {"allowed": ["claude-sdk"]}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    forwarded: list[Any] = []
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (forwarded.append(req.content), httpx.Response(202, json={}))[1]
        ),
        base_url="http://runner",
    )

    async def _fake_get_runner_client(*_a: Any, **_kw: Any) -> httpx.AsyncClient:
        return runner_client

    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._get_runner_client",
        _fake_get_runner_client,
    )
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            created = await client.post(
                "/v1/sessions",
                json={"agent_id": agents["polly"], "title": "skill-concrete"},
            )
            assert created.status_code == 201, created.text
            sid = created.json()["id"]

            # Tighten dynamic policy so claude-sdk is no longer allowed.
            state["allowed"] = ["codex"]
            slash_resp = await client.post(
                f"/v1/sessions/{sid}/events",
                json={"type": "slash_command", "data": {"name": "demo-skill", "arguments": ""}},
            )
            assert slash_resp.status_code == 400, slash_resp.text
            assert "claude-sdk" in slash_resp.text
            items = get_conversation_store().list_items(sid).data
            assert items == []
            assert forwarded == []
    finally:
        await runner_client.aclose()


async def test_image_only_auto_preflight_is_read_only_when_startup_claim_fails(
    tmp_path: Path,
) -> None:
    """An unclaimed image-only startup input must not clear harness_override='auto'."""
    from omnigent.server.routes._sessions.orchestration import _dispatch_session_event_to_runner
    from omnigent.server.schemas import SessionEventInput

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    conv = conversation_store.create_conversation(
        title="unclaimed-auto", agent_id=polly.id, harness_override="auto"
    )

    class _CancelledStartupInput:
        input_id = "pending-cancelled-1"

        async def claim(self, *_a: Any, **_kw: Any) -> bool:
            return False

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(202, json={})),
        base_url="http://runner",
    )
    try:
        res = await _dispatch_session_event_to_runner(
            conv.id,
            conv,
            SessionEventInput(
                type="message",
                data={
                    "role": "user",
                    "content": [
                        {"type": "input_image", "image_url": "data:image/png;base64,AA=="}
                    ],
                },
            ),
            conversation_store,
            runner_client,
            agent_name=polly.name,
            file_store=file_store,
            artifact_store=artifact_store,
            startup_input=_CancelledStartupInput(),  # type: ignore[arg-type]
            allowed_harnesses=frozenset({"claude-sdk"}),
        )
        assert res.accepted is False
        after = conversation_store.get_conversation(conv.id)
        assert after is not None and after.harness_override == "auto"
    finally:
        await runner_client.aclose()


async def test_allowed_override_cannot_admit_disallowed_native_wrapper_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disallowed native-wrapper agents with allowed overrides fail before worktree/fork."""
    state: dict[str, Any] = {"allowed": ["codex-native"]}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    worktree_calls: list[Any] = []
    monkeypatch.setattr(
        "omnigent.server.routes._host_worktree.create_worktree_on_host",
        lambda *_a, **_kw: worktree_calls.append(1),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        resp = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agents["cursor-native-ui"],
                "harness_override": "codex-native",
                "title": "conflicting-wrapper-override",
            },
        )
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["code"] == "invalid_input"
        assert "cursor-native" in resp.text
        assert worktree_calls == []
        sessions = (await client.get("/v1/sessions")).json()["data"]
        assert sessions == []

        # Fork admission: a pre-existing source created while unrestricted with a
        # cursor-native wrapper + codex-native override must be rejected on same-agent fork
        # after tightening policy to codex-native only.
        state["allowed"] = None
        unrestricted_src = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agents["cursor-native-ui"],
                "harness_override": "codex-native",
                "title": "pre-existing-conflicting-source",
            },
        )
        assert unrestricted_src.status_code == 201, unrestricted_src.text
        src_id = unrestricted_src.json()["id"]
        # Create now labels the wrapper from the selected harness, so stamp the stored
        # cursor wrapper a pre-existing source carries.
        from omnigent._wrapper_labels import CURSOR_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
        from omnigent.runtime import get_conversation_store

        get_conversation_store().set_labels(
            src_id, {WRAPPER_LABEL_KEY: CURSOR_NATIVE_WRAPPER_VALUE}
        )

        state["allowed"] = ["codex-native"]
        fork_resp = await client.post(f"/v1/sessions/{src_id}/fork", json={})
        assert fork_resp.status_code == 400, fork_resp.text
        assert "cursor-native" in fork_resp.text


async def test_dispatch_resolves_session_harness_once_per_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An active allowlist adds exactly one harness resolution to a message dispatch."""
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.schemas import SessionEventInput

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None

    real_resolve = orchestration._resolve_harness
    calls: list[str] = []

    def _counting_resolve(conv: Any, *args: Any, **kwargs: Any) -> str | None:
        calls.append(conv.id)
        return real_resolve(conv, *args, **kwargs)

    monkeypatch.setattr(orchestration, "_resolve_harness", _counting_resolve)

    forwarded: list[bytes] = []
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (
                forwarded.append(req.content) or httpx.Response(200, json={"status": "accepted"})
            )
        ),
        base_url="http://runner",
    )
    event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "hello"}]},
    )

    async def _dispatch_count(allowed: frozenset[str] | None) -> int:
        conv = conversation_store.create_conversation(title="concrete", agent_id=polly.id)
        before = len(calls)
        res = await orchestration._dispatch_session_event_to_runner(
            conv.id,
            conv,
            event,
            conversation_store,
            runner_client,
            agent_name=polly.name,
            file_store=file_store,
            artifact_store=artifact_store,
            allowed_harnesses=allowed,
        )
        assert res.item_id is not None
        return len(calls) - before

    try:
        probe = conversation_store.create_conversation(title="probe", agent_id=polly.id)
        polly_harness = real_resolve(probe)
        allowed = parse_allowed_harnesses([polly_harness])
        assert allowed

        unrestricted = await _dispatch_count(None)
        restricted = await _dispatch_count(allowed)
    finally:
        await runner_client.aclose()

    assert len(forwarded) == 2
    assert restricted - unrestricted == 1, (unrestricted, restricted)


async def test_scheduled_harness_check_reads_agent_only_when_allowlist_active(
    tmp_path: Path,
) -> None:
    """The fire-time check does no agent-store read on an unrestricted server."""
    from omnigent.server.scheduled.fire import (
        FireDeps,
        _CannotLaunchScheduledFire,
        _require_scheduled_harness_allowed,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)

    class _CountingAgentStore:
        def __init__(self) -> None:
            self.get_calls: list[str] = []

        def get(self, agent_id: str) -> Any:
            self.get_calls.append(agent_id)
            return agent_store.get(agent_id)

        def __getattr__(self, name: str) -> Any:
            return getattr(agent_store, name)

    counting_store = _CountingAgentStore()
    policy: dict[str, Any] = {"value": None}
    state = type("_State", (), {"allowed_harnesses": staticmethod(lambda: policy["value"])})()
    fire_deps = FireDeps(
        scheduled_task_store=None,  # type: ignore[arg-type]
        agent_store=counting_store,  # type: ignore[arg-type]
        conversation_store=conversation_store,
        permission_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
        app_state=state,
    )
    cursor = agent_store.get_by_name("cursor-native-ui")
    codex = agent_store.get_by_name("codex-native-ui")
    assert cursor is not None and codex is not None

    # Unrestricted: returns without touching the agent store.
    await _require_scheduled_harness_allowed(fire_deps, None, agent_id=cursor.id)
    assert counting_store.get_calls == []

    # Restricted: loads the task's agent once and rejects a disallowed harness...
    policy["value"] = ["claude-native", "codex-native"]
    with pytest.raises(_CannotLaunchScheduledFire) as exc:
        await _require_scheduled_harness_allowed(fire_deps, None, agent_id=cursor.id)
    assert exc.value.error_code == "harness_not_allowed"
    assert counting_store.get_calls == [cursor.id]

    # ...and admits an allowed one.
    await _require_scheduled_harness_allowed(fire_deps, None, agent_id=codex.id)
    assert counting_store.get_calls == [cursor.id, codex.id]


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(
            {
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            },
            id="message",
        ),
        pytest.param(
            {"type": "slash_command", "data": {"name": "demo-skill", "arguments": ""}},
            id="skill",
        ),
        pytest.param({"type": "compact", "data": {}}, id="compact"),
        pytest.param({"type": "retry_session", "data": {}}, id="retry"),
    ],
)
async def test_tightened_policy_refuses_events_before_any_runner_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: dict[str, Any]
) -> None:
    """Execution-bearing events are refused before the route reaches a runner.

    The session is created while the policy is unrestricted, then the policy
    tightens. No runner lookup, wake or initialization may happen before the
    refusal, and nothing is written to the session.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes.sessions import routes_events

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    runner_lookups: list[str] = []
    initializations: list[str] = []
    forwarded: list[bytes] = []
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (forwarded.append(req.content), httpx.Response(202, json={}))[1]
        ),
        base_url="http://runner",
    )

    async def _recording_get_runner_client(session_id: str, *_a: Any, **_kw: Any) -> Any:
        runner_lookups.append(session_id)
        return runner_client

    real_init = routes_events._ensure_runner_session_initialized

    async def _spy_init(*args: Any, **kwargs: Any) -> Any:
        initializations.append("init")
        return await real_init(*args, **kwargs)

    monkeypatch.setattr(routes_events, "_get_runner_client", _recording_get_runner_client)
    monkeypatch.setattr(routes_events, "_ensure_runner_session_initialized", _spy_init)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            created = await client.post(
                "/v1/sessions", json={"agent_id": agents["polly"], "title": "tightened"}
            )
            assert created.status_code == 201, created.text
            sid = created.json()["id"]
            items_before = get_conversation_store().list_items(sid).data
            conv_before = get_conversation_store().get_conversation(sid)
            runner_lookups.clear()
            initializations.clear()

            state["allowed"] = ["codex"]
            resp = await client.post(f"/v1/sessions/{sid}/events", json=event)

            assert resp.status_code == 400, resp.text
            assert "claude-sdk" in resp.text
            assert runner_lookups == []
            assert initializations == []
            assert forwarded == []
            assert get_conversation_store().list_items(sid).data == items_before
            conv_after = get_conversation_store().get_conversation(sid)
            assert conv_before is not None and conv_after is not None
            assert conv_after == conv_before

            # Stop and interrupt stay available under the tightened policy.
            interrupted = await client.post(
                f"/v1/sessions/{sid}/events", json={"type": "interrupt", "data": {}}
            )
            assert "harness allowlist" not in interrupted.text, interrupted.text
            assert "not allowed on this server" not in interrupted.text, interrupted.text
    finally:
        await runner_client.aclose()


async def test_tightened_policy_refuses_closed_side_chat_retry_before_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retrying a Codex side chat checks it and its parent before the parent is resumed."""
    from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions.common import (
        _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
        _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    )
    from omnigent.server.routes.sessions import routes_events

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    runner_lookups: list[str] = []

    async def _recording_get_runner_client(session_id: str, *_a: Any, **_kw: Any) -> Any:
        runner_lookups.append(session_id)
        return None

    monkeypatch.setattr(routes_events, "_get_runner_client", _recording_get_runner_client)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        parent = await client.post(
            "/v1/sessions", json={"agent_id": agents["codex-native-ui"], "title": "parent"}
        )
        assert parent.status_code == 201, parent.text
        parent_id = parent.json()["id"]
        store = get_conversation_store()
        child = store.create_conversation(
            title="side chat",
            kind="sub_agent",
            parent_conversation_id=parent_id,
            agent_id=agents["codex-native-ui"],
            labels={
                WRAPPER_LABEL_KEY: _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
                _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: "thread_side",
                "omnigent.codex_native.agent_nickname": "Side chat",
            },
        )
        runner_lookups.clear()

        state["allowed"] = ["claude-native"]
        resp = await client.post(
            f"/v1/sessions/{child.id}/events", json={"type": "retry_session", "data": {}}
        )

        assert resp.status_code == 400, resp.text
        assert "codex-native" in resp.text
        assert runner_lookups == []
        child_after = store.get_conversation(child.id)
        assert child_after is not None and child_after.labels == child.labels


async def test_auto_session_needs_its_declared_harness_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``auto`` session needs its declared harness allowed, not only a routing candidate.

    Runner initialization launches the declared harness before routing runs, so
    an allowed candidate alone must not admit the session.
    """
    from omnigent.runtime import get_agent_cache, get_agent_store, get_conversation_store
    from omnigent.server.routes.sessions import routes_events
    from omnigent.server.scheduled.fire import (
        FireDeps,
        _CannotLaunchScheduledFire,
        _require_scheduled_harness_allowed,
    )

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    runner_lookups: list[str] = []
    initializations: list[str] = []

    async def _recording_get_runner_client(session_id: str, *_a: Any, **_kw: Any) -> Any:
        runner_lookups.append(session_id)
        return None

    real_init = routes_events._ensure_runner_session_initialized

    async def _spy_init(*args: Any, **kwargs: Any) -> Any:
        initializations.append("init")
        return await real_init(*args, **kwargs)

    monkeypatch.setattr(routes_events, "_get_runner_client", _recording_get_runner_client)
    monkeypatch.setattr(routes_events, "_ensure_runner_session_initialized", _spy_init)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        # Created while unrestricted: polly declares claude-sdk and routes auto.
        created = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "auto", "title": "auto"},
        )
        assert created.status_code == 201, created.text
        sid = created.json()["id"]

        # codex is an allowed routing candidate; the declared claude-sdk is not.
        state["allowed"] = ["codex"]
        denied_create = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "auto", "title": "auto-2"},
        )
        assert denied_create.status_code == 400, denied_create.text
        assert "claude-sdk" in denied_create.text

        items_before = get_conversation_store().list_items(sid).data
        runner_lookups.clear()
        initializations.clear()
        message = await client.post(
            f"/v1/sessions/{sid}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
            },
        )
        assert message.status_code == 400, message.text
        assert "claude-sdk" in message.text
        assert runner_lookups == []
        assert initializations == []
        assert get_conversation_store().list_items(sid).data == items_before

        # A continuing automation's fire applies the same rule.
        conv = get_conversation_store().get_conversation(sid)
        assert conv is not None and conv.harness_override == "auto"
        fire_deps = FireDeps(
            scheduled_task_store=None,  # type: ignore[arg-type]
            agent_store=get_agent_store(),
            conversation_store=get_conversation_store(),
            permission_store=None,
            host_store=None,
            host_registry=None,
            agent_cache=get_agent_cache(),
            file_store=None,  # type: ignore[arg-type]
            artifact_store=None,  # type: ignore[arg-type]
            app_state=app.state,
        )
        with pytest.raises(_CannotLaunchScheduledFire) as exc:
            await _require_scheduled_harness_allowed(fire_deps, None, conversation=conv)
        assert exc.value.error_code == "harness_not_allowed"

        # With the declared harness allowed as well, the auto session is admitted.
        state["allowed"] = ["claude-sdk", "codex"]
        await _require_scheduled_harness_allowed(fire_deps, None, conversation=conv)


async def test_patch_checks_continuation_scope_before_reading_its_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PATCH refuses an out-of-scope continuation target with the masked 404, not a harness 400."""
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes import scheduled_tasks
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    task_store = SqlAlchemyScheduledTaskStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    policy: dict[str, Any] = {"value": None}
    app = create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        scheduled_task_store=task_store,
        automations=True,
        default_agents_seeded=True,
        allowed_harnesses=lambda: policy["value"],
        server_config={},
    )
    out_of_scope: set[str] = set()

    async def _scope(_request: Any, session_id: str, *_a: Any, **_kw: Any) -> None:
        if session_id in out_of_scope:
            raise OmnigentError("Session not found", code=ErrorCode.NOT_FOUND)

    monkeypatch.setattr(scheduled_tasks, "require_session_scope", _scope)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        in_scope = await client.post(
            "/v1/sessions", json={"agent_id": agents["codex-native-ui"], "title": "in"}
        )
        hidden = await client.post(
            "/v1/sessions", json={"agent_id": agents["cursor-native-ui"], "title": "hidden"}
        )
        assert in_scope.status_code == 201 and hidden.status_code == 201
        hidden_id = hidden.json()["id"]
        created = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "continue-in-scope",
                "prompt": "ping",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                "agent_id": agents["codex-native-ui"],
                "session_mode": "continue",
                "session_id": in_scope.json()["id"],
            },
        )
        assert created.status_code in (200, 201), created.text
        task_id = created.json()["id"]

        policy["value"] = ["codex-native"]
        out_of_scope.add(hidden_id)
        patched = await client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"session_id": hidden_id, "agent_id": agents["cursor-native-ui"]},
        )
        assert patched.status_code == 404, patched.text
        assert "cursor" not in patched.text


async def test_message_admission_reads_the_agent_row_no_extra_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An active allowlist adds no agent-row read to an ordinary message."""
    from omnigent.server.routes.sessions import routes_events

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(202, json={})),
        base_url="http://runner",
    )

    async def _fake_get_runner_client(*_a: Any, **_kw: Any) -> httpx.AsyncClient:
        return runner_client

    monkeypatch.setattr(routes_events, "_get_runner_client", _fake_get_runner_client)
    reads: list[str] = []
    real_get = SqlAlchemyAgentStore.get

    def _counting_get(self: SqlAlchemyAgentStore, agent_id: str) -> Any:
        reads.append(agent_id)
        return real_get(self, agent_id)

    monkeypatch.setattr(SqlAlchemyAgentStore, "get", _counting_get)
    transport = httpx.ASGITransport(app=app)
    message = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    }
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            created = await client.post(
                "/v1/sessions", json={"agent_id": agents["polly"], "title": "reads"}
            )
            assert created.status_code == 201, created.text
            sid = created.json()["id"]

            async def _reads_for_one_message() -> tuple[int, int]:
                before = len(reads)
                resp = await client.post(f"/v1/sessions/{sid}/events", json=message)
                return len(reads) - before, resp.status_code

            await _reads_for_one_message()  # first message seeds the title
            unrestricted = await _reads_for_one_message()
            state["allowed"] = ["claude-sdk"]
            restricted = await _reads_for_one_message()
    finally:
        await runner_client.aclose()

    assert restricted[1] == unrestricted[1], (unrestricted, restricted)
    assert restricted[0] == unrestricted[0], (unrestricted, restricted)


async def test_tightened_policy_refuses_runner_bind_and_model_wake_before_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PATCH that would launch the session's harness is refused before any runner init.

    Binding a runner and a live model change both reach runner initialization.
    Clearing the runner and metadata edits stay available.
    """
    from unittest.mock import AsyncMock

    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    init_posts: list[str] = []

    def _record(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/v1/sessions":
            init_posts.append(req.url.path)
        return httpx.Response(201, json={"status": "initialized"})

    runner = httpx.AsyncClient(transport=httpx.MockTransport(_record), base_url="http://runner")
    monkeypatch.setattr(sessions_module, "_ensure_runner_relay_ready", AsyncMock())
    monkeypatch.setattr(
        sessions_module, "_registered_runner_id", lambda _router, raw, *, user_id=None: raw
    )
    monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=runner))
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            created = await client.post(
                "/v1/sessions", json={"agent_id": agents["polly"], "title": "bind"}
            )
            assert created.status_code == 201, created.text
            sid = created.json()["id"]
            store = get_conversation_store()
            before = store.get_conversation(sid)
            assert before is not None
            init_posts.clear()

            state["allowed"] = ["codex"]
            bound = await client.patch(f"/v1/sessions/{sid}", json={"runner_id": "runner_bound"})
            assert bound.status_code == 400, bound.text
            assert "claude-sdk" in bound.text
            model = await client.patch(f"/v1/sessions/{sid}", json={"model_override": "default"})
            assert model.status_code == 400, model.text
            assert "claude-sdk" in model.text
            assert init_posts == []
            after = store.get_conversation(sid)
            assert after is not None and after.runner_id == before.runner_id

            renamed = await client.patch(f"/v1/sessions/{sid}", json={"title": "renamed"})
            assert renamed.status_code == 200, renamed.text
            cleared = await client.patch(f"/v1/sessions/{sid}", json={"runner_id": ""})
            assert "not allowed on this server" not in cleared.text, cleared.text

            # With the session's harness allowed again, the bind initializes the runner.
            state["allowed"] = ["claude-sdk", "codex"]
            rebound = await client.patch(f"/v1/sessions/{sid}", json={"runner_id": "runner_bound"})
            assert rebound.status_code == 200, rebound.text
            assert init_posts, "an allowed bind still initializes the runner"
    finally:
        await runner.aclose()


@pytest.mark.parametrize(
    "event",
    [
        pytest.param(
            {"type": "slash_command", "data": {"name": "demo-skill", "arguments": ""}},
            id="skill",
        ),
    ],
)
async def test_allowed_event_reads_agent_no_more_than_unrestricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: dict[str, Any]
) -> None:
    """An allowed skill or session message reads the session's agent row no more than unrestricted.

    Each arm uses its own fresh session so the second arm never lands on a turn already in flight.
    """
    from omnigent.server.routes.sessions import routes_events

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    forwarded: list[bytes] = []

    def _runner_answer(req: httpx.Request) -> httpx.Response:
        forwarded.append(req.content)
        if req.url.path.endswith("/skills/resolve"):
            return httpx.Response(200, json={"meta_text": "<skill>demo-skill</skill>"})
        return httpx.Response(202, json={})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_answer), base_url="http://runner"
    )

    async def _fake_get_runner_client(*_a: Any, **_kw: Any) -> httpx.AsyncClient:
        return runner_client

    monkeypatch.setattr(routes_events, "_get_runner_client", _fake_get_runner_client)
    reads: list[str] = []
    real_get = SqlAlchemyAgentStore.get

    def _counting_get(self: SqlAlchemyAgentStore, agent_id: str) -> Any:
        reads.append(agent_id)
        return real_get(self, agent_id)

    monkeypatch.setattr(SqlAlchemyAgentStore, "get", _counting_get)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}

            async def _reads_for_one_event(title: str) -> tuple[int, int, str]:
                created = await client.post(
                    "/v1/sessions", json={"agent_id": agents["polly"], "title": title}
                )
                assert created.status_code == 201, created.text
                before = len(reads)
                resp = await client.post(f"/v1/sessions/{created.json()['id']}/events", json=event)
                return len(reads) - before, resp.status_code, resp.text

            unrestricted = await _reads_for_one_event("unrestricted")
            state["allowed"] = ["claude-sdk"]
            restricted = await _reads_for_one_event("restricted")
    finally:
        await runner_client.aclose()

    assert unrestricted[1] < 300, unrestricted
    assert restricted[1] < 300, restricted
    assert len(forwarded) >= 2, forwarded
    assert restricted[0] <= unrestricted[0], (unrestricted, restricted)


async def test_allowed_codex_side_chat_reads_parent_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An allowed message to an open, runner-bound Codex side chat reads its parent once."""
    from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions.common import (
        _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
        _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    )
    from omnigent.server.routes.sessions import routes_events

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(202, json={})),
        base_url="http://runner",
    )

    async def _fake_get_runner_client(*_a: Any, **_kw: Any) -> httpx.AsyncClient:
        return runner_client

    monkeypatch.setattr(routes_events, "_get_runner_client", _fake_get_runner_client)

    async def _relay_ready(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(routes_events, "_ensure_runner_relay_ready", _relay_ready)
    watched: dict[str, str] = {}
    parent_reads: list[str] = []
    real_get_conversation = SqlAlchemyConversationStore.get_conversation

    def _counting_get_conversation(self: Any, conversation_id: str, *a: Any, **kw: Any) -> Any:
        if conversation_id == watched.get("parent_id"):
            parent_reads.append(conversation_id)
        return real_get_conversation(self, conversation_id, *a, **kw)

    monkeypatch.setattr(
        SqlAlchemyConversationStore, "get_conversation", _counting_get_conversation
    )
    agent_reads: list[str] = []
    real_agent_get = SqlAlchemyAgentStore.get

    def _counting_agent_get(self: Any, agent_id: str, *a: Any, **kw: Any) -> Any:
        if agent_id == watched.get("agent_id"):
            agent_reads.append(agent_id)
        return real_agent_get(self, agent_id, *a, **kw)

    monkeypatch.setattr(SqlAlchemyAgentStore, "get", _counting_agent_get)
    transport = httpx.ASGITransport(app=app)
    message = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "follow up"}]},
    }

    async def _parent_reads_for_one_message(
        client: httpx.AsyncClient, store: Any
    ) -> tuple[int, int]:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        parent = await client.post(
            "/v1/sessions", json={"agent_id": agents["codex-native-ui"], "title": "parent"}
        )
        assert parent.status_code == 201, parent.text
        parent_id = parent.json()["id"]
        store.set_runner_id(parent_id, "runner_side")
        child = store.create_conversation(
            title="side chat",
            kind="sub_agent",
            parent_conversation_id=parent_id,
            agent_id=agents["codex-native-ui"],
            labels={
                WRAPPER_LABEL_KEY: _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
                _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: "thread_side",
                "omnigent.codex_native.agent_nickname": "Side chat",
            },
        )
        store.set_runner_id(child.id, "runner_side")
        # A child without a display name schedules its own background summary, which reads
        # the parent on another task; name it so the count covers only this request.
        store.set_task_summary(child.id, "Side chat")
        watched["parent_id"] = parent_id
        watched["agent_id"] = agents["codex-native-ui"]
        before = len(parent_reads)
        agents_before = len(agent_reads)
        resp = await client.post(f"/v1/sessions/{child.id}/events", json=message)
        assert resp.status_code < 300, resp.text
        return len(parent_reads) - before, len(agent_reads) - agents_before

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            store = get_conversation_store()
            unrestricted, unrestricted_agent = await _parent_reads_for_one_message(client, store)
            state["allowed"] = ["codex-native"]
            restricted, restricted_agent = await _parent_reads_for_one_message(client, store)
    finally:
        await runner_client.aclose()

    assert unrestricted == 1, unrestricted
    assert restricted == unrestricted, (unrestricted, restricted)
    # Parent and side chat share the agent: admitting the parent reuses the row the
    # message already loaded instead of reading it again.
    assert restricted_agent == unrestricted_agent, (unrestricted_agent, restricted_agent)


@pytest.mark.parametrize("recovery", ["closed", "unbound"])
async def test_allowed_codex_side_chat_recovery_reads_parent_no_more_than_unrestricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovery: str
) -> None:
    """Recovering a closed or unbound Codex side chat reuses the parent admission read."""
    import json
    from unittest.mock import AsyncMock

    from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
    from omnigent.host.frames import CAP_CODEX_SIDE_CHAT_RESUME
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.common import (
        _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY,
        _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
    )
    from omnigent.server.routes.sessions import routes_events
    from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
    from tests.server.helpers import register_test_runner

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    register_test_runner(app, "runner_live", capabilities=[CAP_CODEX_SIDE_CHAT_RESUME])
    forwarded: list[dict[str, Any]] = []

    def _runner_answer(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content)
        forwarded.append(payload)
        if payload.get("type") == "codex_side_chat_resume":
            return httpx.Response(200, json={"resumed": True})
        return httpx.Response(202, json={})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_answer), base_url="http://runner"
    )

    async def _source_connected(*, conv: Any, **_kw: Any) -> tuple[httpx.AsyncClient, Any]:
        return runner_client, conv

    monkeypatch.setattr(orchestration, "ensure_runner_connected", _source_connected)
    monkeypatch.setattr(
        sessions_module, "_get_runner_client", AsyncMock(return_value=runner_client)
    )
    monkeypatch.setattr(routes_events, "_get_runner_client", AsyncMock(return_value=runner_client))
    monkeypatch.setattr(
        routes_events, "_ensure_runner_session_initialized", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(routes_events, "_ensure_runner_relay_ready", AsyncMock())
    watched: dict[str, str] = {}
    parent_reads: list[str] = []
    real_get_conversation = SqlAlchemyConversationStore.get_conversation

    def _counting_get_conversation(self: Any, conversation_id: str, *a: Any, **kw: Any) -> Any:
        if conversation_id == watched.get("parent_id"):
            parent_reads.append(conversation_id)
        return real_get_conversation(self, conversation_id, *a, **kw)

    monkeypatch.setattr(
        SqlAlchemyConversationStore, "get_conversation", _counting_get_conversation
    )
    message = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "follow up"}]},
    }

    async def _parent_reads_for_one_recovery(client: httpx.AsyncClient, store: Any) -> int:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        parent = await client.post(
            "/v1/sessions", json={"agent_id": agents["codex-native-ui"], "title": "parent"}
        )
        assert parent.status_code == 201, parent.text
        parent_id = parent.json()["id"]
        store.set_runner_id(parent_id, "runner_live")
        labels = {
            WRAPPER_LABEL_KEY: _CODEX_NATIVE_SUBAGENT_WRAPPER_LABEL_VALUE,
            _CODEX_NATIVE_SUBAGENT_THREAD_ID_LABEL_KEY: "thread_side",
            "omnigent.codex_native.agent_nickname": "Side chat",
        }
        if recovery == "closed":
            labels[CLOSED_LABEL_KEY] = CLOSED_LABEL_VALUE
        child = store.create_conversation(
            title="side chat",
            kind="sub_agent",
            parent_conversation_id=parent_id,
            agent_id=agents["codex-native-ui"],
            labels=labels,
        )
        if recovery == "closed":
            store.set_runner_id(child.id, "runner_live")
        store.set_task_summary(child.id, "Side chat")
        watched["parent_id"] = parent_id
        forwarded.clear()
        before = len(parent_reads)
        resp = await client.post(f"/v1/sessions/{child.id}/events", json=message)
        assert resp.status_code == 202, resp.text
        resume = {"type": "codex_side_chat_resume", "codex_side_session_id": child.id}
        assert forwarded.count(resume) == 1, forwarded
        assert forwarded[-1]["codex_side_thread_id"] == "thread_side", forwarded
        assert forwarded[-1]["content"][0]["text"] == "follow up", forwarded
        recovered = store.get_conversation(child.id)
        assert recovered.runner_id == "runner_live"
        assert CLOSED_LABEL_KEY not in recovered.labels
        return len(parent_reads) - before

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            store = get_conversation_store()
            unrestricted = await _parent_reads_for_one_recovery(client, store)
            state["allowed"] = ["codex-native"]
            restricted = await _parent_reads_for_one_recovery(client, store)
    finally:
        await runner_client.aclose()

    assert restricted <= unrestricted, (unrestricted, restricted)


def _replacement_tree_bundle(*worker_harnesses: str) -> bytes:
    """Build a bundle whose root uses claude-native and declares one worker per harness given."""
    import yaml

    from tests._helpers.session import bundle_files

    files: dict[str, bytes] = {
        "config.yaml": yaml.safe_dump(
            {
                "spec_version": 1,
                "name": "tree-swap-agent",
                "executor": {"type": "omnigent", "config": {"harness": "claude-native"}},
                "sub_agents": [
                    {"path": f"agents/worker{index}"} for index in range(len(worker_harnesses))
                ],
            },
            sort_keys=False,
        ).encode()
    }
    for index, harness in enumerate(worker_harnesses):
        files[f"agents/worker{index}/config.yaml"] = yaml.safe_dump(
            {
                "spec_version": 1,
                "name": f"worker{index}",
                "executor": {"type": "omnigent", "config": {"harness": harness}},
            },
            sort_keys=False,
        ).encode()
    return bundle_files(files)


async def _session_with_tree_bundle(client: httpx.AsyncClient, bundle: bytes) -> str:
    import json

    created = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({"title": "tree-swap"})},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert created.status_code == 201, created.text
    return created.json()["session_id"]


async def test_replacement_tree_walk_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sub-agent harness checks for a bundle replacement run in a worker thread, not the loop."""
    import asyncio

    from omnigent.server import server_config

    app = _build_app(tmp_path, allowed_harnesses=["claude-native", "codex"])
    real_effective_spec_harness = server_config.effective_spec_harness
    sub_agent_walks_on_loop: list[bool] = []

    def _recording_effective_spec_harness(
        node: Any, root_spec: Any = None, *a: Any, **kw: Any
    ) -> Any:
        if node is not root_spec:
            try:
                asyncio.get_running_loop()
                sub_agent_walks_on_loop.append(True)
            except RuntimeError:
                sub_agent_walks_on_loop.append(False)
        return real_effective_spec_harness(node, root_spec, *a, **kw)

    monkeypatch.setattr(server_config, "effective_spec_harness", _recording_effective_spec_harness)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        session_id = await _session_with_tree_bundle(client, _replacement_tree_bundle())
        put_resp = await client.put(
            f"/v1/sessions/{session_id}/agent",
            files={
                "bundle": (
                    "agent.tar.gz",
                    _replacement_tree_bundle("claude-native", "codex"),
                    "application/gzip",
                )
            },
        )
    assert put_resp.status_code == 200, put_resp.text
    assert len(sub_agent_walks_on_loop) == 2, sub_agent_walks_on_loop
    assert sub_agent_walks_on_loop == [False, False], sub_agent_walks_on_loop


async def test_oversized_replacement_tree_is_refused_under_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A replacement whose parsed tree exceeds the check bound fails closed under an allowlist."""
    from omnigent.server.routes.sessions import routes_agent

    monkeypatch.setattr(routes_agent, "_MAX_ALLOWLIST_CHECK_SPEC_NODES", 2, raising=False)
    app = _build_app(tmp_path, allowed_harnesses=["claude-native", "codex"])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        session_id = await _session_with_tree_bundle(client, _replacement_tree_bundle())
        put_resp = await client.put(
            f"/v1/sessions/{session_id}/agent",
            files={
                "bundle": (
                    "agent.tar.gz",
                    _replacement_tree_bundle("claude-native", "claude-native"),
                    "application/gzip",
                )
            },
        )
    assert put_resp.status_code == 400, put_resp.text
    assert "too many sub-agents" in put_resp.text


async def test_named_head_replacement_searches_heads_off_the_loop_after_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A named-head replacement searches off the loop; an oversized one is refused before that."""
    import asyncio
    import uuid

    from omnigent.runtime import workflow
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes.sessions import routes_agent
    from omnigent.stores.artifact_store.local import LocalArtifactStore

    app = _build_app(tmp_path, allowed_harnesses=["claude-native", "codex"])
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_id = uuid.uuid4().hex
    bundle_key = f"{agent_id}/bundle.tar.gz"
    artifact_store.put(bundle_key, _replacement_tree_bundle("claude-native"))
    agent = app.state.agent_store.create_user_agent(
        agent_id, "tree-swap-agent", bundle_key, RESERVED_USER_LOCAL
    )
    real_search = workflow._search_sub_agent_tree
    search_on_loop: list[bool] = []

    def _recording_search(spec: Any, name: str) -> Any:
        try:
            asyncio.get_running_loop()
            search_on_loop.append(True)
        except RuntimeError:
            search_on_loop.append(False)
        return real_search(spec, name)

    monkeypatch.setattr(workflow, "_search_sub_agent_tree", _recording_search)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/v1/sessions",
            json={"agent_id": agent.id, "sub_agent_name": "worker0", "title": "named head"},
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        valid = await client.put(
            f"/v1/sessions/{session_id}/agent",
            files={
                "bundle": ("agent.tar.gz", _replacement_tree_bundle("codex"), "application/gzip")
            },
        )
        assert valid.status_code == 200, valid.text

        # Later route code may search on the loop, so only the refusal path is pinned here.
        search_on_loop.clear()
        monkeypatch.setattr(routes_agent, "_MAX_ALLOWLIST_CHECK_SPEC_NODES", 2)
        bundle_before = app.state.agent_store.get(agent.id).bundle_location
        oversized = await client.put(
            f"/v1/sessions/{session_id}/agent",
            files={
                "bundle": (
                    "agent.tar.gz",
                    _replacement_tree_bundle("codex", "codex"),
                    "application/gzip",
                )
            },
        )
    assert oversized.status_code == 400, oversized.text
    assert "too many sub-agents" in oversized.text
    assert not any(search_on_loop), search_on_loop
    assert app.state.agent_store.get(agent.id).bundle_location == bundle_before


async def test_create_with_initial_input_reads_agent_no_more_than_unrestricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An allowed create with an initial message reads no more agent rows than unrestricted."""
    from omnigent.server.routes._sessions import orchestration

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(202, json={})),
        base_url="http://runner",
    )

    async def _fake_get_runner_client(*_a: Any, **_kw: Any) -> httpx.AsyncClient:
        return runner_client

    async def _relay_ready(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(orchestration, "_get_runner_client", _fake_get_runner_client)
    monkeypatch.setattr(orchestration, "_ensure_runner_relay_ready", _relay_ready)
    reads = _count_agent_reads(monkeypatch)
    initial_input = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    }
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}

            async def _reads_for_one_create(title: str) -> tuple[int, int]:
                before = len(reads)
                created = await client.post(
                    "/v1/sessions",
                    json={
                        "agent_id": agents["polly"],
                        "title": title,
                        "initial_items": [initial_input],
                    },
                )
                return len(reads) - before, created.status_code

            unrestricted = await _reads_for_one_create("unrestricted")
            state["allowed"] = ["claude-sdk"]
            restricted = await _reads_for_one_create("restricted")
    finally:
        await runner_client.aclose()

    assert unrestricted[1] == 201, unrestricted
    assert restricted[1] == 201, restricted
    assert restricted[0] <= unrestricted[0], (unrestricted, restricted)


async def test_parent_wake_reads_agent_no_more_than_unrestricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A parent wake under an active allowlist reads no more agent rows than unrestricted."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions import orchestration

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(202, json={})),
        base_url="http://runner",
    )

    async def _fake_get_runner_client(*_a: Any, **_kw: Any) -> httpx.AsyncClient:
        return runner_client

    monkeypatch.setattr(orchestration, "_get_runner_client", _fake_get_runner_client)
    monkeypatch.setattr(orchestration, "_ensure_runner_relay", lambda *_a, **_kw: None)
    reads = _count_agent_reads(monkeypatch)
    store = get_conversation_store()
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            parent = await client.post(
                "/v1/sessions", json={"agent_id": agents["polly"], "title": "wake parent"}
            )
            assert parent.status_code == 201, parent.text
            parent_id = parent.json()["id"]
            child = store.create_conversation(
                title="blocked child",
                kind="sub_agent",
                parent_conversation_id=parent_id,
                agent_id=agents["polly"],
            )

            async def _reads_for_one_wake() -> tuple[int, bool]:
                before = len(reads)
                delivered = await orchestration._wake_parent_for_blocked_child(
                    parent_id,
                    child,
                    "[System: blocked]",
                    conversation_store=store,
                    runner_router=None,
                    agent_store=app.state.agent_store,
                    app_state=app.state,
                )
                return len(reads) - before, delivered

            unrestricted = await _reads_for_one_wake()
            state["allowed"] = ["claude-sdk"]
            restricted = await _reads_for_one_wake()
    finally:
        await runner_client.aclose()

    assert unrestricted[1] is True, unrestricted
    assert restricted[1] is True, restricted
    assert restricted[0] <= unrestricted[0], (unrestricted, restricted)


async def test_scheduled_fire_harness_check_reuses_loaded_agent_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A harness check given its loaded agent row reads no agent row, and still refuses."""
    from omnigent.runtime import get_conversation_store
    from omnigent.server.scheduled.fire import (
        FireDeps,
        _CannotLaunchScheduledFire,
        _require_scheduled_harness_allowed,
    )

    state: dict[str, Any] = {"allowed": ["claude-sdk"]}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    store = get_conversation_store()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post(
            "/v1/sessions", json={"agent_id": agents["polly"], "title": "fire check"}
        )
        assert created.status_code == 201, created.text
    conv = store.get_conversation(created.json()["id"])
    assert conv is not None and conv.agent_id is not None
    agent = app.state.agent_store.get(conv.agent_id)
    deps = FireDeps(
        scheduled_task_store=None,
        agent_store=app.state.agent_store,
        conversation_store=store,
        permission_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=None,
        app_state=app.state,
    )

    reads = _count_agent_reads(monkeypatch)
    await _require_scheduled_harness_allowed(deps, agent, conversation=conv)
    assert reads == [], reads

    state["allowed"] = ["codex"]
    with pytest.raises(_CannotLaunchScheduledFire) as refused:
        await _require_scheduled_harness_allowed(deps, agent, conversation=conv)
    assert refused.value.error_code == "harness_not_allowed"


async def test_scheduled_patch_moving_session_and_placement_reads_agent_no_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A PATCH that picks a session and changes placement reads no more agents under a policy."""
    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"], scheduled=True)
    reads = _count_agent_reads(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}

        async def _reads_for_one_patch(name: str) -> tuple[int, int]:
            first = await client.post(
                "/v1/sessions", json={"agent_id": agents["polly"], "title": f"{name}-1"}
            )
            second = await client.post(
                "/v1/sessions", json={"agent_id": agents["polly"], "title": f"{name}-2"}
            )
            assert first.status_code == 201 and second.status_code == 201
            created = await client.post(
                "/v1/scheduled-tasks",
                json={
                    "name": f"patch-{name}",
                    "prompt": "ping",
                    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                    "agent_id": agents["polly"],
                    "session_mode": "continue",
                    "session_id": first.json()["id"],
                },
            )
            assert created.status_code in (200, 201), created.text
            before = len(reads)
            patched = await client.patch(
                f"/v1/scheduled-tasks/{created.json()['id']}",
                json={"session_id": second.json()["id"], "execution_target": "connected_host"},
            )
            return len(reads) - before, patched.status_code

        unrestricted = await _reads_for_one_patch("unrestricted")
        state["allowed"] = ["claude-sdk"]
        restricted = await _reads_for_one_patch("restricted")

    assert unrestricted[1] == 200, unrestricted
    assert restricted[1] == 200, restricted
    assert restricted[0] <= unrestricted[0], (unrestricted, restricted)


async def test_replacement_cannot_hide_a_disallowed_root_behind_a_same_named_child(
    tmp_path: Path,
) -> None:
    """A replacement whose sub-agent shares the root's name still checks the root's harness."""
    import uuid

    import yaml

    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from tests._helpers.session import bundle_files

    def _bundle(root_harness: str, child_harness: str) -> bytes:
        return bundle_files(
            {
                "config.yaml": yaml.safe_dump(
                    {
                        "spec_version": 1,
                        "name": "shared",
                        "executor": {"type": "omnigent", "config": {"harness": root_harness}},
                        "sub_agents": [{"path": "agents/child"}],
                    },
                    sort_keys=False,
                ).encode(),
                "agents/child/config.yaml": yaml.safe_dump(
                    {
                        "spec_version": 1,
                        "name": "shared",
                        "executor": {"type": "omnigent", "config": {"harness": child_harness}},
                    },
                    sort_keys=False,
                ).encode(),
            }
        )

    app = _build_app(tmp_path, allowed_harnesses=["claude-sdk"])
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_id = uuid.uuid4().hex
    bundle_key = f"{agent_id}/bundle.tar.gz"
    artifact_store.put(bundle_key, _bundle("claude-sdk", "claude-sdk"))
    agent = app.state.agent_store.create_user_agent(
        agent_id, "shared", bundle_key, RESERVED_USER_LOCAL
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/v1/sessions",
            json={"agent_id": agent.id, "harness_override": "auto", "title": "collision"},
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        put = await client.put(
            f"/v1/sessions/{session_id}/agent",
            files={"bundle": ("agent.tar.gz", _bundle("codex", "claude-sdk"), "application/gzip")},
        )
    assert put.status_code == 400, put.text
    assert app.state.agent_store.get(agent.id).bundle_location == bundle_key


async def test_native_terminal_bootstrap_refused_under_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native-terminal bootstrap for a disallowed harness is refused before any runner work."""
    from omnigent.server.routes.sessions import routes_resources

    app = _build_app(tmp_path, allowed_harnesses=["claude-sdk"])
    runner_work: list[str] = []

    async def _record_runner_connect(*_a: Any, **_kw: Any) -> None:
        runner_work.append("ensure_runner_connected")
        return

    monkeypatch.setattr(routes_resources, "ensure_runner_connected", _record_runner_connect)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post(
            "/v1/sessions", json={"agent_id": agents["polly"], "title": "terminal"}
        )
        assert created.status_code == 201, created.text
        resp = await client.post(
            f"/v1/sessions/{created.json()['id']}/resources/terminals",
            json={"terminal": "codex", "session_key": "main", "ensure_native_terminal": True},
        )
    assert resp.status_code == 400, resp.text
    assert "not allowed on this server" in resp.text, resp.text
    assert runner_work == [], runner_work


async def test_scheduled_prompt_reads_the_kickoff_agent_once_under_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scheduled prompt loads its agent row once and reuses it for dispatch under a policy."""
    from unittest.mock import AsyncMock

    from omnigent.entities import ScheduledTask
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.scheduled.fire import FireDeps, _send_prompt

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    store = get_conversation_store()
    monkeypatch.setattr(sessions_module, "_ensure_runner_session_initialized", AsyncMock())
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(202, json={})),
        base_url="http://runner",
    )
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            session_ids = []
            for title in ("unrestricted", "restricted"):
                created = await client.post(
                    "/v1/sessions", json={"agent_id": agents["polly"], "title": title}
                )
                assert created.status_code == 201, created.text
                session_ids.append(created.json()["id"])
        deps = FireDeps(
            scheduled_task_store=None,
            agent_store=app.state.agent_store,
            conversation_store=store,
            permission_store=None,
            host_store=None,
            host_registry=None,
            app_state=app.state,
        )
        task = ScheduledTask(
            id="task_fire_reads",
            name="nightly",
            prompt="do the thing",
            rrule="FREQ=HOURLY",
            user_id=None,
            agent_id=agents["polly"],
            timezone="UTC",
            created_at=1_800_000_000,
            workspace_id=0,
            state="active",
            execution_target="connected_host",
            workspace="/repo",
            host_id="host_1",
        )
        reads = _count_agent_reads(monkeypatch)

        async def _reads_for_one_prompt(session_id: str) -> int:
            conv = store.get_conversation(session_id)
            assert conv is not None
            before = len(reads)
            await _send_prompt(deps, conv, runner_client, task)
            return len(reads) - before

        unrestricted = await _reads_for_one_prompt(session_ids[0])
        state["allowed"] = ["claude-sdk"]
        restricted = await _reads_for_one_prompt(session_ids[1])
    finally:
        await runner_client.aclose()

    assert unrestricted >= 1, unrestricted
    assert restricted <= unrestricted, (unrestricted, restricted)


async def test_tightened_policy_refuses_clear_before_forwarding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clear under a tightened policy that excludes the session's harness is refused."""
    from omnigent.server.routes.sessions import routes_events

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    forwarded: list[str] = []

    def _record(req: httpx.Request) -> httpx.Response:
        forwarded.append(req.url.path)
        return httpx.Response(202, json={})

    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_record), base_url="http://runner"
    )

    async def _fake_get_runner_client(*_a: Any, **_kw: Any) -> httpx.AsyncClient:
        return runner_client

    monkeypatch.setattr(routes_events, "_get_runner_client", _fake_get_runner_client)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            created = await client.post(
                "/v1/sessions", json={"agent_id": agents["polly"], "title": "clear"}
            )
            assert created.status_code == 201, created.text
            state["allowed"] = ["codex"]
            resp = await client.post(
                f"/v1/sessions/{created.json()['id']}/events", json={"type": "clear"}
            )
    finally:
        await runner_client.aclose()
    assert resp.status_code == 400, resp.text
    assert "not allowed on this server" in resp.text, resp.text
    assert forwarded == [], forwarded


@pytest.mark.parametrize("permission_mode", ["default", None])
async def test_scheduled_create_with_permission_mode_reads_agent_no_more_than_unrestricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, permission_mode: str | None
) -> None:
    """A scheduled run, with or without a saved permission mode, reads its agent no more often
    under a policy than unrestricted."""
    from omnigent.runtime import get_agent_cache, get_conversation_store
    from omnigent.server.scheduled.fire import (
        FireDeps,
        _CannotLaunchScheduledFire,
        _create_session_resources,
    )

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"], scheduled=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "permission-mode run",
                "prompt": "ping",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
                "agent_id": agents["claude-native-ui"],
                **({"permission_mode": permission_mode} if permission_mode else {}),
            },
        )
        assert created.status_code in (200, 201), created.text
    task = app.state.scheduled_task_store.get(created.json()["id"])
    assert task is not None and task.permission_mode == permission_mode
    deps = FireDeps(
        scheduled_task_store=app.state.scheduled_task_store,
        agent_store=app.state.agent_store,
        conversation_store=get_conversation_store(),
        permission_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=get_agent_cache(),
        app_state=app.state,
    )

    reads = _count_agent_reads(monkeypatch)

    async def _agent_reads_for_one_run() -> int:
        reads.clear()
        conv = await _create_session_resources(deps, task, labels={}, workflow=None)
        if permission_mode:
            assert conv.terminal_launch_args == ["--permission-mode", permission_mode], conv
        return reads.count(task.agent_id)

    unrestricted = await _agent_reads_for_one_run()
    state["allowed"] = ["claude-native"]
    restricted = await _agent_reads_for_one_run()
    assert restricted <= unrestricted, (unrestricted, restricted)

    state["allowed"] = ["codex"]
    with pytest.raises(_CannotLaunchScheduledFire) as refused:
        await _create_session_resources(deps, task, labels={}, workflow=None)
    assert refused.value.error_code == "harness_not_allowed"


def _build_host_app(tmp_path: Path, *, allowed_harnesses: Any) -> Any:
    """Build the production app with a host store and a managed-sandbox config."""
    from omnigent.server.managed_hosts import parse_sandbox_config
    from omnigent.stores.host_store import HostStore

    tmp_path.mkdir(parents=True, exist_ok=True)
    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    return create_app(
        agent_store=agent_store,
        conversation_store=conversation_store,
        file_store=file_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        default_agents_seeded=True,
        allowed_harnesses=allowed_harnesses,
        server_config={},
        host_store=HostStore(db_uri),
        sandbox_config=parse_sandbox_config(
            {
                "provider": "modal",
                "server_url": "https://managed-test.example.com",
                "modal": {"image": "docker.io/test/omnigent-host:latest"},
            }
        ),
    )


def _take_host_launch_frames(comm: Any) -> list[HostLaunchRunnerFrame]:
    """Return the runner launch frames sent to the connected host so far, without waiting.

    ``receive_output`` with a timeout cancels the app when it expires, which would drop the
    tunnel, so this reads the output queue directly. A frame the route sends is enqueued before
    the route responds, so the queue is complete once the request has returned.
    """
    frames: list[HostLaunchRunnerFrame] = []
    while not comm.output_queue.empty():
        output = comm.output_queue.get_nowait()
        if output["type"] == "websocket.send":
            frame = decode_host_frame(output["text"])
            if isinstance(frame, HostLaunchRunnerFrame):
                frames.append(frame)
    return frames


async def _answer_host_launch(comm: Any) -> None:
    """Answer the host requests a runner launch makes, then acknowledge the launch.

    The route stats the workspace on the host before it launches, so a stat request is
    answered as an existing directory; the launch frame is answered as launched.
    """
    for _ in range(30):
        output = await comm.receive_output(timeout=10.0)
        if output["type"] != "websocket.send":
            continue
        frame = decode_host_frame(output["text"])
        if isinstance(frame, HostStatFrame):
            reply: Any = HostStatResultFrame(
                request_id=frame.request_id,
                status="ok",
                exists=True,
                type="directory",
                canonical_path=frame.path,
            )
        elif isinstance(frame, HostLaunchRunnerFrame):
            reply = HostLaunchRunnerResultFrame(
                request_id=frame.request_id,
                status="launched",
                runner_id="runner_token_test",
            )
        else:
            continue
        await comm.send_input({"type": "websocket.receive", "text": encode_host_frame(reply)})
        if isinstance(frame, HostLaunchRunnerFrame):
            return
    raise AssertionError("the host never received a runner launch frame")


async def test_tightened_policy_refuses_runner_launch_and_managed_move_before_side_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runner launch or sandbox move for a session whose harness is now disallowed is refused.

    The session is created while unrestricted, so its harness predates the tightened
    allowlist. Refusal must come before any host command, sandbox provision, or
    binding write. With the harness allowed again, both paths reach their launch step.
    """
    from omnigent.runtime import get_conversation_store
    from tests._helpers.polling import poll_until_async
    from tests.server.helpers import FakeSandboxLauncher, install_fake_modal_launcher
    from tests.server.integration.test_host_session_binding import _HOST_ID, _connect_host

    state: dict[str, Any] = {"allowed": None}
    app = _build_host_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    fake = FakeSandboxLauncher()
    install_fake_modal_launcher(monkeypatch, fake)
    comm = await _connect_host(app, app.state.host_registry)
    store = get_conversation_store()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created_runner = await client.post(
            "/v1/sessions", json={"agent_id": agents["polly"], "title": "launch"}
        )
        assert created_runner.status_code == 201, created_runner.text
        runner_sid = created_runner.json()["id"]
        created_move = await client.post(
            "/v1/sessions", json={"agent_id": agents["polly"], "title": "move"}
        )
        assert created_move.status_code == 201, created_move.text
        move_sid = created_move.json()["id"]
        runner_before = store.get_conversation(runner_sid)
        move_before = store.get_conversation(move_sid)
        assert runner_before is not None and move_before is not None
        _take_host_launch_frames(comm)

        state["allowed"] = ["codex"]
        refused_launch = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": runner_sid, "workspace": "/tmp"},
        )
        assert refused_launch.status_code == 400, refused_launch.text
        assert "claude-sdk" in refused_launch.text
        assert _take_host_launch_frames(comm) == []
        runner_after = store.get_conversation(runner_sid)
        assert runner_after is not None
        assert runner_after.runner_id == runner_before.runner_id
        assert runner_after.host_id == runner_before.host_id

        refused_move = await client.post(f"/v1/sessions/{move_sid}/managed-host", json={})
        assert refused_move.status_code == 400, refused_move.text
        assert "claude-sdk" in refused_move.text
        assert fake.provisioned_names == [] and fake.commands == []
        move_after = store.get_conversation(move_sid)
        assert move_after is not None
        assert move_after.host_id is None and move_after.runner_id is None

        # With the harness allowed again, both paths reach their launch step.
        state["allowed"] = ["claude-sdk", "codex"]
        answering = asyncio.create_task(_answer_host_launch(comm))
        allowed_launch = await client.post(
            f"/v1/hosts/{_HOST_ID}/runners",
            json={"session_id": runner_sid, "workspace": "/tmp"},
        )
        await answering
        assert allowed_launch.status_code == 200, allowed_launch.text
        bound = store.get_conversation(runner_sid)
        assert bound is not None and bound.runner_id is not None
        assert bound.runner_id.startswith("runner_token_")

        fake.fail_on_host_start = True
        moved = await client.post(f"/v1/sessions/{move_sid}/managed-host", json={})
        assert moved.status_code == 202, moved.text
        launch = app.state.managed_launches.get(move_sid)
        assert launch is not None
        await asyncio.wait_for(launch.settled.wait(), timeout=60)
        await poll_until_async(lambda: bool(fake.provisioned_names), timeout_s=30)


async def test_unrestricted_runner_launch_does_no_harness_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no allowlist active, a runner launch performs no harness admission.

    An active allowlist reuses the one agent row its admission reads for the launch
    frame's lookups, so it never reads the agent more often than an unrestricted launch.
    """
    from omnigent.server.routes._sessions import helpers as helpers_module
    from tests.server.integration.test_host_session_binding import _HOST_ID, _connect_host

    state: dict[str, Any] = {"allowed": None}
    app = _build_host_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    comm = await _connect_host(app, app.state.host_registry)
    admissions: list[str] = []
    real_resolve = helpers_module._resolve_harness

    def _counting_resolve(conv: Any, **kwargs: Any) -> Any:
        admissions.append(conv.id)
        return real_resolve(conv, **kwargs)

    monkeypatch.setattr(helpers_module, "_resolve_harness", _counting_resolve)
    reads = _count_agent_reads(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}

        async def _reads_for_one_launch(title: str) -> int:
            created = await client.post(
                "/v1/sessions", json={"agent_id": agents["polly"], "title": title}
            )
            assert created.status_code == 201, created.text
            before = len(reads)
            answering = asyncio.create_task(_answer_host_launch(comm))
            launched = await client.post(
                f"/v1/hosts/{_HOST_ID}/runners",
                json={"session_id": created.json()["id"], "workspace": "/tmp"},
            )
            await answering
            assert launched.status_code == 200, launched.text
            return len(reads) - before

        unrestricted = await _reads_for_one_launch("unrestricted")
        assert admissions == [], "an unrestricted launch must not resolve the harness"
        state["allowed"] = ["claude-sdk"]
        restricted = await _reads_for_one_launch("restricted")
    assert len(admissions) == 1
    assert restricted <= unrestricted, (unrestricted, restricted)


async def test_routing_waits_for_the_startup_claim_and_releases_it_on_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Routing an auto startup message runs only for the attempt that wins its claim.

    A losing attempt, with its input already claimed elsewhere, makes no routing
    provider request. The winning attempt routes once and forwards. A routed harness
    the allowlist refuses releases the claim, so the input is not left incomplete.
    """
    from types import SimpleNamespace

    from starlette.datastructures import Headers

    from omnigent.errors import OmnigentError
    from omnigent.server import smart_routing
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes._sessions.orchestration import _dispatch_session_event_to_runner
    from omnigent.server.schemas import SessionEventInput
    from omnigent.server.startup_inputs import (
        STARTUP_LABEL,
        ManagedStartupInputs,
        StartupInputContext,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    conv = conversation_store.create_conversation(
        title="claim-routing", agent_id=polly.id, harness_override="auto"
    )
    event = SessionEventInput(
        type="message",
        data={"role": "user", "content": [{"type": "input_text", "text": "Refactor the parser."}]},
    )
    routed: list[str] = []
    routed_harness: dict[str, str] = {"value": "claude-sdk"}

    async def _route(text: str, **_kw: Any) -> tuple[str | None, None, None, None]:
        routed.append(text)
        return (routed_harness["value"], None, None, None)

    monkeypatch.setattr(smart_routing, "route_session_harness", _route)
    forwarded: list[str] = []
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (forwarded.append(req.url.path), httpx.Response(202, json={}))[1]
        ),
        base_url="http://runner",
    )

    def _context(item: Any) -> StartupInputContext:
        return StartupInputContext(
            SimpleNamespace(state=SimpleNamespace()),
            Headers(),
            None,
            item.id,
            input_created_at=item.created_at,
        )

    async def _dispatch(
        item: Any, allowed: frozenset[str], session: Any = conv, context: Any = None
    ) -> Any:
        return await _dispatch_session_event_to_runner(
            session.id,
            conversation_store.get_conversation(session.id),
            event,
            conversation_store,
            runner_client,
            agent_name=polly.name,
            file_store=file_store,
            artifact_store=artifact_store,
            startup_input=context if context is not None else _context(item),
            allowed_harnesses=allowed,
        )

    allowed = frozenset({"claude-sdk", "codex"})
    try:
        # A competing delivery claims the input first, so this attempt loses.
        lost_item = await ManagedStartupInputs(conversation_store, HostRegistry()).enqueue(
            conv.id, event, user_id=None, headers=Headers(), first=False
        )
        conversation_store.transition_pending_input(
            conv.id,
            lost_item.id,
            expected="in_progress",
            status="incomplete",
            created_at=lost_item.created_at,
        )
        lost = await _dispatch(lost_item, allowed)
        assert lost.accepted is False
        assert routed == [] and forwarded == []

        # The attempt that wins its claim routes once and forwards the message.
        won_item = await ManagedStartupInputs(conversation_store, HostRegistry()).enqueue(
            conv.id, event, user_id=None, headers=Headers(), first=False
        )
        won = await _dispatch(won_item, allowed)
        assert won.accepted is not False
        assert len(routed) == 1 and len(forwarded) == 1

        # A routed harness the allowlist refuses releases the claim back to the queue.
        # Routing persists the chosen harness on a session, so this uses a fresh auto session.
        refused_conv = conversation_store.create_conversation(
            title="claim-routing-refused", agent_id=polly.id, harness_override="auto"
        )
        refused_item = await ManagedStartupInputs(conversation_store, HostRegistry()).enqueue(
            refused_conv.id, event, user_id=None, headers=Headers(), first=False
        )
        routed_harness["value"] = "codex"
        refused_context = _context(refused_item)
        with pytest.raises(OmnigentError, match="not allowed"):
            await _dispatch(
                refused_item,
                frozenset({"claude-sdk"}),
                session=refused_conv,
                context=refused_context,
            )
        released = conversation_store.get_item(refused_conv.id, refused_item.id)
        assert released is not None and released.status == "in_progress"
        # Unsent, so the delivery failure handler fails it instead of reporting uncertainty.
        assert refused_context.submitted is False
        assert len(routed) == 2 and len(forwarded) == 1

        # A stop that settled the startup while routing was refused must not requeue the input.
        stopped_conv = conversation_store.create_conversation(
            title="claim-routing-stopped", agent_id=polly.id, harness_override="auto"
        )
        stopped_item = await ManagedStartupInputs(conversation_store, HostRegistry()).enqueue(
            stopped_conv.id, event, user_id=None, headers=Headers(), first=False
        )
        conversation_store.set_labels(stopped_conv.id, {STARTUP_LABEL: "cancelled"})
        with pytest.raises(OmnigentError, match="not allowed"):
            await _dispatch(
                stopped_item,
                frozenset({"claude-sdk"}),
                session=stopped_conv,
            )
        stopped_after = conversation_store.get_item(stopped_conv.id, stopped_item.id)
        assert stopped_after is not None and stopped_after.status == "incomplete"
    finally:
        await runner_client.aclose()


def _launch_frames(frames: list[Any]) -> list[HostLaunchRunnerFrame]:
    """Return the runner launch frames among the frames the server sent to the host."""
    return [frame for frame in frames if isinstance(frame, HostLaunchRunnerFrame)]


async def _answer_every_host_frame(comm: Any, sent: list[Any]) -> None:
    """Answer each host request as the real host would, recording every frame it receives.

    Runs for the whole test: a relaunch that reaches the host gets a launch result instead
    of hanging, and the frames a refused request did or did not send can be asserted. It
    reads the output queue directly because ``receive_output`` with a timeout cancels the
    tunnel when the timeout expires, and a refused request is expected to send nothing.
    """
    while True:
        output = await comm.output_queue.get()
        if output["type"] != "websocket.send":
            continue
        frame = decode_host_frame(output["text"])
        sent.append(frame)
        if isinstance(frame, HostStatFrame):
            reply: Any = HostStatResultFrame(
                request_id=frame.request_id,
                status="ok",
                exists=True,
                type="directory",
                canonical_path=frame.path,
            )
        elif isinstance(frame, HostLaunchRunnerFrame):
            reply = HostLaunchRunnerResultFrame(
                request_id=frame.request_id,
                status="launched",
                runner_id="runner_token_codex_goal",
            )
        else:
            continue
        await comm.send_input({"type": "websocket.receive", "text": encode_host_frame(reply)})


def _recording_runner(posts: list[str]) -> httpx.AsyncClient:
    """Return the runner transport fake: records each POST path in arrival order, accepts all.

    The ``/events`` reply is a valid goal response, so a relaunched goal event completes.
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
        if request.url.path.endswith("/events"):
            return httpx.Response(200, json={"goal": None})
        return httpx.Response(200, json={})

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler), base_url="http://runner")


def _stage_codex_goal_relaunch(monkeypatch: pytest.MonkeyPatch, runner: httpx.AsyncClient) -> None:
    """Skip the runner-connect grace and hand the relaunched runner to the route.

    No runner connects over a tunnel in these tests, so the goal route's connect wait is
    replaced with the recording runner. The host round-trip itself stays real.
    """
    from omnigent.server.routes.codex import sessions as codex_sessions

    async def _no_existing_runner(**_kwargs: Any) -> None:
        return None

    async def _relaunched_runner(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return runner

    monkeypatch.setattr(
        codex_sessions, "_wait_for_existing_codex_goal_runner", _no_existing_runner
    )
    monkeypatch.setattr(codex_sessions, "_wait_for_runner_client", _relaunched_runner)


async def _create_host_bound_codex_session(client: httpx.AsyncClient) -> str:
    """Create a codex-native session bound to the connected host, while codex is allowed."""
    from tests.server.integration.test_host_session_binding import _HOST_ID

    agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agents["codex-native-ui"], "host_id": _HOST_ID, "workspace": "/tmp"},
    )
    assert created.status_code == 201, created.text
    return str(created.json()["id"])


async def test_tightened_policy_refuses_codex_goal_relaunch_before_host_or_runner_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A goal change on a host-bound Codex session whose harness is now disallowed is refused.

    The session is created while codex is allowed, then the allowlist is tightened to
    claude-native. A goal set, status change, or clear would relaunch the session's runner
    on the host and initialize codex-native, so each is refused before any host frame is sent
    or any runner is contacted, and the runner binding is left as it was. A goal read is
    still answered without a relaunch.
    """
    from omnigent._wrapper_labels import CODEX_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
    from omnigent.runtime import get_conversation_store
    from tests.server.integration.test_host_session_binding import _connect_host

    state: dict[str, Any] = {"allowed": None}
    app = _build_host_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    comm = await _connect_host(app, app.state.host_registry)
    host_frames: list[Any] = []
    answering = asyncio.create_task(_answer_every_host_frame(comm, host_frames))
    runner_posts: list[str] = []
    runner = _recording_runner(runner_posts)
    _stage_codex_goal_relaunch(monkeypatch, runner)
    store = get_conversation_store()
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            session_id = await _create_host_bound_codex_session(client)
            before = store.get_conversation(session_id)
            assert before is not None and before.host_id is not None
            assert before.runner_id is not None
            assert before.labels.get(WRAPPER_LABEL_KEY) == CODEX_NATIVE_WRAPPER_VALUE
            host_frames.clear()

            state["allowed"] = ["claude-native"]

            def _assert_no_side_effects(label: str) -> None:
                assert _launch_frames(host_frames) == [], label
                assert runner_posts == [], label
                after = store.get_conversation(session_id)
                assert after is not None, label
                assert after.runner_id == before.runner_id, label
                assert after.host_id == before.host_id, label

            refused_set = await client.put(
                f"/v1/sessions/{session_id}/codex_goal",
                json={"objective": "keep tests green"},
            )
            assert refused_set.status_code == 400, refused_set.text
            assert "is not allowed" in refused_set.text and "codex-native" in refused_set.text
            _assert_no_side_effects("PUT codex_goal")

            refused_status = await client.patch(
                f"/v1/sessions/{session_id}/codex_goal/status", json={"status": "paused"}
            )
            assert refused_status.status_code == 400, refused_status.text
            assert "codex-native" in refused_status.text
            _assert_no_side_effects("PATCH codex_goal/status")

            refused_clear = await client.delete(f"/v1/sessions/{session_id}/codex_goal")
            assert refused_clear.status_code == 400, refused_clear.text
            assert "codex-native" in refused_clear.text
            _assert_no_side_effects("DELETE codex_goal")

            read = await client.get(f"/v1/sessions/{session_id}/codex_goal")
            assert read.status_code == 200, read.text
            assert read.json()["available"] is False
            _assert_no_side_effects("GET codex_goal")
    finally:
        answering.cancel()
        await asyncio.gather(answering, return_exceptions=True)
        await runner.aclose()


@pytest.mark.parametrize(
    "allowed",
    [None, ["claude-native", "codex-native"]],
    ids=["unrestricted", "codex-allowed"],
)
async def test_codex_goal_relaunch_initializes_runner_while_codex_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, allowed: list[str] | None
) -> None:
    """With no allowlist, or one that admits codex-native, a goal set still relaunches.

    The relaunched runner gets the session-init handshake before the goal event, as
    ``test_codex_goal_relaunch_posts_session_init_before_goal_event`` asserts for the same path.
    """
    from tests.server.integration.test_host_session_binding import _connect_host

    state: dict[str, Any] = {"allowed": allowed}
    app = _build_host_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    comm = await _connect_host(app, app.state.host_registry)
    host_frames: list[Any] = []
    answering = asyncio.create_task(_answer_every_host_frame(comm, host_frames))
    runner_posts: list[str] = []
    runner = _recording_runner(runner_posts)
    _stage_codex_goal_relaunch(monkeypatch, runner)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            session_id = await _create_host_bound_codex_session(client)
            host_frames.clear()

            resp = await client.put(
                f"/v1/sessions/{session_id}/codex_goal",
                json={"objective": "keep tests green"},
            )
            assert resp.status_code < 300, resp.text
            assert len(_launch_frames(host_frames)) == 1, host_frames
            assert runner_posts[:1] == ["/v1/sessions"], runner_posts
            assert f"/v1/sessions/{session_id}/events" in runner_posts, runner_posts
            assert runner_posts.index("/v1/sessions") < runner_posts.index(
                f"/v1/sessions/{session_id}/events"
            )
    finally:
        answering.cancel()
        await asyncio.gather(answering, return_exceptions=True)
        await runner.aclose()


async def test_tightened_policy_refuses_codex_terminal_wake_before_host_or_runner_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shell-terminal wake of a host-bound codex-native session is refused once codex is off.

    The session is created while codex is allowed, then the allowlist is tightened to
    claude-native. The host reports a shell, so the terminal passes the route's declared-terminal
    check and reaches the runner wake. That wake relaunches the runner on the host, which starts
    codex-native, so it is refused before any launch frame is sent or any runner is contacted,
    and the runner binding is left as it was. With codex-native allowed again, the same request
    relaunches the runner.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as routes_sessions
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes.sessions import routes_resources
    from tests.server.integration.test_host_session_binding import _connect_host

    state: dict[str, Any] = {"allowed": None}
    app = _build_host_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    comm = await _connect_host(app, app.state.host_registry)
    # The host reports bash, so the route's declared-terminal check admits a shell terminal.
    monkeypatch.setattr(app.state.host_registry, "interactive_shells", lambda _host_id: ["bash"])
    host_frames: list[Any] = []
    answering = asyncio.create_task(_answer_every_host_frame(comm, host_frames))
    runner_posts: list[str] = []
    runner = _recording_runner(runner_posts)

    async def _runner_handoff(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return runner

    # No connect grace; a relaunched or existing runner is handed over directly.
    monkeypatch.setattr(routes_sessions, "_HOST_BOUND_RUNNER_CONNECT_GRACE_S", 0)
    monkeypatch.setattr(orchestration, "_wait_for_host_bound_runner_client", _runner_handoff)
    monkeypatch.setattr(
        routes_resources, "_get_runner_client_for_resource_access", _runner_handoff
    )
    store = get_conversation_store()
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            session_id = await _create_host_bound_codex_session(client)
            before = store.get_conversation(session_id)
            assert before is not None and before.host_id is not None
            host_frames.clear()

            state["allowed"] = ["claude-native"]
            refused = await client.post(
                f"/v1/sessions/{session_id}/resources/terminals",
                json={"terminal": "bash", "session_key": "s1"},
            )
            assert refused.status_code == 400, refused.text
            assert "codex-native" in refused.text, refused.text
            assert _launch_frames(host_frames) == [], host_frames
            assert runner_posts == [], runner_posts
            after = store.get_conversation(session_id)
            assert after is not None
            assert after.runner_id == before.runner_id
            assert after.host_id == before.host_id

            # With codex-native allowed, the same request relaunches the runner on the host.
            state["allowed"] = ["claude-native", "codex-native"]
            host_frames.clear()
            allowed = await client.post(
                f"/v1/sessions/{session_id}/resources/terminals",
                json={"terminal": "bash", "session_key": "s1"},
            )
            assert "is not allowed" not in allowed.text, allowed.text
            assert len(_launch_frames(host_frames)) == 1, host_frames
    finally:
        answering.cancel()
        await asyncio.gather(answering, return_exceptions=True)
        await runner.aclose()


async def test_tightened_policy_refuses_side_chat_recovery_that_would_launch_disallowed_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An allowed side chat cannot relaunch the runner of a disallowed source session.

    The source is a host-bound codex-native session with no runner online. The side chat is an
    allowed claude-sdk polly session that shares the source's runner through its labels. The
    allowlist is then tightened to claude-sdk only, so the side chat's own admission passes but
    the source's codex-native harness does not. Recovering the side chat's runner would launch
    the source on the host, so a retry is refused with 400 before any launch frame is sent and
    the source's runner binding is left as it was. With codex-native allowed as well, the same
    retry relaunches the source's runner on the host.
    """
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes import sessions as routes_sessions
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY
    from tests.server.integration.test_host_session_binding import _connect_host

    state: dict[str, Any] = {"allowed": None}
    app = _build_host_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    comm = await _connect_host(app, app.state.host_registry)
    runner_posts: list[str] = []
    runner = _recording_runner(runner_posts)

    async def _runner_handoff(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return runner

    # No connect grace; a relaunched source runner is handed over directly to the route.
    monkeypatch.setattr(routes_sessions, "_HOST_BOUND_RUNNER_CONNECT_GRACE_S", 0)
    monkeypatch.setattr(orchestration, "_wait_for_host_bound_runner_client", _runner_handoff)
    store = get_conversation_store()

    async def _side_chat_runner(session_id: str, *_args: Any, **_kwargs: Any) -> Any:
        # The source has no tunnel until it is relaunched. Once a side chat is rebound to its
        # source's runner, that runner is reachable through the side chat's own lookup.
        conv = store.get_conversation(session_id)
        if conv is not None and conv.labels.get(SIDE_CHAT_LABEL_KEY) == "1" and conv.runner_id:
            return runner
        return None

    monkeypatch.setattr(routes_sessions, "_get_runner_client", _side_chat_runner)
    host_frames: list[Any] = []
    answering = asyncio.create_task(_answer_every_host_frame(comm, host_frames))
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            source_id = await _create_host_bound_codex_session(client)
            source_before = store.get_conversation(source_id)
            assert source_before is not None and source_before.host_id is not None
            assert source_before.runner_id is not None
            # The side chat is built directly: its own agent is an allowed claude-sdk agent.
            side = store.create_conversation(
                kind="default",
                title="side chat",
                agent_id=agents["polly"],
                labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: source_id},
            )
            host_frames.clear()

            state["allowed"] = ["claude-sdk"]
            refused = await client.post(
                f"/v1/sessions/{side.id}/events", json={"type": "retry_session", "data": {}}
            )
            assert _launch_frames(host_frames) == [], host_frames
            assert refused.status_code == 400, refused.text
            assert "codex-native" in refused.text, refused.text
            assert runner_posts == [], runner_posts
            source_after = store.get_conversation(source_id)
            assert source_after is not None
            assert source_after.runner_id == source_before.runner_id
            assert source_after.host_id == source_before.host_id

            # With codex-native allowed too, the same retry relaunches the source's runner. The
            # fake runner never opens its event stream, so the request ends after the launch; the
            # launch frame is the assertion.
            state["allowed"] = ["claude-sdk", "codex-native"]
            host_frames.clear()
            allowed = await client.post(
                f"/v1/sessions/{side.id}/events", json={"type": "retry_session", "data": {}}
            )
            assert "is not allowed" not in allowed.text, allowed.text
            assert len(_launch_frames(host_frames)) >= 1, host_frames
    finally:
        answering.cancel()
        await asyncio.gather(answering, return_exceptions=True)
        await runner.aclose()


async def test_tightened_policy_keeps_stop_controls_on_a_live_runner(tmp_path: Path) -> None:
    """Pausing or clearing a goal reaches a live codex runner when the allowlist excludes it.

    Stop controls end work, so the session's live runner must still receive them after
    the allowlist is tightened to claude-native. Setting or resuming a goal can relaunch
    and initialize the harness, so it is refused before any goal event reaches the runner.
    """
    import json

    from omnigent._wrapper_labels import CODEX_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
    from omnigent.runtime import get_conversation_store, get_runner_client, set_runner_client

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    goal_events: list[dict[str, Any]] = []

    def _runner_handler(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/events"):
            return httpx.Response(200, json={})
        event = json.loads(request.content)
        goal_events.append(event)
        if event["type"] == "goal_clear":
            return httpx.Response(200, json={"cleared": True})
        status = event.get("status", "active")
        return httpx.Response(
            200,
            json={
                "goal": {
                    "thread_id": "thr_1",
                    "objective": "keep tests green",
                    "status": status,
                    "tokens_used": 0,
                    "time_used_seconds": 0,
                }
            },
        )

    runner = httpx.AsyncClient(
        transport=httpx.MockTransport(_runner_handler), base_url="http://runner"
    )
    previous = get_runner_client()
    set_runner_client(runner)
    store = get_conversation_store()
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
            created = await client.post(
                "/v1/sessions", json={"agent_id": agents["codex-native-ui"]}
            )
            assert created.status_code == 201, created.text
            session_id = created.json()["id"]
            conv = store.get_conversation(session_id)
            assert conv is not None
            assert conv.labels.get(WRAPPER_LABEL_KEY) == CODEX_NATIVE_WRAPPER_VALUE

            state["allowed"] = ["claude-native"]

            paused = await client.patch(
                f"/v1/sessions/{session_id}/codex_goal/status", json={"status": "paused"}
            )
            assert paused.status_code < 300, paused.text
            assert goal_events[-1] == {"type": "goal_status", "status": "paused"}

            cleared = await client.delete(f"/v1/sessions/{session_id}/codex_goal")
            assert cleared.status_code < 300, cleared.text
            assert goal_events[-1]["type"] == "goal_clear"

            delivered = list(goal_events)
            refused_set = await client.put(
                f"/v1/sessions/{session_id}/codex_goal",
                json={"objective": "keep tests green"},
            )
            assert refused_set.status_code == 400, refused_set.text
            assert "is not allowed" in refused_set.text and "codex-native" in refused_set.text

            refused_resume = await client.patch(
                f"/v1/sessions/{session_id}/codex_goal/status", json={"status": "active"}
            )
            assert refused_resume.status_code == 400, refused_resume.text
            assert "is not allowed" in refused_resume.text
            assert "codex-native" in refused_resume.text
            assert goal_events == delivered
    finally:
        set_runner_client(previous)
        await runner.aclose()


_REASONING_EVENT = {"type": "reasoning", "data": {"agent": "demo", "summary": []}}
_ERROR_EVENT = {
    "type": "error",
    "data": {"source": "harness", "code": "client_error", "message": "boom"},
}


async def _tightened_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, live_runner: bool
) -> tuple[Any, dict[str, Any], dict[str, list[Any]]]:
    """A claude-sdk session created unrestricted, with runner lookups and inits recorded.

    Returns the app, the mutable policy state and the recorded runner work. With
    *live_runner* every lookup finds a runner that accepts any post.
    """
    from omnigent.server.routes.sessions import routes_events

    state: dict[str, Any] = {"allowed": None}
    app = _build_app(tmp_path, allowed_harnesses=lambda: state["allowed"])
    seen: dict[str, list[Any]] = {"lookups": [], "inits": [], "forwarded": []}
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (seen["forwarded"].append(req), httpx.Response(202, json={}))[1]
        ),
        base_url="http://runner",
    )

    async def _recording_get_runner_client(session_id: str, *_a: Any, **_kw: Any) -> Any:
        seen["lookups"].append(session_id)
        return runner_client if live_runner else None

    real_init = routes_events._ensure_runner_session_initialized

    async def _spy_init(*args: Any, **kwargs: Any) -> Any:
        seen["inits"].append("init")
        return await real_init(*args, **kwargs)

    monkeypatch.setattr(routes_events, "_get_runner_client", _recording_get_runner_client)
    monkeypatch.setattr(routes_events, "_ensure_runner_session_initialized", _spy_init)
    return app, state, seen


@pytest.mark.parametrize(
    "event",
    [pytest.param(_REASONING_EVENT, id="reasoning"), pytest.param(_ERROR_EVENT, id="error")],
)
async def test_tightened_policy_refuses_items_before_recovering_a_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, event: dict[str, Any]
) -> None:
    """A client item for an excluded session is refused before a missing runner is recovered.

    Waking, launching or initializing that runner would start the excluded harness,
    so the refusal comes no later than the lookup that found no runner, and nothing
    is written to the session.
    """
    from omnigent.runtime import get_conversation_store

    app, state, seen = await _tightened_session(tmp_path, monkeypatch, live_runner=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post("/v1/sessions", json={"agent_id": agents["polly"]})
        assert created.status_code == 201, created.text
        sid = created.json()["id"]
        items_before = get_conversation_store().list_items(sid).data
        seen["lookups"].clear()

        state["allowed"] = ["codex"]
        resp = await client.post(f"/v1/sessions/{sid}/events", json=event)

        assert resp.status_code == 400, resp.text
        assert "claude-sdk" in resp.text
        # At most the lookup that found no runner: no recovery or init follows it.
        assert len(seen["lookups"]) <= 1
        assert seen["inits"] == []
        assert get_conversation_store().list_items(sid).data == items_before


async def test_tightened_policy_still_delivers_tool_results_to_a_live_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client tool result still reaches the live runner of a session the policy now excludes.

    The result completes a turn the harness has already parked; refusing it would
    strand that turn rather than prevent a launch.
    """
    import json

    app, state, seen = await _tightened_session(tmp_path, monkeypatch, live_runner=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post("/v1/sessions", json={"agent_id": agents["polly"]})
        assert created.status_code == 201, created.text
        sid = created.json()["id"]

        state["allowed"] = ["codex"]
        resp = await client.post(
            f"/v1/sessions/{sid}/events",
            json={"type": "function_call_output", "data": {"call_id": "call_1", "output": "ok"}},
        )

        assert resp.status_code == 202, resp.text
        assert resp.json() == {"queued": True, "item_id": "call_1"}
        assert [json.loads(r.content) for r in seen["forwarded"]] == [
            {"type": "tool_result", "call_id": "call_1", "output": "ok"}
        ]
        assert seen["inits"] == []


async def test_tightened_policy_still_records_runner_reports_for_a_live_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Items a live runner reports over HTTP are still recorded for an excluded session.

    The runner posts its harness's compaction over HTTP like a client would; the
    harness already runs, so the report is persisted rather than refused, and it
    starts no runner work.
    """
    from omnigent.runtime import get_conversation_store

    app, state, seen = await _tightened_session(tmp_path, monkeypatch, live_runner=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        created = await client.post("/v1/sessions", json={"agent_id": agents["polly"]})
        assert created.status_code == 201, created.text
        sid = created.json()["id"]
        seen["lookups"].clear()

        state["allowed"] = ["codex"]
        resp = await client.post(
            f"/v1/sessions/{sid}/events",
            json={
                "type": "compaction",
                "data": {"summary": "so far", "last_item_id": "msg_1", "token_count": 3},
            },
        )

        assert resp.status_code == 202, resp.text
        assert resp.json() == {"queued": True}
        items = get_conversation_store().list_items(sid).data
        assert [item.type for item in items][-1:] == ["compaction"]
        assert seen["lookups"] == [] and seen["inits"] == [] and seen["forwarded"] == []


async def test_child_routing_refusal_persists_nothing(tmp_path: Path) -> None:
    """A routed child turn with no allowed candidate harness is refused before it is saved."""
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes._sessions.orchestration import _forward_event_to_runner
    from omnigent.server.schemas import SessionEventInput

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    parent = conversation_store.create_conversation(
        title="parent", agent_id=polly.id, subagent_routing_override="on"
    )
    child = conversation_store.create_conversation(
        title="child-claude-sdk", agent_id=polly.id, parent_conversation_id=parent.id
    )
    forwarded: list[bytes] = []
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (forwarded.append(req.content), httpx.Response(202, json={}))[1]
        ),
        base_url="http://runner",
    )
    try:
        with pytest.raises(OmnigentError) as exc:
            await _forward_event_to_runner(
                child.id,
                child,
                SessionEventInput(
                    type="message",
                    data={"role": "user", "content": [{"type": "input_text", "text": "go"}]},
                ),
                conversation_store,
                runner_client,
                agent_name=polly.name,
                file_store=file_store,
                artifact_store=artifact_store,
                allowed_harnesses=frozenset({"codex"}),
            )
        assert exc.value.code == ErrorCode.INVALID_INPUT
        assert "child harness routing" in exc.value.message
        assert conversation_store.list_items(child.id).data == []
        assert forwarded == []
    finally:
        await runner_client.aclose()


@pytest.mark.parametrize("parent_routing", ["on", "off"])
async def test_child_dispatch_resolves_harness_off_loop_under_allowlist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, parent_routing: str
) -> None:
    """Under an allowlist a child message never resolves its harness on the event loop.

    Dispatch resolves and admits the child's harness off the loop; the child-routing
    check before persisting reuses that result, so the allowlist adds at most that
    one resolution to an unrestricted child dispatch.
    """
    import threading

    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.schemas import SessionEventInput

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    parent = conversation_store.create_conversation(
        title="parent", agent_id=polly.id, subagent_routing_override=parent_routing
    )
    real_resolve = orchestration._resolve_harness
    polly_harness = real_resolve(parent)
    assert polly_harness

    loop_thread = threading.get_ident()
    on_loop: dict[str, list[bool]] = {}

    def _recording_resolve(conv: Any, *args: Any, **kwargs: Any) -> str | None:
        if conv.id in on_loop:
            on_loop[conv.id].append(threading.get_ident() == loop_thread)
        return real_resolve(conv, *args, **kwargs)

    async def _route_to_own_harness(*_a: Any, **_kw: Any) -> Any:
        return polly_harness, None, None, None

    monkeypatch.setattr(orchestration, "_resolve_harness", _recording_resolve)
    monkeypatch.setattr(
        "omnigent.server.smart_routing.route_session_harness", _route_to_own_harness
    )
    forwarded: list[bytes] = []
    runner_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda req: (
                forwarded.append(req.content) or httpx.Response(200, json={"status": "accepted"})
            )
        ),
        base_url="http://runner",
    )

    async def _dispatch_child(allowed: frozenset[str] | None) -> list[bool]:
        child = conversation_store.create_conversation(
            title=f"child-{len(on_loop)}", agent_id=polly.id, parent_conversation_id=parent.id
        )
        on_loop[child.id] = []
        res = await orchestration._dispatch_session_event_to_runner(
            child.id,
            child,
            SessionEventInput(
                type="message",
                data={"role": "user", "content": [{"type": "input_text", "text": "go"}]},
            ),
            conversation_store,
            runner_client,
            agent_name=polly.name,
            file_store=file_store,
            artifact_store=artifact_store,
            allowed_harnesses=allowed,
        )
        assert res.item_id is not None
        return on_loop[child.id]

    try:
        unrestricted = await _dispatch_child(None)
        restricted = await _dispatch_child(parse_allowed_harnesses([polly_harness]))
    finally:
        await runner_client.aclose()

    assert len(forwarded) == 2
    assert not any(restricted), restricted
    assert len(restricted) <= len(unrestricted) + 1, (unrestricted, restricted)


async def test_scheduled_harness_resolution_error_fails_the_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A harness that can't be resolved under an allowlist fails the fire through its failure path.

    The fire only records a failed run for ``_CannotLaunchScheduledFire``, so a resolution
    error (here, a bundle that won't load) must arrive as one rather than as a raw exception.
    """
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.scheduled.fire import (
        FireDeps,
        _CannotLaunchScheduledFire,
        _require_scheduled_harness_allowed,
    )

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    state = type("_State", (), {"allowed_harnesses": staticmethod(lambda: ["codex-native"])})()
    fire_deps = FireDeps(
        scheduled_task_store=None,  # type: ignore[arg-type]
        agent_store=agent_store,
        conversation_store=conversation_store,
        permission_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
        app_state=state,
    )
    codex = agent_store.get_by_name("codex-native-ui")
    assert codex is not None

    def _bundle_fails(*_a: Any, **_kw: Any) -> str:
        raise RuntimeError("bundle could not be loaded")

    monkeypatch.setattr(orchestration, "_create_resolved_harness", _bundle_fails)

    with pytest.raises(_CannotLaunchScheduledFire) as exc:
        await _require_scheduled_harness_allowed(fire_deps, None, agent_id=codex.id)
    assert exc.value.error_code == "harness_not_allowed"
    assert isinstance(exc.value.__cause__, RuntimeError)


@pytest.mark.parametrize(("allowed", "admitted"), [(["codex-native"], False), (None, True)])
async def test_timer_admits_its_session_harness_before_waking_it(
    tmp_path: Path, allowed: list[str] | None, admitted: bool
) -> None:
    """A timer on a session the allowlist excludes fails before its runner is woken.

    Waking or initializing the runner starts the session's harness, so the timer's
    dispatch never runs and the run is recorded with ``harness_not_allowed``.
    Unrestricted, the same timer dispatches as before.
    """
    from types import SimpleNamespace

    from omnigent.server.scheduled.fire import FireDeps, _fire_timer

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    conv = conversation_store.create_conversation(title="timer target", agent_id=polly.id)
    state = type("_State", (), {"allowed_harnesses": staticmethod(lambda: allowed)})()
    fire_deps = FireDeps(
        scheduled_task_store=None,  # type: ignore[arg-type]
        agent_store=agent_store,
        conversation_store=conversation_store,
        permission_store=None,
        host_store=None,
        host_registry=None,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
        app_state=state,
    )
    task = SimpleNamespace(
        id="timer_1", session_id=conv.id, name="Timer", host_id=None, user_id=None, kind="timer"
    )
    dispatched: list[str] = []
    finished: list[tuple[str, dict[str, Any]]] = []

    async def _dispatch(target: Any, _task: Any) -> None:
        dispatched.append(target.id)

    class _Recorder:
        async def finish(self, status: str, **kwargs: Any) -> None:
            finished.append((status, kwargs))

    await _fire_timer(fire_deps, task, _Recorder(), _dispatch)  # type: ignore[arg-type]

    if admitted:
        assert dispatched == [conv.id]
        assert finished == [("succeeded", {"conversation_id": conv.id})]
    else:
        assert dispatched == []
        assert len(finished) == 1
        status, details = finished[0]
        assert status == "failed"
        assert details["error_code"] == "harness_not_allowed"
        assert "claude-sdk" in details["error"]


async def test_refused_pending_startup_settles_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pending startup whose harness the allowlist refuses is settled, not rescanned.

    Starting its runner would start the excluded harness, so no runner is launched.
    The startup is marked failed and reported once; a later scan of the host skips it.
    """
    from types import SimpleNamespace

    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.startup_inputs import STARTUP_LABEL, ManagedStartupInputs

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    conv = conversation_store.create_conversation(title="pending start", agent_id=polly.id)
    conversation_store.set_host_id(conv.id, "ab" * 16, workspace="/tmp/pending-start")
    conversation_store.set_labels(conv.id, {STARTUP_LABEL: "pending"})

    launches: list[str] = []
    failures: list[str] = []

    async def _launch(target: Any, *_a: Any, **_kw: Any) -> Any:
        launches.append(target.id)
        raise AssertionError("the excluded harness must not be launched")

    async def _no_housekeeping(*_a: Any, **_kw: Any) -> None:
        return None

    inputs = ManagedStartupInputs(conversation_store, HostRegistry())
    real_report = inputs._report_failure

    async def _record_failure(session_id: str, failure_id: str, message: str, **kw: Any) -> None:
        failures.append(message)
        await real_report(session_id, failure_id, message, **kw)

    monkeypatch.setattr(sessions_facade, "_launch_runner_on_host", _launch)
    monkeypatch.setattr(inputs, "_housekeeping", _no_housekeeping)
    monkeypatch.setattr(inputs, "_report_failure", _record_failure)
    app = SimpleNamespace(state=SimpleNamespace(allowed_harnesses=lambda: ["codex-native"]))
    connection = SimpleNamespace(host_id="ab" * 16)
    try:
        await inputs._recover_session(app, conv.id, connection)  # type: ignore[arg-type]
        await inputs._recover_session(app, conv.id, connection)  # type: ignore[arg-type]
    finally:
        await inputs.shutdown()

    assert launches == []
    assert len(failures) == 1, failures
    assert "claude-sdk" in failures[0]
    settled = conversation_store.get_conversation(conv.id)
    assert settled is not None and settled.labels.get(STARTUP_LABEL) == "failed"


async def test_pending_startup_retries_after_a_transient_harness_read_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A harness that can't be read for a moment leaves the startup pending for a retry.

    Only a harness that is read and refused settles the startup as failed. When the
    read fails, nothing is reported or launched, and the next scan admits the session
    and starts its runner.
    """
    from types import SimpleNamespace

    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import helpers
    from omnigent.server.startup_inputs import STARTUP_LABEL, ManagedStartupInputs

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    host_id = "cd" * 16
    conv = conversation_store.create_conversation(title="pending start", agent_id=polly.id)
    conversation_store.set_host_id(conv.id, host_id, workspace="/tmp/pending-start")
    conversation_store.set_labels(conv.id, {STARTUP_LABEL: "pending"})
    polly_harness = helpers._resolve_harness(conv)
    assert polly_harness

    real_resolve = helpers._resolve_harness
    reads = {"failed": False}

    def _fails_once(target: Any, *a: Any, **kw: Any) -> str | None:
        if target.id == conv.id and not reads["failed"]:
            reads["failed"] = True
            return None  # as when the agent or bundle read fails for a moment
        return real_resolve(target, *a, **kw)

    launches: list[str] = []
    failures: list[str] = []

    async def _launch(target: Any, *_a: Any, **_kw: Any) -> Any:
        launches.append(target.id)
        return SimpleNamespace(error=None, error_code=None, runner_id="runner_started")

    async def _no_housekeeping(*_a: Any, **_kw: Any) -> None:
        return None

    inputs = ManagedStartupInputs(conversation_store, HostRegistry())

    async def _record_failure(
        _session_id: str, _failure_id: str, message: str, **_kw: Any
    ) -> None:
        failures.append(message)

    monkeypatch.setattr(helpers, "_resolve_harness", _fails_once)
    monkeypatch.setattr(sessions_facade, "_launch_runner_on_host", _launch)
    monkeypatch.setattr(inputs, "_housekeeping", _no_housekeeping)
    monkeypatch.setattr(inputs, "_report_failure", _record_failure)
    app = SimpleNamespace(state=SimpleNamespace(allowed_harnesses=lambda: [polly_harness]))
    connection = SimpleNamespace(host_id=host_id)
    try:
        await inputs._recover_session(app, conv.id, connection)  # type: ignore[arg-type]
        after_failed_read = conversation_store.get_conversation(conv.id)
        assert after_failed_read is not None
        assert after_failed_read.labels.get(STARTUP_LABEL) == "pending"
        assert launches == [] and failures == []

        await inputs._recover_session(app, conv.id, connection)  # type: ignore[arg-type]
    finally:
        await inputs.shutdown()

    assert launches == [conv.id]
    assert failures == []


@pytest.mark.parametrize(("agent_read", "settled"), [("missing", True), ("error", False)])
async def test_pending_startup_with_a_missing_agent_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent_read: str, settled: bool
) -> None:
    """An unresolved harness settles the startup only when its agent no longer exists.

    A missing agent row can never resolve, so the startup is failed and reported once
    rather than rescanned forever. A failed agent read may pass, so it stays pending.
    """
    from types import SimpleNamespace

    from omnigent.runtime import _globals
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes import sessions as sessions_facade
    from omnigent.server.routes._sessions import helpers
    from omnigent.server.startup_inputs import STARTUP_LABEL, ManagedStartupInputs

    db_uri = f"sqlite:///{tmp_path / 'chat.db'}"
    agent_store = SqlAlchemyAgentStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    _ensure_default_agents(agent_store, artifact_store, agent_cache)
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
    )
    polly = agent_store.get_by_name("polly")
    assert polly is not None
    host_id = "ef" * 16
    conv = conversation_store.create_conversation(title="pending start", agent_id=polly.id)
    conversation_store.set_host_id(conv.id, host_id, workspace="/tmp/pending-start")
    conversation_store.set_labels(conv.id, {STARTUP_LABEL: "pending"})

    class _AgentStore:
        def get(self, agent_id: str) -> Any:
            if agent_read == "error":
                raise OSError("agent store unavailable")
            return None  # the agent row was deleted

        def __getattr__(self, name: str) -> Any:
            return getattr(agent_store, name)

    launches: list[str] = []
    failures: list[str] = []

    async def _launch(target: Any, *_a: Any, **_kw: Any) -> Any:
        launches.append(target.id)
        raise AssertionError("no runner may start for an unresolved harness")

    async def _no_housekeeping(*_a: Any, **_kw: Any) -> None:
        return None

    inputs = ManagedStartupInputs(conversation_store, HostRegistry())

    async def _record_failure(
        _session_id: str, _failure_id: str, message: str, **_kw: Any
    ) -> None:
        failures.append(message)

    monkeypatch.setattr(helpers, "_resolve_harness", lambda *_a, **_kw: None)
    monkeypatch.setattr(_globals, "_agent_store", _AgentStore())
    monkeypatch.setattr(sessions_facade, "_launch_runner_on_host", _launch)
    monkeypatch.setattr(inputs, "_housekeeping", _no_housekeeping)
    monkeypatch.setattr(inputs, "_report_failure", _record_failure)
    app = SimpleNamespace(state=SimpleNamespace(allowed_harnesses=lambda: ["claude-sdk"]))
    connection = SimpleNamespace(host_id=host_id)
    try:
        await inputs._recover_session(app, conv.id, connection)  # type: ignore[arg-type]
        await inputs._recover_session(app, conv.id, connection)  # type: ignore[arg-type]
    finally:
        await inputs.shutdown()

    assert launches == []
    after = conversation_store.get_conversation(conv.id)
    assert after is not None
    if settled:
        assert after.labels.get(STARTUP_LABEL) == "failed"
        assert len(failures) == 1, failures
        assert "no longer exists" in failures[0]
    else:
        assert after.labels.get(STARTUP_LABEL) == "pending"
        assert failures == []


async def test_patch_continuing_task_onto_disallowed_agent_is_refused(tmp_path: Path) -> None:
    """Changing a continuing task's agent is checked even though it clears the bound session.

    The save-time check for the old session is skipped while that session is
    still bound, so the new agent must be admitted once the binding is cleared.
    """
    app = _build_app(tmp_path, allowed_harnesses=["codex"], scheduled=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        agents = {a["name"]: a["id"] for a in (await client.get("/v1/agents")).json()["data"]}
        session = await client.post(
            "/v1/sessions",
            json={"agent_id": agents["polly"], "harness_override": "codex"},
        )
        assert session.status_code == 201, session.text
        task = await client.post(
            "/v1/scheduled-tasks",
            json={
                "name": "continue-codex",
                "agent_id": agents["polly"],
                "session_id": session.json()["id"],
                "session_mode": "continue",
                "prompt": "check progress",
                "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            },
        )
        assert task.status_code == 200, task.text
        task_id = task.json()["id"]

        patched = await client.patch(
            f"/v1/scheduled-tasks/{task_id}",
            json={"agent_id": agents["cursor-native-ui"]},
        )
        assert patched.status_code == 400, patched.text
        assert "not allowed" in patched.text

        stored = (await client.get(f"/v1/scheduled-tasks/{task_id}")).json()
        assert stored["agent_id"] == agents["polly"]
        assert stored["session_id"] == session.json()["id"]
