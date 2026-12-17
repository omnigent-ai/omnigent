"""Microsoft Entra ID access tokens for the AHP host (``WS /v1/ahp``).

VS Code signs AHP clients in at the protocol level: it reads the
``protectedResources`` an agent advertises, gets an access token for that
resource from its own Microsoft sign-in, and sends it in an ``authenticate``
request. This module validates those tokens against the same Entra tenant the
server already uses for OIDC web sign-in, and maps them to the same Omnigent
user.

Configuration
-------------

The server must run in OIDC mode with an Entra issuer. Then:

- ``OMNIGENT_AHP_ENTRA_RESOURCE`` (required): the Application ID URI of the
  Entra app that exposes the API, e.g. ``api://11111111-2222-3333-4444-555555555555``.
  The app must expose a delegated scope (``user_impersonation`` by default)
  and pre-authorize the VS Code client, or have admin consent.
- ``OMNIGENT_AHP_ENTRA_SCOPES`` (optional): space-separated scopes the client
  should request. Defaults to ``<resource>/user_impersonation``.
- ``OMNIGENT_AHP_ENTRA_AUDIENCES`` (optional): comma-separated accepted
  ``aud`` values. Defaults to the resource and the OIDC client id, which
  covers v1 tokens (``aud`` = URI) and v2 tokens (``aud`` = app id).
- ``OMNIGENT_AHP_ENTRA_ISSUERS`` (optional): comma-separated accepted ``iss``
  values. Defaults to the OIDC issuer (v2 tokens). Add
  ``https://sts.windows.net/<tenant>/`` to accept v1 tokens.
- ``OMNIGENT_AHP_ENTRA_USER_CLAIM`` (optional): the claim holding the user's
  email. Defaults to ``OMNIGENT_OIDC_EMAIL_CLAIM``.

Who may connect
---------------

A token is accepted only when it is a delegated user token (it carries
``scp``) with the expected scope, and its user claim passes the same checks
as web sign-in:

- The ``email`` claim needs ``email_verified``; any other claim (Entra's
  ``preferred_username``) needs ``OMNIGENT_OIDC_SKIP_EMAIL_VERIFICATION``,
  just as web sign-in does.
- The user must pass the server's admission policy (domain allowlist, admin
  list, invites) on every sign-in, so removing a domain also locks out
  VS Code.
- The user must already exist on this server (have signed in on the web
  once). The AHP path never creates users.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

import jwt

from omnigent.ahp.connection import AuthGrant
from omnigent.ahp.protocol import AhpError, AhpErrorCode
from omnigent.server.oidc import OIDCConfig
from omnigent.stores.permission_store import PermissionStore

_logger = logging.getLogger(__name__)

RESOURCE_ENV: Final[str] = "OMNIGENT_AHP_ENTRA_RESOURCE"
SCOPES_ENV: Final[str] = "OMNIGENT_AHP_ENTRA_SCOPES"
AUDIENCES_ENV: Final[str] = "OMNIGENT_AHP_ENTRA_AUDIENCES"
ISSUERS_ENV: Final[str] = "OMNIGENT_AHP_ENTRA_ISSUERS"
USER_CLAIM_ENV: Final[str] = "OMNIGENT_AHP_ENTRA_USER_CLAIM"

_DEFAULT_SCOPE_NAME: Final[str] = "user_impersonation"
_ALGORITHMS: Final[list[str]] = ["RS256"]
_LEEWAY_SECONDS: Final[int] = 60


def _split(raw: str | None, sep: str) -> list[str]:
    return [part.strip() for part in (raw or "").split(sep) if part.strip()]


@dataclass(frozen=True)
class EntraAhpConfig:
    """Settings for validating Entra access tokens on the AHP host.

    :param resource: Application ID URI, e.g. ``"api://1111-..."``.
    :param scopes: Scopes the client requests, e.g. ``("api://1111-.../user_impersonation",)``.
    :param audiences: Accepted ``aud`` values.
    :param issuers: Accepted ``iss`` values.
    :param jwks_uri: Where the signing keys are published.
    :param user_claim: Claim that holds the user's email, e.g. ``"preferred_username"``.
    :param skip_email_verification: ``OMNIGENT_OIDC_SKIP_EMAIL_VERIFICATION``;
        required to trust any claim other than a verified ``email``.
    """

    resource: str
    scopes: tuple[str, ...]
    audiences: tuple[str, ...]
    issuers: tuple[str, ...]
    jwks_uri: str
    user_claim: str
    skip_email_verification: bool = False

    @property
    def scope_names(self) -> frozenset[str]:
        """Bare scope names as they appear in a token's ``scp`` claim."""
        return frozenset(scope.rsplit("/", 1)[-1] for scope in self.scopes)

    @classmethod
    def from_env(cls, oidc: OIDCConfig | None) -> EntraAhpConfig | None:
        """Build the config from the environment.

        :param oidc: The server's OIDC config; ``None`` outside OIDC mode.
        :returns: The config, or ``None`` when the AHP resource is not set or
            the server has no usable OIDC config.
        """
        resource = (os.environ.get(RESOURCE_ENV) or "").strip().rstrip("/")
        if not resource:
            return None
        if oidc is None or not oidc.jwks_uri:
            _logger.warning(
                "%s is set but the server is not in OIDC mode; AHP sign-in is off", RESOURCE_ENV
            )
            return None
        scopes = tuple(_split(os.environ.get(SCOPES_ENV), " ")) or (
            f"{resource}/{_DEFAULT_SCOPE_NAME}",
        )
        audiences = tuple(_split(os.environ.get(AUDIENCES_ENV), ",")) or (resource, oidc.client_id)
        issuers = tuple(_split(os.environ.get(ISSUERS_ENV), ",")) or (oidc.issuer,)
        user_claim = (os.environ.get(USER_CLAIM_ENV) or oidc.email_claim).strip()
        return cls(
            resource=resource,
            scopes=scopes,
            audiences=audiences,
            issuers=issuers,
            jwks_uri=oidc.jwks_uri,
            user_claim=user_claim,
            skip_email_verification=oidc.skip_email_verification,
        )


