"""Tests for the default policies CRUD routes (``/v1/policies``).

The default policies router is only mounted when ``create_app`` receives
a ``policy_store``. The standard conftest ``app`` fixture does not
supply one, so these tests use the shared policy app with a route-only client.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from starlette.requests import HTTPConnection

from omnigent.runtime import get_caps
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import AuthProvider
from omnigent.spec.types import FunctionPolicySpec, FunctionRef
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore

_REGISTERED_HANDLER = "omnigent.policies.builtins.safety.ask_on_os_tools"
_TEST_USER_ID = "alice@example.com"


class _FixedAuthProvider(AuthProvider):
    """Auth provider that always returns a fixed user ID, for audit log tests."""

    def get_user_id(self, request: HTTPConnection) -> str | None:
        return _TEST_USER_ID


@pytest.fixture()
def policy_app_with_auth(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """Policy-enabled app with a fixed auth provider for audit log tests."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(
            artifact_store=artifact_store,
            cache_dir=tmp_path / "cache",
        ),
        comment_store=SqlAlchemyCommentStore(db_uri),
        policy_store=SqlAlchemyPolicyStore(db_uri),
        auth_provider=_FixedAuthProvider(),
    )


class _DenyListingPermissionStore(SqlAlchemyPermissionStore):
    """Permission store that denies listing default policies to every caller."""

    def can_list_default_policies(self, user_id: str | None) -> bool:
        return False


def _app_with_permission_store(
    db_uri: str, tmp_path: Path, permission_store: SqlAlchemyPermissionStore
) -> FastAPI:
    """Policy-enabled app whose list gate consults ``permission_store``."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        policy_store=SqlAlchemyPolicyStore(db_uri),
        permission_store=permission_store,
        auth_provider=_FixedAuthProvider(),
    )


@pytest_asyncio.fixture()
async def policy_client(
    policy_app: FastAPI,
) -> AsyncIterator[httpx.AsyncClient]:
    """Route-only client; deliberately omits harness and runtime policy wiring."""
    transport = httpx.ASGITransport(app=policy_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest_asyncio.fixture()
async def authed_policy_client(
    policy_app_with_auth: FastAPI,
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client wired to the auth-enabled policy app."""
    transport = httpx.ASGITransport(app=policy_app_with_auth)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _policy_payload(**overrides: object) -> dict:
    """Build a valid CreateDefaultPolicyRequest payload."""
    base: dict = {
        "name": "test_policy",
        "type": "python",
        "handler": _REGISTERED_HANDLER,
    }
    base.update(overrides)  # type: ignore[arg-type]
    return base


# ── POST /v1/policies ────────────────────────────────────────────────


async def test_create_default_policy(policy_client: httpx.AsyncClient) -> None:
    """Creating a default python policy returns the policy object."""
    resp = await policy_client.post("/v1/policies", json=_policy_payload())
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "test_policy"
    assert body["type"] == "python"
    assert body["handler"] == _REGISTERED_HANDLER
    assert body["object"] == "default_policy"
    assert body["enabled"] is True
    assert len(body["id"]) == 32


async def test_create_url_policy_rejected(policy_client: httpx.AsyncClient) -> None:
    """Creating a default policy with type='url' is rejected with 400."""
    resp = await policy_client.post(
        "/v1/policies",
        json=_policy_payload(
            name="url_policy",
            type="url",
            handler="https://example.com/policies/eval",
        ),
    )
    assert resp.status_code == 400


async def test_create_duplicate_policy_name(policy_client: httpx.AsyncClient) -> None:
    """Creating two default policies with the same name returns 409."""
    await policy_client.post("/v1/policies", json=_policy_payload(name="dup"))
    resp = await policy_client.post("/v1/policies", json=_policy_payload(name="dup"))
    assert resp.status_code == 409


