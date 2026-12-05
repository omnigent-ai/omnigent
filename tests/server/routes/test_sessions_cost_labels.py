"""Cross-user tests for runner-proven ``omnigent.*`` and ``cost_control.*`` labels.

The cost advisor writes the ``cost_control.plan`` conversation label (its
per-turn brain-model verdict, surfaced in the UI), so client-supplied
label writes must not be able to set it: an editor who could PATCH the
verdict could spoof the cost telemetry for a session. The runner-written
bridge ids and sub-agent ids get the same protection on PATCH. These tests
drive the real ``PATCH /v1/sessions/{id}`` and JSON ``POST /v1/sessions``
routes against file-backed SQLite stores with header auth and assert:

- neither an editor (Bob) nor the owner (Alice) can write
  ``cost_control.*`` labels from an ordinary client;
- the session's bound runner CAN, by proving itself with its tunnel
  binding token (token-bound runner id or server allow-list);
- a client or another session's agent cannot PATCH a runner-owned key,
  while the bound runner can, and the ``/clear`` rotation marker stays
  client-writable;
- single-user servers skip the proof gate (local runners may register under
  stable, non-token-bound ids);
- session creation rejects ``cost_control.*`` seeds outright;
- session creation refuses sub-agent ids unless the dispatching runner proves it
  (the child's inherited runner), and refuses them from agent calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.errors import OmnigentError
from omnigent.runner.identity import (
    OMNIGENT_INTERNAL_WS_ORIGIN,
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.agent_session_scope import AgentSessionScope
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.permission_store.sqlalchemy_store import (
    SqlAlchemyPermissionStore,
)

ALICE = "alice@example.com"
BOB = "bob@example.com"

# Label key used as a concrete test target for the cost_control.* namespace
# guard. The full parse/serialize logic was removed with the cost_advisor;
# the namespace protection in sessions.py still applies to this key.
COST_CONTROL_PLAN_LABEL = "cost_control.plan"

# The binding token the test runner presents; its token-bound id is what
# the session's runner_id must equal for the write to be authorized.
_RUNNER_TOKEN = "test-binding-token-abc123"

# A forged v3 verdict body — content is irrelevant to the gate (it rejects
# on the key, before any parsing), but keep it realistic.
_FORGED_PLAN = (
    '{"version":3,"tier":"expensive","model":"databricks-claude-opus-4-8",'
    '"applied":true,"rationale":"forged","turn_anchor":"2026-06-10T00:00:00+00:00"}'
)


@pytest.fixture
def stores(
    db_uri: str,
) -> tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore]:
    """Real file-backed stores backing the routes under test.

    :param db_uri: Per-test SQLite URI from the root conftest.
    :returns: ``(conversation_store, agent_store, permission_store)``.
    """
    return (
        SqlAlchemyConversationStore(db_uri),
        SqlAlchemyAgentStore(db_uri),
        SqlAlchemyPermissionStore(db_uri),
    )


def _install_error_handler(app: FastAPI) -> None:
    """Mirror ``create_app()``'s OmnigentError → HTTP translation.

    :param app: The bare test app mounting only the sessions router.
    """

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(request: Request, exc: OmnigentError) -> JSONResponse:
        """Translate OmnigentError to its HTTP status."""
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )


def _multi_user_app(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    *,
    runner_tunnel_runner_ids: frozenset[str] | None = None,
    artifact_store: LocalArtifactStore | None = None,
) -> FastAPI:
    """Build a multi-user app (header auth + real permission store).

    :param stores: The shared store fixture.
    :param runner_tunnel_runner_ids: Optional server tunnel-token
        allow-list, e.g. ``frozenset({"pool-token"})``.
    :param artifact_store: Optional artifact store, required only by
        the multipart bundled-create test.
    :returns: A FastAPI app mounting the sessions router at ``/v1``.
    """
    conversation_store, agent_store, permission_store = stores
    auth_provider = UnifiedAuthProvider(source="header")
    app = FastAPI()
    _install_error_handler(app)
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    # The session-create path reads the agent scope and the tunnel allow-list, as the real app
    # sets them.
    app.state.agent_session_scope = AgentSessionScope(
        conversation_store, permission_store=permission_store, auth_provider=auth_provider
    )
    app.state.runner_tunnel_runner_ids = runner_tunnel_runner_ids
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            artifact_store=artifact_store,
            auth_provider=auth_provider,
            permission_store=permission_store,
            runner_tunnel_runner_ids=runner_tunnel_runner_ids,
        ),
        prefix="/v1",
    )
    return app


def _single_user_app(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> FastAPI:
    """Build a single-user app (no auth provider, no permission store).

    :param stores: The shared store fixture.
    :returns: A FastAPI app mounting the sessions router at ``/v1``.
    """
    conversation_store, agent_store, _ = stores
    app = FastAPI()
    _install_error_handler(app)
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    app.state.agent_session_scope = AgentSessionScope(
        conversation_store, permission_store=None, auth_provider=None
    )
    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
        ),
        prefix="/v1",
    )
    return app


def _seed_session(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    *,
    owner: str | None = ALICE,
    editor: str | None = None,
    runner_id: str | None = None,
) -> str:
    """Create a session-shaped conversation with optional grants/runner.

    :param stores: The shared store fixture.
    :param owner: User granted ``LEVEL_OWNER``, or ``None`` to skip
        grants entirely (single-user app).
    :param editor: Optional user granted ``LEVEL_EDIT``,
        e.g. ``"bob@example.com"``.
    :param runner_id: Optional runner id to bind, e.g. the
        token-bound id of :data:`_RUNNER_TOKEN`.
    :returns: The new session/conversation id.
    """
    conversation_store, agent_store, permission_store = stores
    if agent_store.get("087b7cb7ac30abf4debfaa578d052ec6") is None:
        agent_store.create(
            agent_id="087b7cb7ac30abf4debfaa578d052ec6",
            name="test-agent",
            bundle_location="087b7cb7ac30abf4debfaa578d052ec6/bundle",
        )
    conv = conversation_store.create_conversation(
        title="advised session", agent_id="087b7cb7ac30abf4debfaa578d052ec6"
    )
    if owner is not None:
        permission_store.ensure_user(owner)
        permission_store.grant(owner, conv.id, LEVEL_OWNER)
    if editor is not None:
        permission_store.ensure_user(editor)
        permission_store.grant(editor, conv.id, LEVEL_EDIT)
    if runner_id is not None:
        conversation_store.replace_runner_id(conv.id, runner_id)
    return conv.id


# ── PATCH: ordinary clients are rejected ─────────────────────────────────────


def test_editor_cannot_patch_cost_control_plan(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """Bob (edit access, no runner token) cannot overwrite the plan
    label — the exact attack from the swarm finding: an editor forging
    ``cost_control.plan`` to steer later enforcement/telemetry."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, editor=BOB)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN}},
        headers={"X-Forwarded-Email": BOB},
    )
    # 403, not 200-with-drop: the reserved write fails loud.
    assert resp.status_code == 403
    assert "cost_control" in resp.json()["error"]["message"]
    # The forged verdict never reached the store, so readers still see no
    # verdict label.
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert COST_CONTROL_PLAN_LABEL not in conv.labels


