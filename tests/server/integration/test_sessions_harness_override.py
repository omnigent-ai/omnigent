"""Integration tests for the session-scoped ``harness_override`` column.

Mirrors ``test_sessions_model_override.py``: create-time persistence,
snapshot read-back, runner-body forwarding (via a ``_get_runner_client``
capture stub), and fail-loud validation. ``harness_override`` is
create-time only — there is intentionally no PATCH path, since the
harness process spawns on the session's first turn.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.native.permission_modes import ACP_PERMISSION_MODE_LABEL_KEY, ACP_PERMISSION_MODES
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY
from tests.server.helpers import create_test_agent
from tests.server.routes.test_factory_identity_sessions import (
    client_for as factory_client_for,  # noqa: F401
)

pytestmark = pytest.mark.asyncio


class _CaptureClient:
    """Runner-client stub that records the POSTed path + body.

    :param captured: Dict the test inspects after the route fires.
    """

    def __init__(self, captured: dict[str, Any]) -> None:
        self._captured = captured

    async def post(self, path: str, *, json: dict[str, Any], **_: Any) -> Any:
        """Record the path + body and return a fake 202 response."""
        self._captured["path"] = path
        self._captured["body"] = json
        self._captured.setdefault("posts", []).append((path, json))

        return httpx.Response(202, json={}, request=httpx.Request("POST", f"http://runner{path}"))

    async def get(self, *_: Any, **__: Any) -> Any:
        raise NotImplementedError


def _stub_runner_client(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Patch ``_get_runner_client`` to return a capturing stub.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: A dict the test inspects after the runner POST runs;
        contains ``path`` and ``body`` for the last POST plus a ``posts``
        list of every ``(path, body)`` pair, once the route fires.
    """
    from omnigent.server.routes import sessions as sessions_mod

    captured: dict[str, Any] = {}

    async def _stub(*_: Any, **__: Any) -> _CaptureClient:
        return _CaptureClient(captured)

    monkeypatch.setattr(sessions_mod, "_get_runner_client", _stub)
    return captured


def _stub_late_runner_bind(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Accept any ``PATCH {runner_id}`` bind and capture the runner POSTs.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: The :func:`_stub_runner_client` capture dict.
    """
    from omnigent.server.routes import sessions as sessions_mod

    async def _skip_relay_readiness(*_: Any, **__: Any) -> None:
        return None

    def _accept_runner_id(_router: Any, raw: str, *, user_id: Any = None) -> str:
        del user_id
        return raw.strip()

    monkeypatch.setattr(sessions_mod, "_ensure_runner_relay_ready", _skip_relay_readiness)
    monkeypatch.setattr(sessions_mod, "_registered_runner_id", _accept_runner_id)
    return _stub_runner_client(monkeypatch)


@pytest.mark.parametrize("override", ["pi", "acp:goose"])
async def test_create_with_harness_override_persists_and_snapshot_reflects(
    client: httpx.AsyncClient,
    override: str,
) -> None:
    """Create-time ``harness_override`` makes the snapshot report it.

    The test bundle declares ``executor.config.harness: claude-sdk``;
    after creating with an override the snapshot's
    ``harness`` must match it — what the runner will actually spawn —
    not the spec's declared value. This is the contract the new-chat
    composer and the attach banner rely on.
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": [], "harness_override": override},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body.get("harness") == override, (
        f"Create response harness is {body.get('harness')!r}, expected {override!r}. "
        f"If this is 'claude-sdk', _resolve_harness ignored the persisted "
        f"override and reported the spec default."
    )

    get = await client.get(f"/v1/sessions/{body['id']}")
    assert get.status_code == 200
    assert get.json().get("harness") == override, (
        "GET snapshot lost the harness override — the column did not "
        "persist or _resolve_harness stopped preferring it."
    )
    listed = (await client.get("/v1/sessions")).json()["data"]
    assert next(item for item in listed if item["id"] == body["id"])["harness"] == override


