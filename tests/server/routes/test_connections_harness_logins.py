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
from datetime import UTC, datetime, timedelta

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
from omnigent.stores.credential_store.secret_cipher import SecretTooLargeError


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
    db_uri: str, config: HarnessLoginConfig, cipher: object | None = None
) -> tuple[TestClient, HarnessLoginConnectionStore]:
    store = HarnessLoginConnectionStore(
        db_uri, cipher if cipher is not None else SecretBox("enc"), provider=config.cli
    )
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


def test_flat_field_connect_claude_and_antigravity(db_uri: str) -> None:
    """Settings form shape: only necessary fields, no JSON blob."""
    expires_at = time.time() + 3600
    claude_client, _ = _app(db_uri, HarnessLoginConfig(cli="claude"))
    response = claude_client.post(
        "/v1/connections/claude/connect",
        json={
            "credential": {
                "access_token": "claude-access",
                "refresh_token": "claude-refresh-secret",
                "expires_at": expires_at,
                "subscription_type": "enterprise",
            }
        },
        headers=_ALICE,
    )
    assert response.status_code == 200
    assert abs(response.json()["expires_at"] - expires_at) < 1
    vend = claude_client.get("/v1/hosts/host1/credentials/claude", headers=_HOST)
    assert vend.json()["token"] == "claude-access"
    assert "claude-refresh-secret" not in vend.text

    # Personal plan via the flat field is rejected under an allowlist,
    # and a user-typed organization_id never satisfies the allowlist.
    restricted, store = _app(
        db_uri,
        HarnessLoginConfig(
            cli="claude", allowlists={"allowed_organization_ids": ("org-example",)}
        ),
    )
    bob = {"x-test-user": "bob@example.com"}
    for credential in (
        {"access_token": "x", "subscription_type": "max"},
        {"access_token": "x", "organization_id": "org-example"},
    ):
        rejected = restricted.post(
            "/v1/connections/claude/connect", json={"credential": credential}, headers=bob
        )
        assert rejected.status_code == 422
    assert store.get("bob@example.com") is None

    agy_client, _ = _app(db_uri, HarnessLoginConfig(cli="antigravity"))
    response = agy_client.post(
        "/v1/connections/antigravity/connect",
        json={
            "credential": {
                "access_token": "agy-access",
                "refresh_token": "agy-refresh-secret",
                "expires_at": expires_at,
                "auth_method": "oauth",
            }
        },
        headers=_ALICE,
    )
    assert response.status_code == 200
    vend = agy_client.get("/v1/hosts/host1/credentials/antigravity", headers=_HOST)
    assert vend.json()["token"] == "agy-access"
    assert "agy-refresh-secret" not in vend.text
    # Access token alone is enough; everything else is optional.
    minimal = agy_client.post(
        "/v1/connections/antigravity/connect",
        json={"credential": {"access_token": "agy-access-2"}},
        headers={"x-test-user": "carol@example.com"},
    )
    assert minimal.status_code == 200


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


# --- Full-flow matrix: every harness gets connect/status/vend/disconnect,
# enterprise-allowlist rejection, expiry, flag gating and vend re-checks. ---


@dataclass
class _HarnessCase:
    cli: str
    allowlists: dict
    attested_tenant: dict  # what a verifier attests for a good login
    access_token: str
    secret_material: str  # must never appear outside the vend access token
    good_credential: dict
    personal_credential: dict  # personal/mismatched login, must be rejected
    expired_credential: dict | None  # None: harness carries no expiry (copilot)


def _iso(offset_seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=offset_seconds)).isoformat()


def _harness_cases() -> list[_HarnessCase]:
    codex_token = _codex_token("ws-example")
    expired_codex = _jwt(
        {
            "exp": int(time.time()) - 3600,
            "https://api.openai.com/auth": {
                "chatgpt_account_id": "ws-example",
                "chatgpt_plan_type": "enterprise",
            },
        }
    )
    claude_oauth = {
        "accessToken": "claude-access",
        "refreshToken": "claude-refresh-secret",
        "expiresAt": (time.time() + 3600) * 1000,
        "subscriptionType": "enterprise",
    }
    agy_token = {
        "access_token": "agy-access",
        "refresh_token": "agy-refresh-secret",
        "expiry": _iso(3600),
    }
    return [
        _HarnessCase(
            cli="codex",
            allowlists={"allowed_workspace_ids": ("ws-example",)},
            attested_tenant={"workspace_id": "ws-example"},
            access_token=codex_token,
            secret_material=codex_token,
            good_credential={"access_token": codex_token},
            personal_credential={"access_token": _codex_token("ws-example", "plus")},
            expired_credential={"access_token": expired_codex},
        ),
        _HarnessCase(
            cli="claude",
            allowlists={"allowed_organization_ids": ("org-example",)},
            attested_tenant={"organization_id": "org-example"},
            access_token="claude-access",
            secret_material="claude-refresh-secret",
            good_credential={"claudeAiOauth": claude_oauth},
            personal_credential={"claudeAiOauth": {**claude_oauth, "subscriptionType": "max"}},
            expired_credential={
                "claudeAiOauth": {**claude_oauth, "expiresAt": (time.time() - 3600) * 1000}
            },
        ),
        _HarnessCase(
            cli="antigravity",
            allowlists={"allowed_domains": ("example.com",)},
            attested_tenant={"domain": "example.com"},
            access_token="agy-access",
            secret_material="agy-refresh-secret",
            good_credential={"token": agy_token, "auth_method": "gcp"},
            personal_credential={"token": agy_token, "auth_method": "consumer"},
            expired_credential={
                "token": {**agy_token, "expiry": _iso(-3600)},
                "auth_method": "gcp",
            },
        ),
        _HarnessCase(
            cli="copilot",
            allowlists={"allowed_organizations": ("example-org",)},
            attested_tenant={"organization": "example-org"},
            access_token="github_pat_example",
            secret_material="github_pat_example",
            good_credential={"access_token": "github_pat_example"},
            personal_credential={"access_token": "ghp_broad_classic_token"},
            expired_credential=None,
        ),
    ]