def test_owner_without_runner_proof_cannot_patch_cost_control_plan(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """Even the session OWNER cannot write the namespace from an
    ordinary client: the plan is policy state owned by the runner-side
    advisor, not user preference — an owner forging a permissive plan
    would spoof their cost telemetry."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN}},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert resp.status_code == 403
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert COST_CONTROL_PLAN_LABEL not in conv.labels


def test_rejected_reserved_write_leaves_other_fields_untouched(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """The gate runs BEFORE any store mutation: a mixed PATCH (title +
    reserved label) must not half-apply — a changed title alongside a
    403 would mean the route mutated state before authorizing."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={
            "title": "smuggled rename",
            "labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN},
        },
        headers={"X-Forwarded-Email": ALICE},
    )
    assert resp.status_code == 403
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    # Title kept its seeded value — nothing was applied pre-rejection.
    assert conv.title == "advised session"
    assert COST_CONTROL_PLAN_LABEL not in conv.labels


def test_wrong_runner_token_is_rejected(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """A token bound to a DIFFERENT runner than the session's must not
    authorize the write — otherwise any runner-holding user could forge
    plans on someone else's sessions."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, runner_id=token_bound_runner_id(_RUNNER_TOKEN))

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN}},
        headers={
            "X-Forwarded-Email": ALICE,
            RUNNER_TUNNEL_TOKEN_HEADER: "some-other-runners-token",
        },
    )
    assert resp.status_code == 403
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert COST_CONTROL_PLAN_LABEL not in conv.labels


def test_editor_can_still_patch_ordinary_labels(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """The gate is namespace-scoped: an editor's write of ordinary
    labels still succeeds — over-blocking would regress every existing
    labels client."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, editor=BOB)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {"team": "ml"}},
        headers={"X-Forwarded-Email": BOB},
    )
    assert resp.status_code == 200
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert conv.labels["team"] == "ml"