@pytest.mark.parametrize(
    "named,override,permission_mode",
    [
        (False, "codex-native", None),
        (False, "claude-native", None),
        (False, "claude-native", "plan"),
        (True, "codex-native", None),
        (True, "claude-native", None),
    ],
)
async def test_spec_permission_args_require_matching_effective_harness(
    client: httpx.AsyncClient, named: bool, override: str, permission_mode: str | None
) -> None:
    executor = {"config": {"harness": "codex-native", "permission_mode": "approve-for-me"}}
    agent = await create_test_agent(
        client,
        executor=executor,
        sub_agents=[{"name": "worker", "executor": executor}] if named else None,
    )
    body: dict[str, Any] = {"agent_id": agent["id"], "harness_override": override}
    if named:
        body.update(parent_session_id=agent["_session_id"], sub_agent_name="worker")
    if permission_mode is not None:
        body["permission_mode"] = permission_mode
    created = await client.post("/v1/sessions", json=body)
    assert created.status_code == 201, created.text
    expected = None
    if override == "codex-native":
        expected = [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="auto_review"',
        ]
    elif permission_mode is not None:
        expected = ["--permission-mode", "plan"]
    snapshot = await client.get(f"/v1/sessions/{created.json()['id']}")
    assert snapshot.status_code == 200, snapshot.text
    assert snapshot.json()["harness"] == override
    assert snapshot.json()["terminal_launch_args"] == expected


async def test_create_without_harness_override_reports_spec_default(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No override → the snapshot reports the spec's declared harness.

    Guards the NULL-means-track-the-spec semantics: an un-overridden
    session must keep following the agent bundle's declared harness.
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": []},
    )
    assert resp.status_code == 201, resp.text
    # The test bundle declares claude-sdk (see build_agent_bundle).
    assert resp.json().get("harness") == "claude-sdk"
    override = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": [], "harness_override": "pi"},
    )
    assert override.status_code == 201, override.text
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore

    def reject_single_agent_read(*args: object, **kwargs: object) -> None:
        raise AssertionError("The session list must batch its agent metadata reads")

    monkeypatch.setattr(SqlAlchemyAgentStore, "get", reject_single_agent_read)
    listed = (await client.get("/v1/sessions")).json()["data"]
    assert next(item for item in listed if item["id"] == resp.json()["id"])["harness"] == (
        "claude-sdk"
    )

    def unavailable_bundle(*args: object, **kwargs: object) -> None:
        raise httpx.ConnectError("Artifact service unavailable")

    monkeypatch.setattr(AgentCache, "load", unavailable_bundle)
    monkeypatch.setattr(AgentCache, "load_spec", unavailable_bundle)
    response = await client.get("/v1/sessions")
    assert response.status_code == 200
    listed_by_id = {item["id"]: item for item in response.json()["data"]}
    assert "harness" not in listed_by_id[resp.json()["id"]]
    assert listed_by_id[override.json()["id"]]["harness"] == "pi"


async def test_create_harness_override_alias_canonicalizes(
    client: httpx.AsyncClient,
) -> None:
    """The ``openai-agents-sdk`` alias persists as canonical ``openai-agents``.

    A raw alias on the row would miss the runner's harness-module
    registry at dispatch (it keys on canonical names).
    """
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "harness_override": "openai-agents-sdk",
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json().get("harness") == "openai-agents"


async def test_create_rejects_unknown_harness_override(
    client: httpx.AsyncClient,
) -> None:
    """An unknown harness fails loud at create — no orphan session row."""
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": [], "harness_override": "bogus"},
    )
    assert resp.status_code == 400, (
        f"Unknown harness_override should 400, got {resp.status_code}: {resp.text}"
    )
    assert "bogus" in resp.text


@pytest.mark.parametrize("override", ["pi", "acp:goose"])
async def test_create_rejects_harness_override_for_non_omnigent_agent(
    client: httpx.AsyncClient,
    override: str,
) -> None:
    """Non-omnigent executor types reject the override instead of no-opping.

    Mirrors the CLI's ``--harness`` rule: those executors have no
    ``config.harness``, so accepting the value would silently launch the
    spec's own executor while the snapshot claimed otherwise.
    """
    agent = await create_test_agent(
        client,
        name="sdk-typed-agent",
        # A non-omnigent executor type (claude_sdk rejects the helper's
        # executor.connection, so agents_sdk is the representative here);
        # the helper still injects config.harness, which this executor
        # type simply ignores.
        executor={"type": "agents_sdk", "model": "databricks-gpt-5-4"},
    )
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": [], "harness_override": override},
    )
    assert resp.status_code == 400, (
        f"harness_override on an agents_sdk-typed agent should 400, got "
        f"{resp.status_code}: {resp.text}"
    )
    assert "agents_sdk" in resp.text


