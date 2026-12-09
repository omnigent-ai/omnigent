"""Route tests for write-only voice provider credentials and keychain isolation."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.onboarding.secrets import load_secret, store_secret
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.voice import create_voice_router
from omnigent.server.voice import (
    ALLOW_CLOUD_ENV,
    ELEVENLABS_API_KEY_ENV,
    OPENAI_API_KEY_ENV,
    PROVIDER_OPENAI,
    REASON_CREDENTIAL_UNAVAILABLE,
    load_voice_config,
    voice_capabilities,
)


class _FixedUserAuthProvider:
    def __init__(self, user_id: str) -> None:
        self._user_id = user_id

    def get_user_id(self, request: object) -> str:
        del request
        return self._user_id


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
        ),
        prefix="/v1",
    )
    with TestClient(member_app, raise_server_exceptions=True) as tc:
        caps = tc.get("/v1/voice/capabilities").json()
        openai_member = next(
            p for p in caps["transcription_providers"] if p["id"] == PROVIDER_OPENAI
        )
        assert openai_member["can_manage_credentials"] is False
        assert (
            tc.put(
                "/v1/voice/providers/openai/credential",
                json={"api_key": "sk-blocked-member-key-123456"},
            ).status_code
            == 403
        )
        assert tc.delete("/v1/voice/providers/openai/credential").status_code == 403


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
        )
    )
    with TestClient(app) as tc:
        caps = tc.get("/voice/capabilities").json()
        assert not any(p.get("can_manage_credentials") for p in caps["synthesis_providers"])
        for method in ("PUT", "DELETE"):
            resp = tc.request(
                method, "/voice/providers/openai/credential", json={"api_key": "example-value"}
            )
            assert resp.status_code == 403


def test_authenticated_non_local_user_cannot_write_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    app = FastAPI()
    app.include_router(
        create_voice_router(auth_provider=_FixedUserAuthProvider("member")), prefix="/v1"
    )
    with TestClient(app) as tc:
        assert tc.delete("/v1/voice/providers/openai/credential").status_code == 403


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


def test_locked_keyring_falls_back_to_env_and_reports_unavailable_for_keychain_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import keyring.errors

    monkeypatch.delenv("OMNIGENT_DISABLE_KEYRING")
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "ambient-example")

    def locked(service: str, name: str) -> str:
        raise keyring.errors.KeyringLocked()

    monkeypatch.setattr(keyring, "get_password", locked)

    # Without api_key_ref, locked keyring still falls back to configured env vars.
    cfg = load_voice_config({"voice": {"allow_cloud": True}})
    assert cfg.openai is not None
    assert cfg.openai.credential() == ("ambient-example", "env")

    # Without api_key_ref and without env vars, locked keyring reports credential_unavailable.
    monkeypatch.delenv(OPENAI_API_KEY_ENV)
    caps = voice_capabilities({"voice": {"allow_cloud": True}}, single_user=True)
    openai_cap = next(p for p in caps["transcription_providers"] if p["id"] == "openai")
    assert openai_cap["available"] is False
    assert openai_cap["credential_source"] == "unavailable"
    assert openai_cap["unavailable_reason"] == REASON_CREDENTIAL_UNAVAILABLE

    # Explicit api_key_ref="keychain:..." on a locked keyring reports credential_unavailable
    # (not api_key_missing) and does NOT fall back to env vars.
    monkeypatch.setenv(OPENAI_API_KEY_ENV, "ambient-example")
    for ref in ("keychain:voice_openai_api_key", "keychain:custom_openai_secret"):
        ref_caps = voice_capabilities(
            {"voice": {"providers": {"openai": {"api_key_ref": ref}}}},
            single_user=True,
        )
        ref_cap = next(p for p in ref_caps["transcription_providers"] if p["id"] == "openai")
        assert ref_cap["available"] is False
        assert ref_cap["credential_source"] == "config"
        assert ref_cap["unavailable_reason"] == REASON_CREDENTIAL_UNAVAILABLE


def test_corrupt_secrets_json_returns_503_and_credential_routes_enforce_origin_and_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PUT/DELETE return 503 on corrupt secrets.json, enforce trusted Origin, and cap body size."""
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    config_home = tmp_path / "omnigent-config"
    config_home.mkdir(parents=True, exist_ok=True)
    (config_home / "secrets.json").write_text("{not-valid-json")

    app = FastAPI()
    app.include_router(create_voice_router(), prefix="/v1")
    with TestClient(app) as tc:
        # Untrusted cross-site Origin is rejected on both PUT and DELETE.
        assert (
            tc.put(
                "/v1/voice/providers/openai/credential",
                json={"api_key": "sk-valid-key-1234567890"},
                headers={"Origin": "https://evil.example"},
            ).status_code
            == 403
        )
        assert (
            tc.delete(
                "/v1/voice/providers/openai/credential",
                headers={"Origin": "https://evil.example"},
            ).status_code
            == 403
        )

        # Oversized body (> 4 KiB) is rejected with 413 before full parsing.
        assert (
            tc.put(
                "/v1/voice/providers/openai/credential",
                content='{"api_key":"' + ("a" * 5000) + '"}',
                headers={"Content-Type": "application/json"},
            ).status_code
            == 413
        )

        # Corrupt secrets.json maps JSONDecodeError to 503 (not 400) on PUT and DELETE.
        assert (
            tc.put(
                "/v1/voice/providers/openai/credential",
                json={"api_key": "sk-valid-key-1234567890"},
            ).status_code
            == 503
        )
        assert tc.delete("/v1/voice/providers/openai/credential").status_code == 503
