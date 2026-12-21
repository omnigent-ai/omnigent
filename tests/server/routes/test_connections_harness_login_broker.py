"""Route tests for login-broker flows (labelled fake broker client).

The broker itself is tested in ``tests/server/test_harness_login_broker.py``;
here a fake client stands in so route behavior — identity re-check,
allowlist validation of the harvested credential, storing without ever
returning the secret — is covered directly.
"""

from __future__ import annotations

import base64
import json
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.connections.harness_logins import HarnessLoginConnectionStore
from omnigent.server.harness_login_broker import BrokerError
from omnigent.server.harness_logins import HarnessLoginConfig
from omnigent.server.routes.connections_harness_logins import (
    create_connections_harness_login_router,
)


class SecretBox:  # fake SecretCipher: key- and context-bound
    def __init__(self, key: str) -> None:
        self._key = key

    def encrypt(self, plaintext: str, *, context) -> str:  # type: ignore[no-untyped-def]
        return base64.b64encode(
            json.dumps({"k": self._key, "c": dict(context), "p": plaintext}).encode()
        ).decode("ascii")

    def decrypt(self, ciphertext: str, *, context):  # type: ignore[no-untyped-def]
        try:
            data = json.loads(base64.b64decode(ciphertext.encode("ascii")))
        except ValueError:
            return None
        return data["p"] if data["k"] == self._key and data["c"] == dict(context) else None


class _HeaderAuth:
    def get_user_id(self, request) -> str | None:  # type: ignore[no-untyped-def]
        return request.headers.get("x-test-user")


class FakeBrokerClient:
    """Labelled fake broker: completes immediately on poll."""

    def __init__(self, result: dict[str, Any]) -> None:
        self._result = result
        self.started: list[dict[str, Any]] = []

    def available_flows(self) -> dict[str, str]:
        return {"claude": "paste_code"}

    async def start(self, *, user_id: str, cli: str, expected_email: str | None = None):  # type: ignore[no-untyped-def]
        self.started.append({"user_id": user_id, "cli": cli, "expected_email": expected_email})
        return {
            "attempt_id": "attempt-1",
            "cli": cli,
            "flow": "paste_code",
            "state": "awaiting_code",
            "verification_url": "https://claude.ai/oauth/authorize?x=1",
            "user_code": None,
            "expires_at": time.time() + 300,
            "error": None,
        }

    async def submit_code(self, *, user_id: str, attempt_id: str, code: str):  # type: ignore[no-untyped-def]
        if code != "good-code":
            raise BrokerError("an authorization code was already submitted")
        return {"attempt_id": attempt_id, "state": "completing"}

    async def poll(self, *, user_id: str, attempt_id: str):  # type: ignore[no-untyped-def]
        return {
            "attempt_id": attempt_id,
            "state": "completed",
            "result": self._result,
        }

    async def cancel(self, *, user_id: str, attempt_id: str):  # type: ignore[no-untyped-def]
        return {"attempt_id": attempt_id, "state": "cancelled"}

    async def refresh(self, *, user_id: str, cli: str, credential):  # type: ignore[no-untyped-def]
        raise BrokerError("not used in route tests")


def _harvested(email: str = "alice@example.com", org_id: str = "org-example") -> dict[str, Any]:
    return {
        "credential": {
            "claudeAiOauth": {
                "accessToken": "claude-access-secret",
                "refreshToken": "claude-refresh-secret",
                "expiresAt": (time.time() + 3600) * 1000,
                "subscriptionType": "enterprise",
            }
        },
        "tenant": {"organization_id": org_id, "email": email},
        "email": email,
    }


def _app(
    db_uri: str, broker: FakeBrokerClient | None, *, restricted: bool = True
) -> tuple[TestClient, HarnessLoginConnectionStore]:
    config = HarnessLoginConfig(
        cli="claude",
        provider_names=("claude-enterprise",),
        allowlists={"allowed_organization_ids": ("org-example",)} if restricted else {},
        broker=broker,
        broker_flow="paste_code" if broker is not None else None,
    )
    store = HarnessLoginConnectionStore(db_uri, SecretBox("enc"), provider="claude")
    app = FastAPI()
    app.include_router(
        create_connections_harness_login_router(config, store, auth_provider=_HeaderAuth()),
        prefix="/v1",
    )
    return TestClient(app), store


_ALICE = {"x-test-user": "alice@example.com"}


def test_broker_flow_connects_and_never_returns_secret(db_uri: str) -> None:
    broker = FakeBrokerClient(_harvested())
    client, store = _app(db_uri, broker)
    status = client.get("/v1/connections/claude/status", headers=_ALICE)
    assert status.json()["broker_available"] is True
    assert status.json()["broker_flow"] == "paste_code"

    start = client.post("/v1/connections/claude/login/start", headers=_ALICE)
    assert start.status_code == 200
    assert start.json()["verification_url"].startswith("https://claude.ai/")
    assert broker.started[0]["expected_email"] == "alice@example.com"

    code = client.post(
        "/v1/connections/claude/login/attempt-1/code",
        json={"code": "good-code"},
        headers=_ALICE,
    )
    assert code.status_code == 200

    poll = client.get("/v1/connections/claude/login/attempt-1", headers=_ALICE)
    assert poll.status_code == 200
    assert poll.json()["state"] == "completed"
    assert poll.json()["connected"] is True
    assert poll.json()["tenant"]["organization_id"] == "org-example"
    assert "claude-access-secret" not in poll.text
    assert "claude-refresh-secret" not in poll.text
    stored = store.get("alice@example.com", with_tokens=True)
    assert stored is not None and stored.secret["access_token"] == "claude-access-secret"


def test_broker_wrong_tenant_rejected_nothing_stored(db_uri: str) -> None:
    client, store = _app(db_uri, FakeBrokerClient(_harvested(org_id="org-other")))
    poll = client.get("/v1/connections/claude/login/attempt-1", headers=_ALICE)
    assert poll.json()["state"] == "failed"
    assert "allowlist" in poll.json()["error"]
    assert store.get("alice@example.com") is None


def test_broker_identity_mismatch_rejected(db_uri: str) -> None:
    client, store = _app(db_uri, FakeBrokerClient(_harvested(email="mallory@example.com")))
    poll = client.get("/v1/connections/claude/login/attempt-1", headers=_ALICE)
    assert poll.json()["state"] == "failed"
    assert store.get("alice@example.com") is None


def test_login_routes_404_without_broker(db_uri: str) -> None:
    client, _store = _app(db_uri, None)
    assert (
        client.get("/v1/connections/claude/status", headers=_ALICE).json()["broker_available"]
        is False
    )
    assert client.post("/v1/connections/claude/login/start", headers=_ALICE).status_code == 404
    assert client.get("/v1/connections/claude/login/attempt-1", headers=_ALICE).status_code == 404