# ── PATCH: the bound runner's write keeps working ────────────────────────────


def test_bound_runner_token_authorizes_plan_write(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """The advisor's own persist path: a PATCH carrying the binding
    token whose token-bound id IS the session's runner id succeeds and
    lands the verdict in the store, where readers parse it back. If this
    403'd, the naive-deny trap would be sprung — the feature breaks on
    every multi-user server."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, runner_id=token_bound_runner_id(_RUNNER_TOKEN))

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN}},
        headers={
            # The runner authenticates as the session's user (Alice) —
            # the token is what proves it's the runner, not the email.
            "X-Forwarded-Email": ALICE,
            RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN,
        },
    )
    assert resp.status_code == 200
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    # The write landed in the store.
    assert conv.labels.get(COST_CONTROL_PLAN_LABEL) == _FORGED_PLAN


def test_allowlisted_pool_token_authorizes_plan_write(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """Managed runner pools register under STABLE runner ids, so their
    proof is allow-list membership (the same trust model as the tunnel
    route), not a token-bound id match."""
    conversation_store = stores[0]
    app = _multi_user_app(
        stores, runner_tunnel_runner_ids=frozenset({token_bound_runner_id("pool-token")})
    )
    # Stable id: deliberately NOT derived from any token.
    conv_id = _seed_session(stores, runner_id="runner_stable_pool_1")

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN}},
        headers={
            "X-Forwarded-Email": ALICE,
            RUNNER_TUNNEL_TOKEN_HEADER: "pool-token",
        },
    )
    assert resp.status_code == 200
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert COST_CONTROL_PLAN_LABEL in conv.labels


def test_single_user_server_skips_the_gate(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """No permission store = single-user mode: the advisor's persist
    must work without any token (local runners may register under a
    stable id unrelated to their token), and there is no second user
    to forge against."""
    conversation_store = stores[0]
    app = _single_user_app(stores)
    conv_id = _seed_session(stores, owner=None)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN}},
    )
    assert resp.status_code == 200
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert COST_CONTROL_PLAN_LABEL in conv.labels


# ── Create: no client may seed the namespace ─────────────────────────────────


def test_create_session_rejects_cost_control_label_seed(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """``POST /v1/sessions`` with a ``cost_control.*`` label seed fails
    400: no runner can be bound at create time, so there is no
    legitimate writer — a seeded forged verdict would spoof the cost telemetry
    from turn one."""
    _seed_session(stores)  # ensures ag_test exists
    app = _multi_user_app(stores)

    resp = TestClient(app).post(
        "/v1/sessions",
        json={
            "agent_id": "087b7cb7ac30abf4debfaa578d052ec6",
            "labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN},
        },
        # Sentinel Origin: first-party client past the require_trusted_origin guard.
        headers={"X-Forwarded-Email": ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    assert resp.status_code == 400
    assert "cost_control" in resp.json()["error"]["message"]


def test_bundled_create_rejects_cost_control_label_seed(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    tmp_path: Path,
) -> None:
    """The multipart bundled-create shape is gated too: its metadata
    carries the same client-supplied ``labels`` and persists them via
    ``create_session_with_agent`` — an ungated second door for the same
    forgery."""
    import json as _json

    from tests.server.helpers import build_agent_bundle

    app = _multi_user_app(stores, artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")))
    bundle = build_agent_bundle(name="test-agent")
    resp = TestClient(app).post(
        "/v1/sessions",
        data={
            "metadata": _json.dumps({"labels": {COST_CONTROL_PLAN_LABEL: _FORGED_PLAN}}),
        },
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
        # Sentinel Origin: first-party client past the require_trusted_origin guard.
        headers={"X-Forwarded-Email": ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    assert resp.status_code == 400
    assert "cost_control" in resp.json()["error"]["message"]


def test_create_session_with_ordinary_labels_succeeds(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """Counterpart of the rejection above: ordinary label seeds still
    work, proving the create gate is namespace-scoped too."""
    conversation_store = stores[0]
    _seed_session(stores)  # ensures ag_test exists
    app = _multi_user_app(stores)

    resp = TestClient(app).post(
        "/v1/sessions",
        json={"agent_id": "087b7cb7ac30abf4debfaa578d052ec6", "labels": {"team": "ml"}},
        # Sentinel Origin: first-party client past the require_trusted_origin guard.
        headers={"X-Forwarded-Email": ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    assert resp.status_code == 201
    conv = conversation_store.get_conversation(resp.json()["id"])
    assert conv is not None
    assert conv.labels["team"] == "ml"


# ── PATCH: runner-owned omnigent.* keys need the bound runner ────────────────

# Written by the session's bound runner after create.
_RUNNER_OWNED_LABEL_KEYS = (
    "omnigent.subagent.dispatch_id",
    "omnigent.subagent.delivered_id",
    "omnigent.claude_native.bridge_id",
    "omnigent.codex_native.bridge_id",
    "omnigent.antigravity_native.bridge_id",
    "omnigent.opencode_native.bridge_id",
)
_BRIDGE_ID_LABEL_KEY = "omnigent.claude_native.bridge_id"
_RUNNER_OWNED_VALUE = "runner_value_1"


@pytest.mark.parametrize("label_key", _RUNNER_OWNED_LABEL_KEYS)
def test_bound_runner_token_writes_each_runner_owned_key(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    label_key: str,
) -> None:
    """The session's runner writes its own bridge and sub-agent ids over PATCH."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, runner_id=token_bound_runner_id(_RUNNER_TOKEN))

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {label_key: _RUNNER_OWNED_VALUE}},
        headers={"X-Forwarded-Email": ALICE, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN},
    )
    assert resp.status_code == 200
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert conv.labels.get(label_key) == _RUNNER_OWNED_VALUE