def _case_config(case: _HarnessCase, *, attested: dict | None = None) -> HarnessLoginConfig:
    async def verifier(cli: str, secret) -> dict:
        assert cli == case.cli
        return dict(case.attested_tenant if attested is None else attested)

    return HarnessLoginConfig(
        cli=case.cli,
        provider_names=(f"{case.cli}-enterprise",),
        allowlists=dict(case.allowlists),
        verifier=verifier,
    )


@pytest.mark.parametrize("case", _harness_cases(), ids=lambda c: c.cli)
def test_full_flow_every_harness(db_uri: str, case: _HarnessCase) -> None:
    client, store = _app(db_uri, _case_config(case))
    base = f"/v1/connections/{case.cli}"

    # Not connected yet: status and vend both say so.
    assert client.get(f"{base}/status", headers=_ALICE).json()["connected"] is False
    assert client.get(f"/v1/hosts/host1/credentials/{case.cli}", headers=_HOST).json() == {
        "connected": False
    }

    connect = client.post(
        f"{base}/connect", json={"credential": case.good_credential}, headers=_ALICE
    )
    assert connect.status_code == 200, connect.text
    assert connect.json()["connected"] is True
    assert case.secret_material not in connect.text
    assert case.access_token not in connect.text

    status = client.get(f"{base}/status", headers=_ALICE)
    assert status.json()["connected"] is True
    assert status.json()["restricted"] is True
    assert case.secret_material not in status.text
    assert case.access_token not in status.text
    # Another user sees no connection of their own.
    bob = {"x-test-user": "bob@example.com"}
    assert client.get(f"{base}/status", headers=bob).json()["connected"] is False

    vend = client.get(f"/v1/hosts/host1/credentials/{case.cli}", headers=_HOST)
    assert vend.status_code == 200
    assert vend.headers.get("cache-control") == "no-store"
    assert vend.json()["connected"] is True
    assert vend.json()["token"] == case.access_token
    if case.secret_material != case.access_token:
        # Refresh tokens / secret material never leave the server.
        assert case.secret_material not in vend.text
    assert "refresh" not in vend.text.lower()

    assert client.post(f"{base}/disconnect", headers=_ALICE).json() == {"disconnected": True}
    assert store.get("alice@example.com") is None
    assert client.get(f"{base}/status", headers=_ALICE).json()["connected"] is False
    vend_after = client.get(f"/v1/hosts/host1/credentials/{case.cli}", headers=_HOST)
    assert vend_after.json() == {"connected": False}


@pytest.mark.parametrize("case", _harness_cases(), ids=lambda c: c.cli)
def test_personal_account_rejected_every_harness(db_uri: str, case: _HarnessCase) -> None:
    client, store = _app(db_uri, _case_config(case))
    response = client.post(
        f"/v1/connections/{case.cli}/connect",
        json={"credential": case.personal_credential},
        headers=_ALICE,
    )
    assert response.status_code == 422, response.text
    assert store.get("alice@example.com") is None


@pytest.mark.parametrize("case", _harness_cases(), ids=lambda c: c.cli)
def test_unverifiable_or_wrong_tenant_fails_closed(db_uri: str, case: _HarnessCase) -> None:
    # No verifier: payloads without tenant identity (claude/agy/copilot)
    # fail closed; codex carries its workspace in the JWT and connects.
    config = HarnessLoginConfig(cli=case.cli, allowlists=dict(case.allowlists))
    client, store = _app(db_uri, config)
    response = client.post(
        f"/v1/connections/{case.cli}/connect",
        json={"credential": case.good_credential},
        headers=_ALICE,
    )
    if case.cli == "codex":
        assert response.status_code == 200
    else:
        assert response.status_code == 422
        assert store.get("alice@example.com") is None

    # Verifier attesting a tenant outside the allowlist: rejected for all.
    wrong = dict.fromkeys(case.attested_tenant, "not-allowed")
    client2, store2 = _app(db_uri, _case_config(case, attested=wrong))
    bob = {"x-test-user": "bob@example.com"}
    response2 = client2.post(
        f"/v1/connections/{case.cli}/connect",
        json={"credential": case.good_credential},
        headers=bob,
    )
    if case.cli == "codex":
        # Tenant identity is in the JWT itself; verifier is not consulted.
        assert response2.status_code == 200
    else:
        assert response2.status_code == 422
        assert store2.get("bob@example.com") is None