class EntraAuthenticator:
    """Validate Entra access tokens sent with AHP ``authenticate``.

    :param config: Validation settings.
    :param permission_store: Used to require that the user already exists.
    :param admitted: The web sign-in admission policy, e.g.
        ``OidcAdmissionPolicy.is_admitted``.
    :param jwks_client: Signing-key client; injectable for tests.
    """

    def __init__(
        self,
        config: EntraAhpConfig,
        permission_store: PermissionStore,
        admitted: Callable[[str], bool],
        *,
        jwks_client: jwt.PyJWKClient | None = None,
    ) -> None:
        self._config = config
        self._permission_store = permission_store
        self._admitted = admitted
        self._jwks = jwks_client or jwt.PyJWKClient(config.jwks_uri, cache_keys=True)

    def protected_resources(self) -> list[dict[str, Any]]:
        """RFC 9728 metadata for the Entra API, advertised on every agent."""
        return [
            {
                "resource": self._config.resource,
                "resource_name": "Omnigent",
                "authorization_servers": [self._config.issuers[0]],
                "scopes_supported": list(self._config.scopes),
                "bearer_methods_supported": ["header"],
                "required": True,
            }
        ]

    async def authenticate(self, resource: str, token: str) -> AuthGrant:
        """Validate *token* and map it to an existing Omnigent user.

        :param resource: The resource the client signed in for.
        :param token: The Entra access token.
        :returns: The user and the token's expiry.
        :raises AhpError: ``AuthRequired`` for an unusable token,
            ``PermissionDenied`` for a valid token whose user may not connect.
        """
        if resource.rstrip("/") != self._config.resource:
            raise AhpError(AhpErrorCode.AUTH_REQUIRED, f"Unknown resource: {resource}")
        if not token:
            raise AhpError(AhpErrorCode.AUTH_REQUIRED, "Missing token")
        claims = await asyncio.to_thread(self._decode, token)
        user_id = self._user_for(claims)
        if not await asyncio.to_thread(self._admitted, user_id):
            raise AhpError(AhpErrorCode.PERMISSION_DENIED, "This account may not use this server")
        exists = await asyncio.to_thread(self._permission_store.user_exists, user_id)
        if not exists:
            raise AhpError(
                AhpErrorCode.PERMISSION_DENIED,
                "Sign in to Omnigent in a browser once before connecting from VS Code",
            )
        expires = claims.get("exp")
        return AuthGrant(
            user_id=user_id,
            expires_at=float(expires) if isinstance(expires, int | float) else None,
        )

    def _decode(self, token: str) -> dict[str, Any]:
        try:
            key = self._jwks.get_signing_key_from_jwt(token)
            claims: dict[str, Any] = jwt.decode(
                token,
                key.key,
                algorithms=_ALGORITHMS,
                audience=list(self._config.audiences),
                issuer=list(self._config.issuers),
                leeway=_LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud"]},
            )
        except (jwt.InvalidTokenError, jwt.PyJWKClientError) as exc:
            _logger.info("AHP access token rejected: %s", exc)
            raise AhpError(AhpErrorCode.AUTH_REQUIRED, "Invalid or expired token") from exc
        return claims

    def _user_for(self, claims: dict[str, Any]) -> str:
        granted = set(str(claims.get("scp") or "").split())
        if not granted:
            raise AhpError(AhpErrorCode.AUTH_REQUIRED, "Token is not a delegated user token")
        if not granted & self._config.scope_names:
            raise AhpError(AhpErrorCode.AUTH_REQUIRED, "Token lacks the required scope")
        raw = claims.get(self._config.user_claim)
        if not isinstance(raw, str) or not raw.strip():
            raise AhpError(
                AhpErrorCode.AUTH_REQUIRED,
                f"Token has no {self._config.user_claim!r} claim",
            )
        if not self._config.skip_email_verification:
            # Same rule as web sign-in: ``email_verified`` vouches only for the
            # ``email`` claim, so any other claim needs the explicit opt-out.
            verified = self._config.user_claim == "email" and _is_true(
                claims.get("email_verified")
            )
            if not verified:
                _logger.warning(
                    "AHP access token rejected: %s is not a verified email "
                    "(set OMNIGENT_OIDC_SKIP_EMAIL_VERIFICATION to trust it)",
                    self._config.user_claim,
                )
                raise AhpError(
                    AhpErrorCode.PERMISSION_DENIED,
                    f"The token's {self._config.user_claim!r} is not a verified email",
                )
        return raw.strip().lower()


def _is_true(value: object) -> bool:
    """Whether a claim asserts ``true`` (a boolean, or the string some IdPs send)."""
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")
