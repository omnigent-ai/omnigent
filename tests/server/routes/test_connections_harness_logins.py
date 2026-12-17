"""Tests for per-user harness-login connections (#18240).

Covers connect validation + enterprise allowlists, status/disconnect, and
host-broker vending (access-token-only, allowlist re-checked, flag-gated).
The cipher double is a fake (key/context-bound), not real KMS/Vault.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.connections.harness_logins import HarnessLoginConnectionStore
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.server.harness_logins import HarnessLoginConfig
from omnigent.server.routes.connections_harness_logins import (
    create_connections_harness_login_router,
)
from omnigent.server.routes.host_credentials import create_host_credentials_router


class SecretBox:  # fake SecretCipher: key- and context-bound
    def __init__(self, key: str) -> None:
        self._key = key

    def encrypt(self, plaintext: str, *, context) -> str:
        return base64.b64encode(
            json.dumps({"k": self._key, "c": dict(context), "p": plaintext}).encode()
        ).decode("ascii")

    def decrypt(self, ciphertext: str, *, context):
        try:
            data = json.loads(base64.b64decode(ciphertext.encode("ascii")))
        except ValueError:
            return None
        return data["p"] if data["k"] == self._key and data["c"] == dict(context) else None


class _HeaderAuth:
    def get_user_id(self, request) -> str | None:
        return request.headers.get("x-test-user")


@dataclass
class _Managed:
    user_id: str


class _FakeHostStore:
    def resolve_launch_token(self, host_id: str, token: str) -> _Managed | None:
        if host_id == "host1" and token == "launch-tok":
            return _Managed("alice@example.com")
        return None


def _jwt(claims: dict) -> str:
    def encode(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{encode({'alg': 'none'})}.{encode(claims)}.signature"


def _codex_token(workspace_id: str, plan_type: str = "enterprise") -> str:
    return _jwt(
        {
            "exp": int(time.time()) + 3600,
            "https://api.openai.com/auth": {
                "chatgpt_account_id": workspace_id,
                "chatgpt_plan_type": plan_type,
            },
        }
    )


def _app(
    db_uri: str, config: HarnessLoginConfig
) -> tuple[TestClient, HarnessLoginConnectionStore]:
    store = HarnessLoginConnectionStore(db_uri, SecretBox("enc"), provider=config.cli)
    app = FastAPI()
    setattr(app.state, f"{config.cli}_store", store)
    setattr(app.state, f"{config.cli}_client", config)
    app.include_router(
        create_connections_harness_login_router(config, store, auth_provider=_HeaderAuth()),
        prefix="/v1",
    )
    app.include_router(create_host_credentials_router(_FakeHostStore()), prefix="/v1")  # type: ignore[arg-type]
    return TestClient(app), store


_ALICE = {"x-test-user": "alice@example.com"}
_HOST = {MANAGED_HOST_TOKEN_HEADER: "launch-tok"}


def test_codex_connect_status_vend_disconnect(db_uri: str) -> None:
    config = HarnessLoginConfig(
        cli="codex",
        provider_names=("codex-enterprise",),
        allowlists={"allowed_workspace_ids": ("ws-example",)},
    )
    client, _store = _app(db_uri, config)
    token = _codex_token("ws-example")
    response = client.post(
        "/v1/connections/codex/connect",
        json={"credential": {"access_token": token}},
        headers=_ALICE,
    )
    assert response.status_code == 200
    assert response.json()["tenant"] == {"workspace_id": "ws-example", "plan_type": "enterprise"}
    assert token not in response.text

    status = client.get("/v1/connections/codex/status", headers=_ALICE)
    assert status.json()["connected"] is True
    assert token not in status.text

    vend = client.get("/v1/hosts/host1/credentials/codex", headers=_HOST)
    assert vend.status_code == 200
    assert vend.headers.get("cache-control") == "no-store"
    assert vend.json()["connected"] is True
    assert vend.json()["token"] == token

    assert client.post("/v1/connections/codex/disconnect", headers=_ALICE).json() == {
        "disconnected": True
    }
    vend_after = client.get("/v1/hosts/host1/credentials/codex", headers=_HOST)
    assert vend_after.json() == {"connected": False}


def test_codex_personal_or_mismatched_workspace_rejected(db_uri: str) -> None:
    config = HarnessLoginConfig(cli="codex", allowlists={"allowed_workspace_ids": ("ws-example",)})
    client, store = _app(db_uri, config)
    for token in (_codex_token("ws-other"), _codex_token("ws-example", "plus"), "not-a-jwt"):
        response = client.post(
            "/v1/connections/codex/connect",
            json={"credential": {"access_token": token}},
            headers=_ALICE,
        )
        assert response.status_code == 422
        assert token not in response.text
    assert store.get("alice@example.com") is None


def test_claude_import_vends_access_only_and_personal_plan_rejected(db_uri: str) -> None:
    config = HarnessLoginConfig(cli="claude")
    client, _store = _app(db_uri, config)
    credential = {
        "claudeAiOauth": {
            "accessToken": "claude-access",
            "refreshToken": "claude-refresh-secret",
            "expiresAt": (time.time() + 3600) * 1000,
            "subscriptionType": "enterprise",
        }
    }
    response = client.post(
        "/v1/connections/claude/connect", json={"credential": credential}, headers=_ALICE
    )
    assert response.status_code == 200
    vend = client.get("/v1/hosts/host1/credentials/claude", headers=_HOST)
    assert vend.json()["token"] == "claude-access"
    assert "claude-refresh-secret" not in vend.text

    restricted = HarnessLoginConfig(
        cli="claude", allowlists={"allowed_organization_ids": ("org-example",)}
    )
    client2, store2 = _app(db_uri, restricted)
    bob = {"x-test-user": "bob@example.com"}
    personal = {"claudeAiOauth": {**credential["claudeAiOauth"], "subscriptionType": "max"}}
    rejected = client2.post(
        "/v1/connections/claude/connect", json={"credential": personal}, headers=bob
    )
    assert rejected.status_code == 422
    # Org allowlist cannot be verified from the payload alone: fail closed.
    unverifiable = client2.post(
        "/v1/connections/claude/connect", json={"credential": credential}, headers=bob
    )
    assert unverifiable.status_code == 422
    assert store2.get("bob@example.com") is None


@pytest.mark.asyncio
async def test_claude_allowlist_with_verifier_attestation(db_uri: str) -> None:
    async def verifier(cli: str, secret) -> dict:
        assert cli == "claude"
        return {"organization_id": "org-example"}

    config = HarnessLoginConfig(
        cli="claude",
        allowlists={"allowed_organization_ids": ("org-example",)},
        verifier=verifier,
    )
    client, _store = _app(db_uri, config)
    credential = {
        "claudeAiOauth": {
            "accessToken": "claude-access",
            "refreshToken": "claude-refresh",
            "expiresAt": (time.time() + 3600) * 1000,
            "subscriptionType": "enterprise",
        }
    }
    response = client.post(
        "/v1/connections/claude/connect", json={"credential": credential}, headers=_ALICE
    )
    assert response.status_code == 200
    assert response.json()["tenant"]["organization_id"] == "org-example"


def test_antigravity_and_copilot_shapes(db_uri: str) -> None:
    agy_config = HarnessLoginConfig(cli="antigravity")
    client, _store = _app(db_uri, agy_config)
    response = client.post(
        "/v1/connections/antigravity/connect",
        json={
            "credential": {
                "token": {"access_token": "agy-access", "refresh_token": "agy-refresh"},
                "auth_method": "gcp",
            }
        },
        headers=_ALICE,
    )
    assert response.status_code == 200
    vend = client.get("/v1/hosts/host1/credentials/antigravity", headers=_HOST)
    assert vend.json()["token"] == "agy-access"
    assert "agy-refresh" not in vend.text

    copilot_config = HarnessLoginConfig(cli="copilot")
    client2, _store2 = _app(db_uri, copilot_config)
    ok = client2.post(
        "/v1/connections/copilot/connect",
        json={"credential": {"access_token": "github_pat_example"}},
        headers=_ALICE,
    )
    assert ok.status_code == 200
    broad = client2.post(
        "/v1/connections/copilot/connect",
        json={"credential": {"access_token": "ghp_example"}},
        headers=_ALICE,
    )
    assert broad.status_code == 422


def test_flag_off_gates_routes_and_vending(db_uri: str) -> None:
    config = HarnessLoginConfig(cli="codex", enabled=lambda: False)
    client, _store = _app(db_uri, config)
    assert client.get("/v1/connections/codex/status", headers=_ALICE).status_code == 404
    vend = client.get("/v1/hosts/host1/credentials/codex", headers=_HOST)
    assert vend.json() == {"connected": False}


def test_vend_rechecks_allowlist_after_config_tightens(db_uri: str) -> None:
    config = HarnessLoginConfig(cli="codex")
    client, _store = _app(db_uri, config)
    token = _codex_token("ws-example")
    assert (
        client.post(
            "/v1/connections/codex/connect",
            json={"credential": {"access_token": token}},
            headers=_ALICE,
        ).status_code
        == 200
    )
    config.allowlists = {"allowed_workspace_ids": ("ws-other",)}
    vend = client.get("/v1/hosts/host1/credentials/codex", headers=_HOST)
    assert vend.json() == {"connected": False}