@pytest.mark.parametrize(
    "case",
    [c for c in _harness_cases() if c.expired_credential is not None],
    ids=lambda c: c.cli,
)
def test_expired_credential_vends_connected_false(db_uri: str, case: _HarnessCase) -> None:
    client, _store = _app(db_uri, _case_config(case))
    connect = client.post(
        f"/v1/connections/{case.cli}/connect",
        json={"credential": case.expired_credential},
        headers=_ALICE,
    )
    assert connect.status_code == 200, connect.text
    vend = client.get(f"/v1/hosts/host1/credentials/{case.cli}", headers=_HOST)
    assert vend.json() == {"connected": False}


@pytest.mark.parametrize("case", _harness_cases(), ids=lambda c: c.cli)
def test_flag_off_and_allowlist_tightening_every_harness(db_uri: str, case: _HarnessCase) -> None:
    config = _case_config(case)
    client, _store = _app(db_uri, config)
    assert (
        client.post(
            f"/v1/connections/{case.cli}/connect",
            json={"credential": case.good_credential},
            headers=_ALICE,
        ).status_code
        == 200
    )
    # Operator tightens the allowlist: vending stops for existing connections.
    config.allowlists = dict.fromkeys(case.allowlists, ("someone-else",))
    vend = client.get(f"/v1/hosts/host1/credentials/{case.cli}", headers=_HOST)
    assert vend.json() == {"connected": False}
    # Flag off: routes 404 and vending stops.
    config.allowlists = dict(case.allowlists)
    config.enabled = lambda: False
    assert client.get(f"/v1/connections/{case.cli}/status", headers=_ALICE).status_code == 404
    vend_off = client.get(f"/v1/hosts/host1/credentials/{case.cli}", headers=_HOST)
    assert vend_off.json() == {"connected": False}


@pytest.mark.parametrize(
    "pasted",
    [
        1797584400,  # epoch seconds
        1797584400000,  # epoch milliseconds (Claude expiresAt)
        "1797584400",
        "1797584400000",
        "2026-12-18T09:00:00Z",  # ISO-8601 (agy expiry)
        "2026-12-18T17:00:00+08:00",
        "2026-12-18 09:00:00",  # space-separated, naive = UTC
        "Fri, 18 Dec 2026 09:00:00 GMT",  # RFC 2822
    ],
)
def test_connect_accepts_pasted_expiry_formats(db_uri: str, pasted: object) -> None:
    """Expiry pasted as-is from credential files, any common format."""
    client, _ = _app(db_uri, HarnessLoginConfig(cli="claude"))
    response = client.post(
        "/v1/connections/claude/connect",
        json={"credential": {"access_token": "claude-access", "expires_at": pasted}},
        headers=_ALICE,
    )
    assert response.status_code == 200
    # Every format above is 2026-12-18T09:00:00Z.
    assert abs(response.json()["expires_at"] - 1797584400) < 1


def test_connect_rejects_unparseable_expiry(db_uri: str) -> None:
    client, store = _app(db_uri, HarnessLoginConfig(cli="antigravity"))
    response = client.post(
        "/v1/connections/antigravity/connect",
        json={"credential": {"access_token": "agy-access", "expires_at": "next Tuesday-ish"}},
        headers=_ALICE,
    )
    assert response.status_code == 422
    assert store.get("alice@example.com") is None


class _KmsWithoutEnvelopeWrites(SecretBox):
    """Fake cipher modelling KMS with envelope writes off (>4 KB refused)."""

    def encrypt(self, plaintext: str, *, context) -> str:
        if len(plaintext.encode("utf-8")) > 4096:
            raise SecretTooLargeError(
                "Credential exceeds the KMS limit of 4096 serialized bytes. "
                "Ask your administrator to enable KMS envelope encryption or "
                "configure Vault Transit for larger credentials."
            )
        return super().encrypt(plaintext, context=context)


def test_connect_large_login_on_kms_without_envelope_writes_is_422(db_uri: str) -> None:
    config = HarnessLoginConfig(
        cli="codex",
        provider_names=("codex-enterprise",),
        allowlists={"allowed_workspace_ids": ("ws-example",)},
    )
    client, store = _app(db_uri, config, cipher=_KmsWithoutEnvelopeWrites("enc"))
    # Pad the JWT so the stored secret exceeds the KMS direct-encrypt limit.
    token = _codex_token("ws-example") + "x" * 5000
    response = client.post(
        "/v1/connections/codex/connect",
        json={"credential": {"access_token": token}},
        headers=_ALICE,
    )
    assert response.status_code == 422
    assert "envelope" in response.json()["detail"]
    assert store.get("alice@example.com") is None
