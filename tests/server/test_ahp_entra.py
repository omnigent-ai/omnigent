"""Entra access tokens sent with AHP ``authenticate``."""

from __future__ import annotations

import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from omnigent.ahp.protocol import AhpError, AhpErrorCode
from omnigent.server.ahp_entra import EntraAhpConfig, EntraAuthenticator
from omnigent.server.oidc import OIDCConfig
from omnigent.stores.permission_store import PermissionStore

TENANT_ISSUER = "https://login.example.com/tenant-1/v2.0"
APP_ID = "11111111-2222-3333-4444-555555555555"
RESOURCE = f"api://{APP_ID}"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Jwks:
    def get_signing_key_from_jwt(self, token: str) -> Any:
        return SimpleNamespace(key=KEY.public_key())


class _Users:
    def __init__(self, *users: str) -> None:
        self.users = set(users)

    def user_exists(self, user_id: str) -> bool:
        return user_id in self.users


def _config(
    user_claim: str = "preferred_username", *, skip_email_verification: bool = True
) -> EntraAhpConfig:
    return EntraAhpConfig(
        resource=RESOURCE,
        scopes=(f"{RESOURCE}/user_impersonation",),
        audiences=(RESOURCE, APP_ID),
        issuers=(TENANT_ISSUER,),
        jwks_uri="https://login.example.com/keys",
        user_claim=user_claim,
        skip_email_verification=skip_email_verification,
    )


def _authenticator(
    *users: str,
    config: EntraAhpConfig | None = None,
    admitted: Callable[[str], bool] = lambda _email: True,
) -> EntraAuthenticator:
    return EntraAuthenticator(
        config or _config(),
        cast(PermissionStore, _Users(*users)),
        admitted,
        jwks_client=cast(Any, _Jwks()),
    )


def _token(key: Any = KEY, **overrides: Any) -> str:
    claims: dict[str, Any] = {
        "iss": TENANT_ISSUER,
        "aud": APP_ID,
        "exp": int(time.time()) + 3600,
        "scp": "user_impersonation",
        "preferred_username": "Dev@Example.com",
    }
    claims.update(overrides)
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="RS256")


async def test_valid_token_maps_to_the_existing_user() -> None:
    expires = int(time.time()) + 1800

    grant = await _authenticator("dev@example.com").authenticate(RESOURCE, _token(exp=expires))

    assert grant.user_id == "dev@example.com"
    assert grant.expires_at == expires


async def test_v1_token_audience_is_accepted() -> None:
    grant = await _authenticator("dev@example.com").authenticate(RESOURCE, _token(aud=RESOURCE))

    assert grant.user_id == "dev@example.com"


@pytest.mark.parametrize(
    ("token", "message"),
    [
        (_token(key=OTHER_KEY), "Invalid or expired token"),
        (_token(exp=int(time.time()) - 600), "Invalid or expired token"),
        (_token(aud="api://another-app"), "Invalid or expired token"),
        (_token(iss="https://login.example.com/tenant-2/v2.0"), "Invalid or expired token"),
        (_token(scp=None, roles=["Admin"]), "Token is not a delegated user token"),
        (_token(scp="Files.Read"), "Token lacks the required scope"),
        (_token(preferred_username=None), "Token has no 'preferred_username' claim"),
    ],
    ids=["wrong-key", "expired", "wrong-audience", "other-tenant", "app-only", "scope", "no-user"],
)
async def test_unusable_tokens_ask_the_client_to_sign_in_again(token: str, message: str) -> None:
    with pytest.raises(AhpError) as error:
        await _authenticator("dev@example.com").authenticate(RESOURCE, token)

    assert error.value.code == AhpErrorCode.AUTH_REQUIRED
    assert error.value.message == message


async def test_users_must_sign_in_on_the_web_first() -> None:
    with pytest.raises(AhpError) as error:
        await _authenticator().authenticate(RESOURCE, _token())

    assert error.value.code == AhpErrorCode.PERMISSION_DENIED


async def test_users_the_web_would_refuse_are_refused() -> None:
    checked: list[str] = []

    def admitted(email: str) -> bool:
        checked.append(email)
        return False

    with pytest.raises(AhpError) as error:
        await _authenticator("dev@example.com", admitted=admitted).authenticate(RESOURCE, _token())

    assert error.value.code == AhpErrorCode.PERMISSION_DENIED
    assert checked == ["dev@example.com"]


async def test_a_custom_claim_needs_the_email_verification_opt_out() -> None:
    authenticator = _authenticator(
        "dev@example.com", config=_config(skip_email_verification=False)
    )

    with pytest.raises(AhpError) as error:
        await authenticator.authenticate(RESOURCE, _token())

    assert error.value.code == AhpErrorCode.PERMISSION_DENIED


@pytest.mark.parametrize(("verified", "accepted"), [(True, True), ("true", True), (None, False)])
async def test_the_email_claim_must_be_verified(verified: object, accepted: bool) -> None:
    authenticator = _authenticator(
        "dev@example.com", config=_config("email", skip_email_verification=False)
    )
    token = _token(email="dev@example.com", email_verified=verified)

    if accepted:
        assert (await authenticator.authenticate(RESOURCE, token)).user_id == "dev@example.com"
    else:
        with pytest.raises(AhpError) as error:
            await authenticator.authenticate(RESOURCE, token)
        assert error.value.code == AhpErrorCode.PERMISSION_DENIED


async def test_token_for_another_resource_is_refused() -> None:
    with pytest.raises(AhpError) as error:
        await _authenticator("dev@example.com").authenticate("api://another-app", _token())

    assert error.value.code == AhpErrorCode.AUTH_REQUIRED


def test_protected_resource_metadata_names_the_api_and_tenant() -> None:
    [metadata] = _authenticator().protected_resources()

    assert metadata["resource"] == RESOURCE
    assert metadata["authorization_servers"] == [TENANT_ISSUER]
    assert metadata["scopes_supported"] == [f"{RESOURCE}/user_impersonation"]
    assert metadata["required"] is True


def test_config_defaults_follow_the_oidc_sign_in(monkeypatch: pytest.MonkeyPatch) -> None:
    oidc = cast(
        OIDCConfig,
        SimpleNamespace(
            issuer=TENANT_ISSUER,
            client_id=APP_ID,
            jwks_uri="https://login.example.com/keys",
            email_claim="preferred_username",
            skip_email_verification=True,
        ),
    )
    monkeypatch.setenv("OMNIGENT_AHP_ENTRA_RESOURCE", RESOURCE + "/")
    for name in ("SCOPES", "AUDIENCES", "ISSUERS", "USER_CLAIM"):
        monkeypatch.delenv(f"OMNIGENT_AHP_ENTRA_{name}", raising=False)

    config = EntraAhpConfig.from_env(oidc)

    assert config == _config()


def test_config_is_off_without_a_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_AHP_ENTRA_RESOURCE", raising=False)

    assert EntraAhpConfig.from_env(None) is None