def test_editor_cannot_patch_subagent_dispatch_id(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """Bob (edit access, no runner token) cannot stamp a sub-agent dispatch id,
    which the runner uses to decide what a child's result delivers."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, editor=BOB)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {"omnigent.subagent.dispatch_id": _RUNNER_OWNED_VALUE}},
        headers={"X-Forwarded-Email": BOB},
    )
    assert resp.status_code == 403
    assert "runner-owned" in resp.json()["error"]["message"]
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert "omnigent.subagent.dispatch_id" not in conv.labels


def test_owner_without_runner_proof_cannot_patch_bridge_id(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """Even the owner cannot repoint a session at another bridge directory from
    an ordinary client; the bridge id selects which transcript the runner attaches to."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {_BRIDGE_ID_LABEL_KEY: "conv_victim"}},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert resp.status_code == 403
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert _BRIDGE_ID_LABEL_KEY not in conv.labels


def test_other_runners_token_cannot_patch_runner_owned_key(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """A token bound to a different runner than the session's does not prove the write."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, runner_id=token_bound_runner_id(_RUNNER_TOKEN))

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {"omnigent.subagent.delivered_id": _RUNNER_OWNED_VALUE}},
        headers={
            "X-Forwarded-Email": ALICE,
            RUNNER_TUNNEL_TOKEN_HEADER: "some-other-runners-token",
        },
    )
    assert resp.status_code == 403
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert "omnigent.subagent.delivered_id" not in conv.labels


def test_agent_call_with_bound_runner_token_cannot_patch_runner_owned_key(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """An agent's named call from another session on the same runner carries that
    runner's token, so the token alone must not reach a sibling session's ids."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    runner_id = token_bound_runner_id(_RUNNER_TOKEN)
    target_id = _seed_session(stores, runner_id=runner_id)
    calling_id = _seed_session(stores, runner_id=runner_id)

    resp = TestClient(app).patch(
        f"/v1/sessions/{target_id}",
        json={"labels": {"omnigent.subagent.dispatch_id": _RUNNER_OWNED_VALUE}},
        headers={
            "X-Forwarded-Email": ALICE,
            ORCHESTRATION_SOURCE_HEADER: calling_id,
            RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN,
        },
    )
    assert resp.status_code == 403
    assert "tool call" in resp.json()["error"]["message"]
    conv = conversation_store.get_conversation(target_id)
    assert conv is not None
    assert "omnigent.subagent.dispatch_id" not in conv.labels


def test_mixed_patch_with_runner_owned_key_leaves_other_fields_untouched(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """The runner-owned gate runs before any mutation, so a refused PATCH applies no title."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, editor=BOB)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={
            "title": "smuggled rename",
            "labels": {"omnigent.subagent.dispatch_id": _RUNNER_OWNED_VALUE},
        },
        headers={"X-Forwarded-Email": BOB},
    )
    assert resp.status_code == 403
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert conv.title == "advised session"


def test_clear_rotation_marker_is_the_one_client_bridge_write(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """The claude /clear hook re-keys the superseded session to its own ``-cleared``
    bridge dir with a plain owner PATCH; that exact value stays writable."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores)
    marker = f"{conv_id}-cleared"

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {_BRIDGE_ID_LABEL_KEY: marker}},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert resp.status_code == 200
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert conv.labels.get(_BRIDGE_ID_LABEL_KEY) == marker


def test_clear_marker_for_another_session_is_refused(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """The exemption names the session being patched, not any ``-cleared`` value."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {_BRIDGE_ID_LABEL_KEY: "conv_other-cleared"}},
        headers={"X-Forwarded-Email": ALICE},
    )
    assert resp.status_code == 403
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert _BRIDGE_ID_LABEL_KEY not in conv.labels


def test_editor_can_still_patch_client_settable_ui_label(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """``omnigent.ui`` is set by the web client and the CLI, so it stays a client write."""
    conversation_store = stores[0]
    app = _multi_user_app(stores)
    conv_id = _seed_session(stores, editor=BOB)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {"omnigent.ui": "terminal"}},
        headers={"X-Forwarded-Email": BOB},
    )
    assert resp.status_code == 200
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert conv.labels["omnigent.ui"] == "terminal"


def test_single_user_server_skips_the_runner_owned_proof(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """No permission store means one user and no second identity to forge against."""
    conversation_store = stores[0]
    app = _single_user_app(stores)
    conv_id = _seed_session(stores, owner=None)

    resp = TestClient(app).patch(
        f"/v1/sessions/{conv_id}",
        json={"labels": {"omnigent.subagent.dispatch_id": _RUNNER_OWNED_VALUE}},
    )
    assert resp.status_code == 200
    conv = conversation_store.get_conversation(conv_id)
    assert conv is not None
    assert conv.labels["omnigent.subagent.dispatch_id"] == _RUNNER_OWNED_VALUE


# ── Create: native harnesses still seed their bridge id ─────────────────────


def test_create_still_seeds_the_native_bridge_id(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """Create is unchanged for runner-owned keys: the native CLI and a /clear replacement
    carry their bridge id on create, and only the PATCH path needs runner proof."""
    conversation_store = stores[0]
    _seed_session(stores)  # ensures ag_test exists
    app = _multi_user_app(stores)

    resp = TestClient(app).post(
        "/v1/sessions",
        json={
            "agent_id": "087b7cb7ac30abf4debfaa578d052ec6",
            "labels": {_BRIDGE_ID_LABEL_KEY: "bridge_seed"},
        },
        headers={"X-Forwarded-Email": ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    assert resp.status_code == 201
    conv = conversation_store.get_conversation(resp.json()["id"])
    assert conv is not None
    assert conv.labels[_BRIDGE_ID_LABEL_KEY] == "bridge_seed"


# ── Create: sub-agent ids need the dispatching runner's proof ───────────────

_SUBAGENT_DISPATCH_LABEL_KEY = "omnigent.subagent.dispatch_id"
_SUBAGENT_DELIVERED_LABEL_KEY = "omnigent.subagent.delivered_id"
_SUBAGENT_CREATE_KEYS = (_SUBAGENT_DISPATCH_LABEL_KEY, _SUBAGENT_DELIVERED_LABEL_KEY)
_SUBAGENT_ID_VALUE = "subagent_a1b2c3d4e5f6"
_OTHER_RUNNER_TOKEN = "other-binding-token-xyz789"
_POOL_TOKEN = "pool-token"
_AGENT_ID = "087b7cb7ac30abf4debfaa578d052ec6"
_CREATE_HEADERS = {"X-Forwarded-Email": ALICE, "Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
_CALLER_HOST_ID = "0" * 32


def _dispatch_create_body(parent_id: str, labels: dict[str, str]) -> dict[str, object]:
    """
    Return the JSON body the dispatching runner posts for a sub-agent child.

    :param parent_id: The dispatching session, e.g. ``"conv_parent123"``.
    :param labels: The child's create labels, e.g. ``{"omnigent.subagent.dispatch_id": "x"}``.
    :returns: The create body.
    """
    return {
        "agent_id": _AGENT_ID,
        "parent_session_id": parent_id,
        "title": "worker:worker-1",
        "sub_agent_name": "worker",
        "labels": labels,
    }


@pytest.mark.parametrize("label_key", _SUBAGENT_CREATE_KEYS)
def test_person_create_refuses_each_subagent_id(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    label_key: str,
) -> None:
    """A person's create cannot pre-fill a sub-agent id; the runner's proof is required."""
    _seed_session(stores)  # ensures the test agent exists
    app = _multi_user_app(stores)

    resp = TestClient(app).post(
        "/v1/sessions",
        json={"agent_id": _AGENT_ID, "labels": {label_key: _SUBAGENT_ID_VALUE}},
        headers=_CREATE_HEADERS,
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == (
        f"label {label_key!r} is server-internal and cannot be set by clients"
    )


def test_bundled_create_refuses_subagent_id_without_proof(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    tmp_path: Path,
) -> None:
    """The multipart bundled create reaches the same gate as the JSON create."""
    import json as _json

    from tests.server.helpers import build_agent_bundle

    app = _multi_user_app(stores, artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")))
    resp = TestClient(app).post(
        "/v1/sessions",
        data={
            "metadata": _json.dumps(
                {"labels": {_SUBAGENT_DISPATCH_LABEL_KEY: _SUBAGENT_ID_VALUE}}
            ),
        },
        files={
            "bundle": ("agent.tar.gz", build_agent_bundle(name="test-agent"), "application/gzip")
        },
        headers=_CREATE_HEADERS,
    )
    assert resp.status_code == 400
    assert _SUBAGENT_DISPATCH_LABEL_KEY in resp.json()["error"]["message"]


def test_dispatching_runner_create_seeds_subagent_id_with_bound_proof(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """The runner's sub-agent dispatch create still works: its token proves the parent's runner.

    The child inherits the parent's runner, so the token must prove that runner.
    """
    conversation_store = stores[0]
    runner_id = token_bound_runner_id(_RUNNER_TOKEN)
    parent_id = _seed_session(stores, owner=ALICE, runner_id=runner_id)
    app = _multi_user_app(stores)

    resp = TestClient(app).post(
        "/v1/sessions",
        json=_dispatch_create_body(parent_id, {_SUBAGENT_DISPATCH_LABEL_KEY: _SUBAGENT_ID_VALUE}),
        headers={**_CREATE_HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_TOKEN},
    )
    assert resp.status_code == 201, resp.text
    child = conversation_store.get_conversation(resp.json()["id"])
    assert child is not None
    assert child.runner_id == runner_id
    assert child.labels[_SUBAGENT_DISPATCH_LABEL_KEY] == _SUBAGENT_ID_VALUE


@pytest.mark.parametrize("token", ["forged-token", _OTHER_RUNNER_TOKEN])
def test_dispatch_create_with_unproven_token_is_refused(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    token: str,
) -> None:
    """A forged token, or another runner's token, does not prove the parent's runner."""
    parent_id = _seed_session(stores, owner=ALICE, runner_id=token_bound_runner_id(_RUNNER_TOKEN))
    app = _multi_user_app(stores)

    resp = TestClient(app).post(
        "/v1/sessions",
        json=_dispatch_create_body(parent_id, {_SUBAGENT_DISPATCH_LABEL_KEY: _SUBAGENT_ID_VALUE}),
        headers={**_CREATE_HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: token},
    )
    assert resp.status_code == 400
    assert _SUBAGENT_DISPATCH_LABEL_KEY in resp.json()["error"]["message"]


def _agent_caller(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
    token: str,
) -> str:
    """Seed an owned, private caller session with a host and workspace, bound to *token*'s runner.

    :param stores: The shared store fixture.
    :param token: Binding token of the caller's runner, e.g. ``"test-binding-token-abc123"``.
    :returns: The caller session id.
    """
    conversation_store, _, permission_store = stores
    _seed_session(stores)  # ensures the test agent exists
    caller = conversation_store.create_conversation(
        title="caller", agent_id=_AGENT_ID, host_id=_CALLER_HOST_ID, workspace="/work/caller"
    )
    permission_store.ensure_user(ALICE)
    permission_store.grant(ALICE, caller.id, LEVEL_OWNER)
    conversation_store.replace_runner_id(caller.id, token_bound_runner_id(token))
    return caller.id


def test_agent_call_cannot_seed_subagent_id_even_with_allowlisted_token(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """An agent's named call is refused even when its token proves the runner.

    The caller's runner is allow-listed, so the proof check would pass for any
    runner; only the agent-call refusal rejects this top-level create.
    """
    caller_id = _agent_caller(stores, _POOL_TOKEN)
    app = _multi_user_app(
        stores, runner_tunnel_runner_ids=frozenset({token_bound_runner_id(_POOL_TOKEN)})
    )
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "session_orchestration"})

    resp = TestClient(app).post(
        "/v1/sessions/orchestrated",
        json={"agent_id": _AGENT_ID, "labels": {_SUBAGENT_DISPATCH_LABEL_KEY: _SUBAGENT_ID_VALUE}},
        headers={
            **_CREATE_HEADERS,
            ORCHESTRATION_SOURCE_HEADER: caller_id,
            RUNNER_TUNNEL_TOKEN_HEADER: _POOL_TOKEN,
        },
    )
    assert resp.status_code == 400
    assert _SUBAGENT_DISPATCH_LABEL_KEY in resp.json()["error"]["message"]


def test_agent_call_with_forged_token_is_refused(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """An agent call whose token does not prove the caller's runner is refused."""
    caller_id = _agent_caller(stores, _RUNNER_TOKEN)
    app = _multi_user_app(stores)
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "session_orchestration"})

    resp = TestClient(app).post(
        "/v1/sessions/orchestrated",
        json={"agent_id": _AGENT_ID, "labels": {_SUBAGENT_DISPATCH_LABEL_KEY: _SUBAGENT_ID_VALUE}},
        headers={
            **_CREATE_HEADERS,
            ORCHESTRATION_SOURCE_HEADER: caller_id,
            RUNNER_TUNNEL_TOKEN_HEADER: "forged-token",
        },
    )
    assert resp.status_code == 403
    assert "bound runner" in resp.json()["error"]["message"]


def test_allowlisted_pool_token_seeds_subagent_id(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """A server allow-listed pool token proves any runner, as on the PATCH gate."""
    conversation_store = stores[0]
    parent_id = _seed_session(stores, owner=ALICE, runner_id=token_bound_runner_id(_RUNNER_TOKEN))
    app = _multi_user_app(
        stores, runner_tunnel_runner_ids=frozenset({token_bound_runner_id(_POOL_TOKEN)})
    )

    resp = TestClient(app).post(
        "/v1/sessions",
        json=_dispatch_create_body(parent_id, {_SUBAGENT_DISPATCH_LABEL_KEY: _SUBAGENT_ID_VALUE}),
        headers={**_CREATE_HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: _POOL_TOKEN},
    )
    assert resp.status_code == 201, resp.text
    child = conversation_store.get_conversation(resp.json()["id"])
    assert child is not None
    assert child.labels[_SUBAGENT_DISPATCH_LABEL_KEY] == _SUBAGENT_ID_VALUE


def test_single_user_server_skips_subagent_id_proof(
    stores: tuple[SqlAlchemyConversationStore, SqlAlchemyAgentStore, SqlAlchemyPermissionStore],
) -> None:
    """Single-user servers skip the proof, as the PATCH gate does."""
    conversation_store = stores[0]
    _seed_session(stores, owner=None)  # ensures the test agent exists
    app = _single_user_app(stores)

    resp = TestClient(app).post(
        "/v1/sessions",
        json={"agent_id": _AGENT_ID, "labels": {_SUBAGENT_DISPATCH_LABEL_KEY: _SUBAGENT_ID_VALUE}},
    )
    assert resp.status_code == 201, resp.text
    conv = conversation_store.get_conversation(resp.json()["id"])
    assert conv is not None
    assert conv.labels[_SUBAGENT_DISPATCH_LABEL_KEY] == _SUBAGENT_ID_VALUE


@pytest.mark.parametrize(
    ("agent_call", "tunnel_token", "allowed_tokens", "multi_user", "refused"),
    [
        # A person's create needs proof of the inherited runner on multi-user servers.
        (False, None, None, True, True),
        (False, "forged-token", None, True, True),
        (False, _RUNNER_TOKEN, None, True, False),
        (False, _POOL_TOKEN, frozenset({token_bound_runner_id(_POOL_TOKEN)}), True, False),
        # Single-user servers skip the proof, but an agent call is always refused.
        (False, None, None, False, False),
        (True, None, None, False, True),
        (True, _RUNNER_TOKEN, None, True, True),
        (True, _POOL_TOKEN, frozenset({token_bound_runner_id(_POOL_TOKEN)}), True, True),
    ],
)
def test_subagent_label_authority_branches(
    agent_call: bool,
    tunnel_token: str | None,
    allowed_tokens: frozenset[str] | None,
    multi_user: bool,
    refused: bool,
) -> None:
    """Each branch of the sub-agent create gate, with the inherited runner on ``_RUNNER_TOKEN``."""
    from omnigent.server.routes._sessions.helpers import _require_subagent_label_authority

    labels = {_SUBAGENT_DISPATCH_LABEL_KEY: _SUBAGENT_ID_VALUE, "team": "ml"}
    kwargs = {
        "labels": labels,
        "agent_call": agent_call,
        "tunnel_token": tunnel_token,
        "inherited_runner_id": token_bound_runner_id(_RUNNER_TOKEN),
        "allowed_tunnel_runner_ids": allowed_tokens,
        "multi_user": multi_user,
    }
    if refused:
        with pytest.raises(OmnigentError) as excinfo:
            _require_subagent_label_authority(**kwargs)
        assert excinfo.value.http_status == 400
        assert _SUBAGENT_DISPATCH_LABEL_KEY in excinfo.value.message
    else:
        _require_subagent_label_authority(**kwargs)


def test_subagent_label_authority_ignores_ordinary_creates() -> None:
    """Creates without sub-agent keys skip the gate entirely, even from an agent."""
    from omnigent.server.routes._sessions.helpers import _require_subagent_label_authority

    _require_subagent_label_authority(
        labels={"team": "ml"},
        agent_call=True,
        tunnel_token=None,
        inherited_runner_id=None,
        allowed_tunnel_runner_ids=None,
        multi_user=True,
    )
