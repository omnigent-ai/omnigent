"""Route tests for write-only voice provider credentials and keychain isolation."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.onboarding.secrets import load_secret, store_secret
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.voice import create_voice_router
from omnigent.server.voice import (
    ALLOW_CLOUD_ENV,
    ELEVENLABS_API_KEY_ENV,
    OPENAI_API_KEY_ENV,
    PROVIDER_OPENAI,
    load_voice_config,
)


class _FixedUserAuthProvider:
    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    def get_user_id(self, request: object) -> str:
        del request
        return self._user_id


class _StubPermissionStore:
    def __init__(self, admins: set[str]) -> None:
        self._admins = admins

    def is_admin(self, user_id: str) -> bool:
        return user_id in self._admins


@pytest.fixture(autouse=True)
def _isolate_voice_secret_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep voice credential tests hermetic from the host OS keychain."""
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "omnigent-config"))


def test_voice_provider_credential_write_only_lifecycle_and_admin_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Write-only credential endpoints save/remove keys immediately and gate non-admins."""
    monkeypatch.delenv(OPENAI_API_KEY_ENV, raising=False)
    monkeypatch.delenv(ELEVENLABS_API_KEY_ENV, raising=False)
    monkeypatch.delenv(ALLOW_CLOUD_ENV, raising=False)
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    admin_app = FastAPI()
    admin_app.include_router(
        create_voice_router(
            auth_provider=UnifiedAuthProvider("header", local_single_user=True),
            permission_store=_StubPermissionStore({"admin-user"}),  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    with TestClient(admin_app) as tc:
        before = tc.get("/v1/voice/capabilities").json()
        openai_before = next(
            p for p in before["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_before["available"] is False
        assert openai_before["credential_source"] == "none"
        assert openai_before["can_manage_credentials"] is True

        api_key = "sk-example-write-only-test-key-987654321"
        invalid = tc.put("/v1/voice/providers/openai/credential", json={"api_key": api_key * 64})
        assert invalid.status_code == 422
        assert api_key not in invalid.text

        saved_resp = tc.put(
            "/v1/voice/providers/openai/credential",
            json={"api_key": api_key},
        )
        assert saved_resp.status_code == 200
        assert api_key not in saved_resp.text
        openai_after = next(
            p for p in saved_resp.json()["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_after["available"] is True
        assert openai_after["credential_source"] == "keychain"

        # Invalid provider name fails closed.
        bad = tc.put(
            "/v1/voice/providers/unknown/credential",
            json={"api_key": api_key},
        )
        assert bad.status_code == 400

        # Deleting removes the stored key immediately.
        deleted_resp = tc.delete("/v1/voice/providers/openai/credential")
        assert deleted_resp.status_code == 200
        openai_deleted = next(
            p for p in deleted_resp.json()["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_deleted["available"] is False
        assert openai_deleted["credential_source"] == "none"

    monkeypatch.delenv("OMNIGENT_LOCAL_SINGLE_USER")
    member_app = FastAPI()
    member_app.include_router(
        create_voice_router(
            auth_provider=_FixedUserAuthProvider("admin-user"),
            permission_store=_StubPermissionStore({"admin-user"}),  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    with TestClient(member_app, raise_server_exceptions=True) as tc:
        caps = tc.get("/v1/voice/capabilities").json()
        openai_member = next(
            p for p in caps["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_member["can_manage_credentials"] is False
        with pytest.raises(OmnigentError) as exc:
            tc.put(
                "/v1/voice/providers/openai/credential",
                json={"api_key": "sk-blocked-member-key-123456"},
            )
        assert exc.value.code == ErrorCode.FORBIDDEN
        with pytest.raises(OmnigentError) as exc:
            tc.delete("/v1/voice/providers/openai/credential")
        assert exc.value.code == ErrorCode.FORBIDDEN


def test_config_owned_credential_never_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "ambient-test-key")
    monkeypatch.delenv("TEST_VOICE_KEY", raising=False)
    store_secret("voice_openai_api_key", "saved-test-key")
    config = {
        "voice": {
            "providers": {
                "openai": {"api_key_ref": "env:TEST_VOICE_KEY", "base_url": "https://example.test"}
            }
        }
    }
    app = FastAPI()
    app.include_router(create_voice_router(server_config=config), prefix="/v1")
    with TestClient(app) as tc:
        provider = next(
            p
            for p in tc.get("/v1/voice/capabilities").json()["synthesis_providers"]
            if p["id"] == "openai"
        )
        assert not provider["available"]
        assert provider["credential_source"] == "config"
        assert provider["has_stored_credential"]
        assert (
            tc.put(
                "/v1/voice/providers/openai/credential", json={"api_key": "replacement"}
            ).status_code
            == 409
        )
        assert tc.delete("/v1/voice/providers/openai/credential").status_code == 200
        cfg = load_voice_config(config)
        assert cfg.openai and cfg.openai.base_url == "https://api.openai.com"
        assert cfg.openai.resolve_api_key() is None


def test_accounts_mode_cannot_manage_keys_on_a_local_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    accounts = UnifiedAuthProvider("accounts", local_single_user=True)
    monkeypatch.setattr(accounts, "get_user_id", lambda request: "member")
    app = FastAPI()
    app.include_router(
        create_voice_router(
            auth_provider=accounts,
            permission_store=_StubPermissionStore(set()),  # type: ignore[arg-type]
        )
    )
    with TestClient(app) as tc:
        caps = tc.get("/voice/capabilities").json()
        assert not any(p.get("can_manage_credentials") for p in caps["synthesis_providers"])
        for method in ("PUT", "DELETE"):
            with pytest.raises(OmnigentError) as denied:
                tc.request(
                    method, "/voice/providers/openai/credential", json={"api_key": "example-value"}
                )
            assert denied.value.code == ErrorCode.FORBIDDEN


def test_authenticated_server_without_permission_store_cannot_write_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    app = FastAPI()
    app.include_router(
        create_voice_router(auth_provider=_FixedUserAuthProvider("member")), prefix="/v1"
    )
    with TestClient(app) as tc, pytest.raises(OmnigentError) as denied:
        tc.delete("/v1/voice/providers/openai/credential")
    assert denied.value.code == ErrorCode.FORBIDDEN


def test_configured_keychain_entry_cannot_be_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "true")
    name = "voice_openai_api_key"
    store_secret(name, "example-key")
    app = FastAPI()
    app.include_router(
        create_voice_router(
            server_config={"voice": {"providers": {"openai": {"api_key_ref": f"keychain:{name}"}}}}
        )
    )
    with TestClient(app) as tc:
        caps = tc.get("/voice/capabilities").json()
        assert not next(p for p in caps["synthesis_providers"] if p["id"] == "openai")[
            "has_stored_credential"
        ]
        assert tc.delete("/voice/providers/openai/credential").status_code == 409
        assert load_secret(name) == "example-key"


def test_inaccessible_stored_key_does_not_use_an_ambient_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import keyring.errors

    monkeypatch.delenv("OMNIGENT_DISABLE_KEYRING")
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "ambient-example")

    def locked(service: str, name: str) -> str:
        raise keyring.errors.KeyringLocked()

    monkeypatch.setattr(keyring, "get_password", locked)
    cfg = load_voice_config({"voice": {"allow_cloud": True}})
    assert cfg.openai and cfg.openai.resolve_api_key() is None
