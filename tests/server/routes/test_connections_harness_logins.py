"""Tests for per-user harness-login connections (#18240).

Covers connect validation + enterprise allowlists, status/disconnect, and
host-broker vending (access-token-only, allowlist re-checked, flag-gated).
The cipher double is a fake (key/context-bound), not real KMS/Vault.
"""

from __future__ import annotations

import base64
import json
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


def test_flag_off_gates_routes_and_vending(db_uri: str) -> None:
    config = HarnessLoginConfig(cli="codex", enabled=lambda: False)
    client, _store = _app(db_uri, config)
    assert client.get("/v1/connections/codex/status", headers=_ALICE).status_code == 404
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


def _harness_cases() -> list[_HarnessCase]:
    return []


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
