"""Tenant verifiers for per-user harness logins (core shell).

Plug into the ``verifier`` seam of
:class:`~omnigent.server.harness_logins.HarnessLoginConfig`:
``(cli, secret) -> tenant dict | None``. The login broker also uses these
parsers to attest identity right after harvest. A verifier returns only
non-secret tenant identity (organization id, hosted domain, seat-assigning
org, account email); it never logs or returns token material. Any vendor
error, unexpected shape, or missing identity returns ``None`` so the
enterprise allowlist check fails closed.

This core ships the dispatch shell only: no per-harness verifier is
registered yet, so every call returns ``None`` (fail closed). Each harness
layer adds its vendor-shape parser and ``_verify_*`` method here, with the
shape-honesty notes for that vendor.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from omnigent.server.harness_logins import _jwt_claims

_logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_S = 15.0


def _string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _first_string(source: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = _string(source.get(key))
        if value:
            return value
    return None


def parse_codex_claims(access_token: str) -> dict[str, Any] | None:
    """Attest Codex workspace/plan/email from access-token JWT claims."""
    claims = _jwt_claims(access_token)
    if not claims:
        return None
    auth_claims = claims.get("https://api.openai.com/auth")
    auth_claims = auth_claims if isinstance(auth_claims, dict) else {}
    profile_claims = claims.get("https://api.openai.com/profile")
    profile_claims = profile_claims if isinstance(profile_claims, dict) else {}
    tenant: dict[str, Any] = {}
    workspace_id = _string(auth_claims.get("chatgpt_account_id")) or _string(
        claims.get("chatgpt_account_id")
    )
    if workspace_id:
        tenant["workspace_id"] = workspace_id
    plan_type = _string(auth_claims.get("chatgpt_plan_type")) or _string(
        claims.get("chatgpt_plan_type")
    )
    if plan_type:
        tenant["plan_type"] = plan_type
    email = (
        _string(profile_claims.get("email"))
        or _string(claims.get("email"))
        or _string(auth_claims.get("email"))
    )
    if email:
        tenant["email"] = email
    return tenant or None


class HarnessTenantVerifier:
    """Vendor-API tenant verifier; one instance serves every CLI.

    :param transport: Injectable httpx transport for tests (labelled
        fakes); ``None`` uses the real network. Only the fixed vendor
        endpoints above are ever called, with the connecting user's own
        access token.
    """

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S, transport=self._transport)

    async def __call__(self, cli: str, secret: Mapping[str, Any]) -> dict[str, Any] | None:
        """Verifier seam: ``(cli, secret) -> tenant | None`` (fail closed)."""
        access_token = _string(secret.get("access_token"))
        if not access_token:
            return None
        try:
            if cli == "codex":
                return parse_codex_claims(access_token)
        except Exception:  # noqa: BLE001 — verification failure must fail closed, not 500
            _logger.warning("harness login tenant verification failed: provider=%s", cli)
            return None
        return None


def make_tenant_verifier(
    *, transport: httpx.AsyncBaseTransport | None = None
) -> Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any] | None]]:
    """Build the verifier callable ``HarnessLoginConfig.verifier`` expects."""
    return HarnessTenantVerifier(transport=transport)