@pytest.mark.parametrize("override", ["pi", "acp:goose"])
async def test_runner_first_event_forwards_harness_override(
    client: httpx.AsyncClient,
    override: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A create-time override reaches the runner body on the first event.

    The runner reads ``harness_override`` from the message body in
    ``_resolve_harness_config`` / the TurnDispatch builder — if the
    server drops it here, the session silently runs the spec's declared
    harness while the snapshot claims the override.
    """
    captured = _stub_runner_client(monkeypatch)

    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": [], "harness_override": override},
    )
    assert resp.status_code == 201, resp.text
    sid = resp.json()["id"]

    event = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "first turn"}],
            },
        },
    )
    assert event.status_code == 202, event.text

    assert captured.get("body") is not None, (
        "Runner client was never POSTed to — _forward_event_to_runner "
        "did not run. Check the runner-stub wiring."
    )
    assert captured["body"].get("harness_override") == override, (
        f"First-event runner body missing the create-time harness "
        f"override; got {captured['body'].get('harness_override')!r}. The "
        f"create route did not persist harness_override before the first "
        f"turn, or the forwarding site dropped it."
    )


@pytest.mark.parametrize("override", ["pi", "acp:goose", "claude-native"])
async def test_create_session_init_carries_harness_override(
    client: httpx.AsyncClient,
    factory_client_for,  # noqa: F811
    db_uri: str,
    override: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The create route's runner notification must carry the override.

    With ``initial_items`` the kickoff turn is forwarded before this
    notification lands. A notification that omits the session-init envelope
    leaves the runner resolving the harness from the spec, so init evicts the
    override harness the kickoff turn is already streaming through.
    A native Factory kickoff must record its trusted creator before forwarding.
    """
    from omnigent.server.routes import sessions as sessions_mod

    fields: dict[str, Any] = {}
    forwarded: list[str] = []
    if override.endswith("-native"):
        from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
        from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
        from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
        from tests.server.routes.test_factory_identity_sessions import (
            ALICE,
            HEADERS,
            PROJECT_AGENT_ID,
            _agent_in,
            _project_with_identity,
        )

        client = factory_client_for("factory")
        client.headers.update(HEADERS)
        project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
        parent_headers = _agent_in(db_uri, project_id, agent_id=PROJECT_AGENT_ID)
        parent_id = parent_headers[ORCHESTRATION_SOURCE_HEADER]
        conversations = SqlAlchemyConversationStore(db_uri)
        parent = conversations.get_conversation(parent_id)
        assert parent is not None and parent.runner_id is not None
        fields = {"project_id": project_id, "parent_session_id": parent_id}
        agent = {"id": PROJECT_AGENT_ID}
        original_post = _CaptureClient.post

        async def observe_initial_forward(runner, path, *, json, **kwargs):
            if path.endswith("/events"):
                session = conversations.get_conversation(path.split("/")[-2])
                assert session is not None
                assert session.runner_id == parent.runner_id
                assert session.labels.get(_TURN_ACTOR_LABEL) == ALICE
                forwarded.append(session.id)
            return await original_post(runner, path, json=json, **kwargs)

        monkeypatch.setattr(_CaptureClient, "post", observe_initial_forward)
    else:
        agent = await create_test_agent(client)
    captured = _stub_runner_client(monkeypatch)

    async def _skip_relay_readiness(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(sessions_mod, "_ensure_runner_relay_ready", _skip_relay_readiness)

    resp = await client.post(
        "/v1/sessions",
        json={
            **fields,
            "agent_id": agent["id"],
            "harness_override": override,
            "initial_items": [
                {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "kickoff"}],
                    },
                }
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    if override.endswith("-native"):
        assert forwarded == [resp.json()["id"]]

    init_posts = [body for path, body in captured.get("posts", []) if path == "/v1/sessions"]
    assert init_posts, (
        "The create route never notified the runner about the new session — "
        "check the runner-stub wiring."
    )
    snapshot = init_posts[-1].get("session_init", {}).get("snapshot", {})
    assert snapshot.get("harness_override") == override, (
        f"Session-init notification lost the create-time harness override; "
        f"got {init_posts[-1]!r}. The runner then resolves the harness from "
        f"the spec and spawns that one instead."
    )
    assert init_posts[-1].get("session_init", {}).get("suppress_recovery_turn") is True, (
        f"The create-time init must suppress the runner's recovery turn — the "
        f"kickoff was already forwarded, so recovery would run it twice; got "
        f"{init_posts[-1]!r}."
    )


@pytest.mark.parametrize("override", ["pi", "acp:goose"])
async def test_patch_rebind_init_carries_harness_override(
    client: httpx.AsyncClient,
    override: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The PATCH rebind's runner notification must carry the override.

    The external-host launch binds a runner after create via
    ``PATCH {runner_id}``; the recovery turn that then executes any seeded
    ``initial_items`` resolves its harness from session init. A bare legacy
    body loses the override, so the kickoff runs on the spec's harness.
    """
    captured = _stub_late_runner_bind(monkeypatch)

    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "harness_override": override},
    )
    assert resp.status_code == 201, resp.text
    sid = resp.json()["id"]
    captured.pop("posts", None)

    patch = await client.patch(f"/v1/sessions/{sid}", json={"runner_id": "runner_bound_late"})
    assert patch.status_code == 200, patch.text

    init_posts = [body for path, body in captured.get("posts", []) if path == "/v1/sessions"]
    assert init_posts, (
        "The PATCH rebind never notified the runner about the session — "
        "check the runner-stub wiring."
    )
    snapshot = init_posts[-1].get("session_init", {}).get("snapshot", {})
    assert snapshot.get("harness_override") == override, (
        f"Rebind session-init notification lost the harness override; got "
        f"{init_posts[-1]!r}. The runner then resolves the harness from the "
        f"spec, and the kickoff recovery turn runs on the wrong harness."
    )
    assert not init_posts[-1].get("session_init", {}).get("suppress_recovery_turn"), (
        f"The rebind init must keep recovery enabled — on rebind the recovery "
        f"turn is what runs the pending seeded kickoff; got {init_posts[-1]!r}."
    )


async def test_patch_bind_side_chat_init_suppresses_recovery_turn(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copied sub-agent completion must not start a side-chat recovery turn."""
    captured = _stub_late_runner_bind(monkeypatch)

    agent = await create_test_agent(client)
    source = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert source.status_code == 201, source.text
    notice = "[System: sub-agent worker finished. Summarize its result.]"
    seeded = await client.post(
        f"/v1/sessions/{source.json()['id']}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": notice}],
                },
            },
        },
    )
    assert seeded.status_code in (200, 202), seeded.text
    fork = await client.post(
        f"/v1/sessions/{source.json()['id']}/fork",
        json={"title": "Side chat", "side_chat": True},
    )
    assert fork.status_code == 201, fork.text
    items = await client.get(f"/v1/sessions/{fork.json()['id']}/items")
    assert items.status_code == 200, items.text
    assert notice in items.text
    captured.pop("posts", None)

    patch = await client.patch(
        f"/v1/sessions/{fork.json()['id']}", json={"runner_id": "runner_bound_late"}
    )
    assert patch.status_code == 200, patch.text

    init_posts = [body for path, body in captured.get("posts", []) if path == "/v1/sessions"]
    assert init_posts, "The side-chat bind never notified the runner about the session."
    assert init_posts[-1].get("session_init", {}).get("suppress_recovery_turn") is True, (
        f"The side-chat bind init must suppress the recovery turn; got {init_posts[-1]!r}."
    )
    # The Claude launch reads this label to mark the copied history as reference only.
    labels = init_posts[-1]["session_init"]["snapshot"]["labels"]
    assert labels.get(SIDE_CHAT_LABEL_KEY) == "1", init_posts[-1]