async def test_concurrent_creates_of_one_name_get_one_default_policy_and_conflicts(
    policy_client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same-name default-policy creates in flight together are written one at a time."""
    in_flight = peak = 0
    counter = threading.Lock()
    real_create = SqlAlchemyPolicyStore.create_default

    def slow_create(self: SqlAlchemyPolicyStore, *args: Any, **kwargs: Any) -> Any:
        nonlocal in_flight, peak
        with counter:
            in_flight += 1
            peak = max(peak, in_flight)
        try:
            time.sleep(0.2)
            return real_create(self, *args, **kwargs)
        finally:
            with counter:
                in_flight -= 1

    monkeypatch.setattr(SqlAlchemyPolicyStore, "create_default", slow_create)
    responses = await asyncio.gather(
        *(policy_client.post("/v1/policies", json=_policy_payload(name="same")) for _ in range(3))
    )

    assert sorted(r.status_code for r in responses) == [200, 409, 409]
    assert peak == 1
    listed = await policy_client.get("/v1/policies")
    assert [p["name"] for p in listed.json()["data"] if p["name"] == "same"] == ["same"]


async def test_create_policy_unregistered_python_handler(policy_client: httpx.AsyncClient) -> None:
    """A python policy with an unregistered handler is rejected."""
    resp = await policy_client.post(
        "/v1/policies",
        json=_policy_payload(
            name="bad_py",
            type="python",
            handler="some.unregistered.handler",
        ),
    )
    assert resp.status_code == 400


@pytest.mark.usefixtures("restore_recursion_limit")
async def test_create_cel_policy_rejects_expression_failing_on_a_phase(
    policy_client: httpx.AsyncClient,
) -> None:
    """A default CEL policy that cannot evaluate on some event type is not stored."""
    resp = await policy_client.post(
        "/v1/policies",
        json=_policy_payload(
            name="unguarded_cel",
            handler="omnigent.policies.builtins.cel.cel_policy",
            factory_params={
                "expression": 'event.data.name == "sys_os_shell" ? {"result": "DENY"} : null'
            },
        ),
    )
    assert resp.status_code == 400
    assert "fails to evaluate a request event" in resp.json()["error"]["message"]
    listed = await policy_client.get("/v1/policies")
    assert "unguarded_cel" not in [policy["name"] for policy in listed.json()["data"]]


# ── GET /v1/policies ─────────────────────────────────────────────────


async def test_list_default_policies_forbidden_when_permission_store_denies(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """A permission store that denies listing makes GET /v1/policies return 403."""
    app = _app_with_permission_store(db_uri, tmp_path, _DenyListingPermissionStore(db_uri))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/policies")
    assert resp.status_code == 403


async def test_list_default_policies_allowed_by_default_permission_store(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """The default permission-store hook allows listing, so the route returns 200."""
    app = _app_with_permission_store(db_uri, tmp_path, SqlAlchemyPermissionStore(db_uri))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/policies")
    assert resp.status_code == 200


async def test_list_default_policies_empty(policy_client: httpx.AsyncClient) -> None:
    """Empty policy store returns an empty list."""
    resp = await policy_client.get("/v1/policies")
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "list"
    assert body["data"] == []


async def test_list_default_policies_after_create(policy_client: httpx.AsyncClient) -> None:
    """Created policies appear in the list."""
    create_resp = await policy_client.post("/v1/policies", json=_policy_payload())
    pid = create_resp.json()["id"]

    resp = await policy_client.get("/v1/policies")
    assert resp.status_code == 200
    ids = [p["id"] for p in resp.json()["data"]]
    assert pid in ids


# ── GET /v1/policies/{policy_id} ─────────────────────────────────────


async def test_get_default_policy(policy_client: httpx.AsyncClient) -> None:
    """Get a specific policy by ID."""
    create_resp = await policy_client.post("/v1/policies", json=_policy_payload())
    pid = create_resp.json()["id"]

    resp = await policy_client.get(f"/v1/policies/{pid}")
    assert resp.status_code == 200
    assert resp.json()["id"] == pid


async def test_get_default_policy_not_found(policy_client: httpx.AsyncClient) -> None:
    """Getting a nonexistent policy returns 404."""
    resp = await policy_client.get("/v1/policies/087a5ba1a5c50583fc5bd2e3f035d3df")
    assert resp.status_code == 404


# ── PATCH /v1/policies/{policy_id} ───────────────────────────────────


async def test_update_default_policy(policy_client: httpx.AsyncClient) -> None:
    """Patching a policy's name returns the updated policy."""
    create_resp = await policy_client.post("/v1/policies", json=_policy_payload())
    pid = create_resp.json()["id"]

    resp = await policy_client.patch(
        f"/v1/policies/{pid}",
        json={"name": "renamed_policy"},
    )
    assert resp.status_code == 200
    assert resp.json()["name"] == "renamed_policy"


async def test_update_default_policy_not_found(policy_client: httpx.AsyncClient) -> None:
    """Patching a nonexistent policy returns 404."""
    resp = await policy_client.patch(
        "/v1/policies/087a5ba1a5c50583fc5bd2e3f035d3df",
        json={"name": "renamed"},
    )
    assert resp.status_code == 404


async def test_update_default_policy_toggle_enabled(policy_client: httpx.AsyncClient) -> None:
    """Disabling a policy sets enabled=false."""
    create_resp = await policy_client.post("/v1/policies", json=_policy_payload())
    pid = create_resp.json()["id"]

    resp = await policy_client.patch(f"/v1/policies/{pid}", json={"enabled": False})
    assert resp.status_code == 200
    assert resp.json()["enabled"] is False


# ── DELETE /v1/policies/{policy_id} ──────────────────────────────────


async def test_delete_default_policy(policy_client: httpx.AsyncClient) -> None:
    """Deleting a policy returns deleted: true."""
    create_resp = await policy_client.post("/v1/policies", json=_policy_payload())
    pid = create_resp.json()["id"]

    resp = await policy_client.delete(f"/v1/policies/{pid}")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True

    # Verify it's gone
    get_resp = await policy_client.get(f"/v1/policies/{pid}")
    assert get_resp.status_code == 404


async def test_delete_default_policy_idempotent(policy_client: httpx.AsyncClient) -> None:
    """Deleting a nonexistent policy still returns deleted: true."""
    resp = await policy_client.delete("/v1/policies/087a5ba1a5c50583fc5bd2e3f035d3df")
    assert resp.status_code == 200
    assert resp.json()["deleted"] is True


# ── Config-file policies (RuntimeCaps.default_policies) ──────────────


async def test_list_includes_config_policies(
    policy_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Config-file policies appear in GET /v1/policies with source='config'."""
    spec = FunctionPolicySpec(
        name="yaml_audit",
        on=None,
        function=FunctionRef(path=_REGISTERED_HANDLER),
    )
    monkeypatch.setattr(get_caps(), "default_policies", [spec])

    resp = await policy_client.get("/v1/policies")
    assert resp.status_code == 200
    data = resp.json()["data"]
    config_entries = [p for p in data if p.get("source") == "config"]
    assert len(config_entries) == 1
    entry = config_entries[0]
    assert entry["name"] == "yaml_audit"
    assert entry["handler"] == _REGISTERED_HANDLER
    assert entry["id"] is None
    assert entry["enabled"] is True


async def test_list_config_policy_with_factory_params(
    policy_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """factory_params from FunctionRef.arguments appear in the config entry."""
    spec = FunctionPolicySpec(
        name="yaml_rate_limit",
        on=None,
        function=FunctionRef(path=_REGISTERED_HANDLER, arguments={"limit": 5}),
    )
    monkeypatch.setattr(get_caps(), "default_policies", [spec])

    resp = await policy_client.get("/v1/policies")
    data = resp.json()["data"]
    entry = next(p for p in data if p.get("source") == "config")
    assert entry["factory_params"] == {"limit": 5}


async def test_list_config_and_db_policies_together(
    policy_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DB-managed and config-file policies both appear in the list."""
    # Create a DB policy.
    create_resp = await policy_client.post("/v1/policies", json=_policy_payload(name="db_policy"))
    db_id = create_resp.json()["id"]

    # Add a config policy via RuntimeCaps.
    spec = FunctionPolicySpec(
        name="config_policy",
        on=None,
        function=FunctionRef(path=_REGISTERED_HANDLER),
    )
    monkeypatch.setattr(get_caps(), "default_policies", [spec])

    resp = await policy_client.get("/v1/policies")
    data = resp.json()["data"]
    ids = [p["id"] for p in data]
    names = [p["name"] for p in data]
    assert db_id in ids
    assert "config_policy" in names
    config_entries = [p for p in data if p.get("source") == "config"]
    assert len(config_entries) == 1


async def test_list_no_config_policies_when_caps_empty(
    policy_client: httpx.AsyncClient,
) -> None:
    """No config entries appear when RuntimeCaps.default_policies is empty."""
    # runtime_init sets default_policies=[] by default.
    resp = await policy_client.get("/v1/policies")
    data = resp.json()["data"]
    config_entries = [p for p in data if p.get("source") == "config"]
    assert config_entries == []


# ── Telemetry ─────────────────────────────────────────────────────────


async def test_create_default_policy_emits_telemetry(
    policy_client: httpx.AsyncClient,
) -> None:
    """``POST /v1/policies`` emits a ``PolicyRegisteredEvent`` with scope='admin'."""
    from omnigent.telemetry.events import PolicyRegisteredEvent

    with patch("omnigent.server.routes.default_policies._tel_emit") as mock_emit:
        resp = await policy_client.post("/v1/policies", json=_policy_payload())
    assert resp.status_code == 200

    mock_emit.assert_called_once()
    event = mock_emit.call_args[0][0]
    assert isinstance(event, PolicyRegisteredEvent)
    assert event.scope == "admin"
    assert event.session_id is None
    assert event.handler == _REGISTERED_HANDLER
    assert event.policy_type == "python"


async def test_create_default_policy_no_telemetry_on_error(
    policy_client: httpx.AsyncClient,
) -> None:
    """``POST /v1/policies`` does not emit telemetry when the request fails."""
    with patch("omnigent.server.routes.default_policies._tel_emit") as mock_emit:
        # Duplicate name → 409 before the emit block is reached.
        await policy_client.post("/v1/policies", json=_policy_payload(name="dup"))
        mock_emit.reset_mock()
        resp = await policy_client.post("/v1/policies", json=_policy_payload(name="dup"))
    assert resp.status_code == 409
    mock_emit.assert_not_called()


# ── Audit logging ─────────────────────────────────────────────────────


async def test_create_default_policy_logs_audit(
    policy_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``POST /v1/policies`` emits an audit log line with policy_id and handler."""
    import logging

    with caplog.at_level(logging.INFO, logger="omnigent.server.routes.default_policies"):
        resp = await policy_client.post("/v1/policies", json=_policy_payload())
    assert resp.status_code == 200
    pid = resp.json()["id"]
    assert "policies/create" in caplog.text
    assert pid in caplog.text
    assert _REGISTERED_HANDLER in caplog.text
    assert "(single-user)" in caplog.text


async def test_update_default_policy_logs_audit(
    policy_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``PATCH /v1/policies/{id}`` emits an audit log line with the policy_id."""
    import logging

    create_resp = await policy_client.post("/v1/policies", json=_policy_payload())
    pid = create_resp.json()["id"]
    with caplog.at_level(logging.INFO, logger="omnigent.server.routes.default_policies"):
        resp = await policy_client.patch(f"/v1/policies/{pid}", json={"name": "renamed"})
    assert resp.status_code == 200
    assert "policies/update" in caplog.text
    assert pid in caplog.text
    assert "(single-user)" in caplog.text


async def test_delete_default_policy_logs_audit(
    policy_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``DELETE /v1/policies/{id}`` emits an audit log line with the policy_id."""
    import logging

    create_resp = await policy_client.post("/v1/policies", json=_policy_payload())
    pid = create_resp.json()["id"]
    with caplog.at_level(logging.INFO, logger="omnigent.server.routes.default_policies"):
        resp = await policy_client.delete(f"/v1/policies/{pid}")
    assert resp.status_code == 200
    assert "policies/delete" in caplog.text
    assert pid in caplog.text
    assert "(single-user)" in caplog.text


async def test_audit_logs_include_caller_user_id(
    authed_policy_client: httpx.AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Audit log lines include the full caller user ID (not redacted)."""
    import logging

    with caplog.at_level(logging.INFO, logger="omnigent.server.routes.default_policies"):
        create_resp = await authed_policy_client.post(
            "/v1/policies", json=_policy_payload(name="uid_test")
        )
        pid = create_resp.json()["id"]
        await authed_policy_client.patch(f"/v1/policies/{pid}", json={"name": "uid_test_renamed"})
        await authed_policy_client.delete(f"/v1/policies/{pid}")

    assert caplog.text.count(_TEST_USER_ID) == 3  # create, update, delete