async def test_runner_body_omits_harness_override_when_unset(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No override → the runner body carries no ``harness_override`` key.

    The runner treats a present key as an explicit override; sending the
    spec default redundantly would defeat NULL-means-track-the-spec when
    bundles update between turns.
    """
    captured = _stub_runner_client(monkeypatch)

    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "initial_items": []},
    )
    assert resp.status_code == 201, resp.text
    sid = resp.json()["id"]

    event = await client.post(
        f"/v1/sessions/{sid}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
            },
        },
    )
    assert event.status_code == 202, event.text
    assert captured.get("body") is not None
    assert "harness_override" not in captured["body"]


async def test_acp_selection_does_not_require_server_configuration(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    (tmp_path / "config.yaml").write_text("{}\n")
    agent = await create_test_agent(client)
    response = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "harness_override": "acp:runner-only"}
    )
    assert response.status_code == 201, response.text
    assert response.json()["harness"] == "acp:runner-only"


@pytest.mark.parametrize("override", ["acp:", "acp:Goose", "acp:goose/other", "acp: goose"])
async def test_rejects_malformed_acp_selection(client: httpx.AsyncClient, override: str) -> None:
    agent = await create_test_agent(client)
    response = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "harness_override": override}
    )
    assert response.status_code == 400, response.text
    assert "invalid ACP agent identifier" in response.text


@pytest.mark.parametrize("extra", [0, 1, 100])
@pytest.mark.parametrize("with_other_overrides", [False, True])
@pytest.mark.parametrize("seed_effort", [False, True])
async def test_override_storage_limit_is_checked_before_create(
    client: httpx.AsyncClient, extra: int, with_other_overrides: bool, seed_effort: bool
) -> None:
    import json

    from omnigent.db.db_models import SqlConversation
    from omnigent.runtime import get_conversation_store

    executor = {"type": "omnigent", "config": {"harness": "claude-sdk"}}
    if seed_effort:
        executor["reasoning_effort"] = "high"
    agent = await create_test_agent(client, executor=executor)
    overrides = {"harness_override": "acp:"}
    if seed_effort:
        overrides["reasoning_effort"] = "high"
    if with_other_overrides:
        overrides.update(
            {
                "model_override": "model-" + "a" * 120,
                "reasoning_effort": "high",
                "cost_control_mode_override": "off",
                "subagent_routing_override": "on",
            }
        )
    limit = SqlConversation.__table__.c.session_overrides.type.length
    overhead = len(json.dumps(overrides, separators=(",", ":")))
    overrides["harness_override"] += "a" * (limit - overhead + extra)
    store = get_conversation_store()
    before = {conv.id for conv in store.list_conversations().data}
    requested = dict(overrides)
    if seed_effort:
        requested.pop("reasoning_effort", None)
    response = await client.post("/v1/sessions", json={"agent_id": agent["id"], **requested})
    after = {conv.id for conv in store.list_conversations().data}
    if extra:
        assert after == before, "Oversized input left a persisted session"
        assert response.status_code == 400, response.text
        assert "session overrides" in response.text.lower()
    else:
        assert response.status_code == 201, response.text
        assert after - before == {response.json()["id"]}
        assert response.json()["harness"] == overrides["harness_override"]


async def test_override_growth_rejects_patch_without_mutation(client: httpx.AsyncClient) -> None:
    import json

    from omnigent.db.db_models import SqlConversation
    from omnigent.runtime import get_conversation_store

    agent = await create_test_agent(client)
    limit = SqlConversation.__table__.c.session_overrides.type.length
    harness = "acp:" + "a" * (
        limit - len(json.dumps({"harness_override": "acp:"}, separators=(",", ":")))
    )
    created = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "harness_override": harness}
    )
    assert created.status_code == 201, created.text
    session = created.json()["id"]
    response = await client.patch(
        f"/v1/sessions/{session}",
        json={"model_override": "another-model", "title": "must not persist"},
    )
    assert response.status_code == 400, response.text
    assert "session overrides" in response.text.lower()
    conv = get_conversation_store().get_conversation(session)
    assert conv.harness_override == harness
    assert conv.model_override is None
    assert conv.title != "must not persist"


async def test_acp_permission_mode_is_stamped_on_the_session_and_sent_in_the_runner_init(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A New Chat ACP mode is validated, kept as the session's label, and sent in its init.

    A client-supplied label for the key is replaced by the validated mode, so a label
    can't set a mode the create path would refuse. The runner reads the mode from the
    init snapshot's own field, so the turn doesn't carry it.
    """
    captured = _stub_runner_client(monkeypatch)
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "harness_override": "antigravity-acp",
            "permission_mode": "acceptEdits",
            "labels": {ACP_PERMISSION_MODE_LABEL_KEY: "bypassPermissions"},
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["labels"][ACP_PERMISSION_MODE_LABEL_KEY] == "acceptEdits"

    event = await client.post(
        f"/v1/sessions/{resp.json()['id']}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        },
    )
    assert event.status_code == 202, event.text
    (init,) = [body for path, body in captured["posts"] if path == "/v1/sessions"]
    assert init["session_init"]["snapshot"]["acp_permission_mode"] == "acceptEdits"
    assert {"acp_permission_mode", "session_acp_permission_mode"}.isdisjoint(captured["body"])


@pytest.mark.parametrize("mode", ACP_PERMISSION_MODES["antigravity-acp"])
async def test_a_persons_new_acp_session_takes_every_mode_new_chat_offers(
    client: httpx.AsyncClient, mode: str
) -> None:
    """New Chat offers each of these modes, Skip permissions included, for a top-level create."""
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "harness_override": "antigravity-acp",
            "permission_mode": mode,
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["labels"][ACP_PERMISSION_MODE_LABEL_KEY] == mode


@pytest.mark.parametrize("creator", ["child-session", "agent-request"])
async def test_acp_create_by_an_agent_or_as_a_child_refuses_a_mode_that_skips_approval(
    client: httpx.AsyncClient, creator: str
) -> None:
    """Only a person's own top-level session may skip approval; an agent could be steered to."""
    agent = await create_test_agent(client)
    body: dict[str, Any] = {
        "agent_id": agent["id"],
        "harness_override": "antigravity-acp",
        "permission_mode": "bypassPermissions",
    }
    headers: dict[str, str] = {}
    if creator == "child-session":
        parent = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
        assert parent.status_code == 201, parent.text
        body["parent_session_id"] = parent.json()["id"]
    else:
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = "runner-token"
    resp = await client.post("/v1/sessions", json=body, headers=headers)
    assert resp.status_code == 400, resp.text
    assert "skips approval" in resp.text


@pytest.mark.parametrize(
    "condition",
    [
        "agent-request",
        "child-session",
        "worker",
        "automation",
        "identity",
        "continuation",
        "role",
        "approval-required",
    ],
)
async def test_only_a_persons_own_top_level_create_may_skip_approval(
    client: httpx.AsyncClient, condition: str
) -> None:
    """Each sign of an agent, automation or managed session makes the create not in person.

    **What breaks if this fails**: a session an agent or automation starts takes
    bypassPermissions, which a steered creator could pick to run unasked.
    """
    from starlette.requests import Request

    from omnigent.native.permission_modes import created_session_launch_args
    from omnigent.planes.api import RoleSessionRequest
    from omnigent.runtime import get_conversation_store
    from omnigent.server.routes._sessions.orchestration import _person_creates_top_level
    from omnigent.server.schemas import SessionCreateRequest

    agent = await create_test_agent(client)
    source = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert source.status_code == 201, source.text
    source_conv = get_conversation_store().get_conversation(source.json()["id"])
    assert source_conv is not None
    headers = [(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(), b"runner-token")]
    request = Request({"type": "http", "headers": headers if condition == "agent-request" else []})
    body = SessionCreateRequest(
        agent_id=agent["id"],
        parent_session_id=source_conv.id if condition == "child-session" else None,
    )
    role = RoleSessionRequest(
        workspace_id=1,
        project_id="a" * 32,
        identity_id="b" * 32,
        start_key="start",
        user_id=None,
        title="Role",
    )
    signs: dict[str, Any] = {
        "created_by": source_conv if condition == "worker" else None,
        "created_by_scheduled_task_id": "task-1" if condition == "automation" else None,
        "identity_source_session_id": source_conv.id if condition == "identity" else None,
        "continuation": source_conv if condition == "continuation" else None,
        "role_session": role if condition == "role" else None,
        "approval_required": condition == "approval-required",
    }
    in_person = Request({"type": "http", "headers": []})
    plain = SessionCreateRequest(agent_id=agent["id"])
    unset = {key: (False if key == "approval_required" else None) for key in signs}
    assert _person_creates_top_level(in_person, plain, **unset)

    person_top_level = _person_creates_top_level(request, body, **signs)
    assert not person_top_level
    with pytest.raises(ValueError, match="skips approval"):
        created_session_launch_args(
            "antigravity-acp", "bypassPermissions", person_top_level=person_top_level
        )


@pytest.mark.parametrize("via", ["agent", "config-path"])
@pytest.mark.parametrize(
    ("parent_mode", "child_mode", "factory_on"),
    [
        ("acceptEdits", "acceptEdits", False),
        ("bypassPermissions", "bypassPermissions", False),
        ("plan", None, False),
        ("bypassPermissions", None, True),
    ],
)
async def test_acp_sub_agent_starts_in_its_parents_mode(
    client: httpx.AsyncClient,
    factory_client_for,  # noqa: F811
    db_uri: str,
    parent_mode: str,
    child_mode: str | None,
    factory_on: bool,
    via: str,
) -> None:
    """A child with no mode of its own takes its parent's, Skip permissions included.

    Plan stays with the parent, as for native children, so its child keeps the agent default.
    In a Factory-active project a mode that skips approval isn't inherited, so the child
    asks. A child from an agent or from an uploaded config (``config_path``) inherits alike.
    """
    import json

    from omnigent.runtime import get_conversation_store
    from tests.server.helpers import build_agent_bundle

    store = get_conversation_store()
    project_fields: dict[str, str] = {}
    if factory_on:
        from omnigent.stores.conversation_store.sqlalchemy_store import (
            SqlAlchemyConversationStore,
        )
        from tests.server.routes.test_factory_identity_sessions import (
            HEADERS,
            _project_with_identity,
        )

        client = factory_client_for("factory")
        client.headers.update(HEADERS)
        project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
        project_fields = {"project_id": project_id}
        store = SqlAlchemyConversationStore(db_uri)
    agent = await create_test_agent(client)
    parent = await client.post(
        "/v1/sessions",
        json={
            **project_fields,
            "agent_id": agent["id"],
            "harness_override": "antigravity-acp",
            "permission_mode": parent_mode,
        },
    )
    assert parent.status_code == 201, parent.text
    # The child shares its parent's runner, so it runs on the parent's host.
    store.set_runner_id(parent.json()["id"], "runner-parent")

    if via == "agent":
        child = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "harness_override": "antigravity-acp",
                "parent_session_id": parent.json()["id"],
            },
        )
    else:
        bundle = build_agent_bundle(
            name="acp-child",
            executor={"type": "omnigent", "config": {"harness": "antigravity-acp"}},
            include_llm=False,
        )
        child = await client.post(
            "/v1/sessions",
            data={"metadata": json.dumps({"parent_session_id": parent.json()["id"]})},
            files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        )
    assert child.status_code == 201, child.text
    child_id = child.json().get("id") or child.json()["session_id"]
    labels = store.get_conversation(child_id).labels
    assert labels.get(ACP_PERMISSION_MODE_LABEL_KEY) == child_mode


async def test_acp_create_without_a_mode_keeps_the_label_absent(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session without a picked mode forwards none, so the agent's own mode applies.

    A client's event data naming a mode, under the key a runner reads or the one older
    runners read, doesn't reach the runner either.
    """
    captured = _stub_runner_client(monkeypatch)
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "initial_items": [],
            "harness_override": "antigravity-acp",
            "labels": {ACP_PERMISSION_MODE_LABEL_KEY: "acceptEdits"},
        },
    )
    assert resp.status_code == 201, resp.text
    assert ACP_PERMISSION_MODE_LABEL_KEY not in resp.json()["labels"]
    event = await client.post(
        f"/v1/sessions/{resp.json()['id']}/events",
        json={
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "hi"}],
                "acp_permission_mode": "bypassPermissions",
                "session_acp_permission_mode": "bypassPermissions",
            },
        },
    )
    assert event.status_code == 202, event.text
    (init,) = [body for path, body in captured["posts"] if path == "/v1/sessions"]
    assert init["session_init"]["snapshot"]["acp_permission_mode"] is None
    assert {"acp_permission_mode", "session_acp_permission_mode"}.isdisjoint(captured["body"])


async def test_acp_permission_mode_cannot_be_edited_after_create(
    client: httpx.AsyncClient,
) -> None:
    """Only create sets the ACP mode, so an edit can't bypass its validation."""
    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "harness_override": "antigravity-acp",
            "permission_mode": "acceptEdits",
        },
    )
    assert resp.status_code == 201, resp.text
    edit = await client.patch(
        f"/v1/sessions/{resp.json()['id']}",
        json={"labels": {ACP_PERMISSION_MODE_LABEL_KEY: "bypassPermissions"}},
    )
    assert edit.status_code == 400, edit.text
    assert "set when it is created" in edit.text
