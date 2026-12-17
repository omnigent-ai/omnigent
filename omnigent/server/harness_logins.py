"""Per-user harness-login connections (Codex, Claude, Antigravity, Copilot).

First slice of #18240: a user connects an enterprise harness login once; the
secret is stored encrypted in the per-user credential store and vended to
their managed sandbox through the host credential broker. The login-broker
UI (server-side ``agy login`` / ``claude auth login`` processes, Codex and
Copilot device flows) and server-side refresh are follow-ups; this module
accepts the payloads those flows will submit:

- Codex: a pasted personal access token (JWT; tenant claims read from it).
- Claude Code: the harvested ``~/.claude/.credentials.json`` object.
- Antigravity: the harvested ``antigravity-oauth-token`` JSON object.
- Copilot: a pasted fine-grained PAT (``github_pat_…``).

Enterprise-only allowlists come from the operator's subscription provider
entries (``providers:`` in deployment config, ``kind: subscription`` with
inline ``allowed_*`` fields). When an allowlist is configured, connecting a
personal or mismatched-tenant login is rejected and nothing is stored, and
vending re-checks the stored tenant metadata (fail closed).

Tenant verification honesty: only Codex carries tenant identity inside the
credential itself (signed JWT claims; signature is not verified here — a
forged token simply will not work at the vendor, and the allowlist check
only gates which *real* workspace a token belongs to). The other payloads
do not reliably carry tenant identity, so when an allowlist is configured
for them, connect requires a ``verifier`` (the future login broker / vendor
API check) to attest the tenant; without one it fails closed rather than
trusting user-typed identity. Personal-plan markers that *are* in the
payload (Claude ``subscriptionType``, agy ``auth_method: consumer``) are
rejected whenever an allowlist is configured.

Refresh tokens are stored server-side only and never vended: the broker
payload is access-token-only for every harness.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

_logger = logging.getLogger(__name__)

#: Connection-provider names (also the ``cli:`` values) this module serves.
HARNESS_LOGIN_CLIS: tuple[str, ...] = ("codex", "claude", "antigravity", "copilot")

#: Metadata key under which the verified tenant identity is recorded.
_TENANT_METADATA_KEY = "tenant"

#: Claude subscription types that are personal plans, never enterprise.
_CLAUDE_PERSONAL_PLANS = frozenset({"free", "pro", "max"})


class HarnessLoginError(ValueError):
    """A connect payload was malformed or failed the tenant allowlist.

    Messages never include secret material.
    """


@dataclass
class HarnessLoginConfig:
    """Operator configuration for one harness-login connection provider.

    :param cli: Harness CLI name, e.g. ``"codex"``.
    :param provider_names: Subscription provider entry names in deployment
        config that enable this harness, e.g. ``("codex-enterprise",)``.
    :param allowlists: Merged tenant allowlists by config field name, e.g.
        ``{"allowed_workspace_ids": ("ws-1",)}``. Empty = unrestricted.
    :param verifier: Optional async tenant verifier for payloads that do
        not carry tenant identity: ``(cli, secret) -> tenant dict | None``.
        The future login broker / vendor API check plugs in here.
    :param enabled: Live feature-flag check, assigned by ``create_app``.
    """

    cli: str
    provider_names: tuple[str, ...] = ()
    allowlists: dict[str, tuple[str, ...]] = field(default_factory=dict)
    verifier: Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any] | None]] | None = None
    enabled: Callable[[], bool] = lambda: True

    @property
    def restricted(self) -> bool:
        """Whether any enterprise-only allowlist is configured."""
        return bool(self.allowlists)


def harness_login_configs_from_providers(
    providers: Mapping[str, Any],
) -> dict[str, HarnessLoginConfig]:
    """Build per-CLI configs from parsed subscription provider entries.

    Multiple entries for one CLI merge: provider names accumulate and
    allowlists union per field. If any entry for a CLI is restricted, the
    merged config is restricted (fail closed — an unrestricted sibling
    entry does not silently widen an operator's enterprise-only intent;
    per-entry connections are a follow-up).

    :param providers: ``{name: ProviderEntry}`` from ``load_providers``.
    :returns: ``{cli: HarnessLoginConfig}`` for CLIs with ≥1 entry.
    """
    configs: dict[str, HarnessLoginConfig] = {}
    for entry in providers.values():
        if getattr(entry, "kind", None) != "subscription":
            continue
        cli = getattr(entry, "cli", None)
        if cli not in HARNESS_LOGIN_CLIS:
            continue
        config = configs.setdefault(cli, HarnessLoginConfig(cli=cli))
        config.provider_names = (*config.provider_names, entry.name)
        for field_name, values in entry.tenant_allowlist.items():
            merged = dict.fromkeys((*config.allowlists.get(field_name, ()), *values))
            config.allowlists[field_name] = tuple(merged)
    return configs


def _require_string(payload: Mapping[str, Any], key: str, *, label: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise HarnessLoginError(f"{label} is missing or not a string")
    return value.strip()


def _jwt_claims(token: str) -> dict[str, Any]:
    """Decode (not verify) a JWT payload; ``{}`` when not a JWT."""
    parts = token.split(".")
    if len(parts) != 3:
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (binascii.Error, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def _parse_codex(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    token = _require_string(payload, "access_token", label="Codex access token")
    claims = _jwt_claims(token)
    auth_claims = claims.get("https://api.openai.com/auth")
    auth_claims = auth_claims if isinstance(auth_claims, dict) else {}
    tenant: dict[str, Any] = {}
    workspace_id = auth_claims.get("chatgpt_account_id") or claims.get("chatgpt_account_id")
    if isinstance(workspace_id, str) and workspace_id:
        tenant["workspace_id"] = workspace_id
    plan_type = auth_claims.get("chatgpt_plan_type") or claims.get("chatgpt_plan_type")
    if isinstance(plan_type, str) and plan_type:
        tenant["plan_type"] = plan_type
    expires_at = claims.get("exp") if isinstance(claims.get("exp"), (int, float)) else None
    secret = {"access_token": token}
    metadata = {"expires_at": expires_at, "status": "connected"}
    return secret, {**metadata, _TENANT_METADATA_KEY: tenant}


def _parse_claude(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    oauth = payload.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        raise HarnessLoginError("Claude credentials must carry a claudeAiOauth object")
    access_token = _require_string(oauth, "accessToken", label="Claude access token")
    refresh_token = oauth.get("refreshToken")
    expires_at_ms = oauth.get("expiresAt")
    subscription_type = oauth.get("subscriptionType")
    tenant: dict[str, Any] = {}
    if isinstance(subscription_type, str) and subscription_type:
        tenant["subscription_type"] = subscription_type
    secret = {"access_token": access_token}
    if isinstance(refresh_token, str) and refresh_token:
        secret["refresh_token"] = refresh_token
    metadata = {
        "expires_at": expires_at_ms / 1000 if isinstance(expires_at_ms, (int, float)) else None,
        "status": "connected",
        _TENANT_METADATA_KEY: tenant,
    }
    return secret, metadata


def _parse_antigravity(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    token = payload.get("token")
    if not isinstance(token, dict):
        raise HarnessLoginError("Antigravity token must carry a token object")
    access_token = _require_string(token, "access_token", label="Antigravity access token")
    refresh_token = token.get("refresh_token")
    auth_method = payload.get("auth_method")
    tenant: dict[str, Any] = {}
    if isinstance(auth_method, str) and auth_method:
        tenant["auth_method"] = auth_method
    secret = {"access_token": access_token}
    if isinstance(refresh_token, str) and refresh_token:
        secret["refresh_token"] = refresh_token
    metadata = {
        "expires_at": token.get("expiry") if isinstance(token.get("expiry"), str) else None,
        "status": "connected",
        _TENANT_METADATA_KEY: tenant,
    }
    return secret, metadata


def _parse_copilot(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    token = _require_string(payload, "access_token", label="Copilot token")
    if not token.startswith("github_pat_"):
        raise HarnessLoginError(
            "Copilot connect accepts a fine-grained PAT (github_pat_…) with the "
            "Copilot Requests permission; classic and broad OAuth tokens are not accepted"
        )
    return {"access_token": token}, {
        "expires_at": None,
        "status": "connected",
        _TENANT_METADATA_KEY: {},
    }


_PARSERS = {
    "codex": _parse_codex,
    "claude": _parse_claude,
    "antigravity": _parse_antigravity,
    "copilot": _parse_copilot,
}

#: Which tenant-metadata key each allowlist field is checked against.
_ALLOWLIST_TENANT_KEYS = {
    "allowed_workspace_ids": "workspace_id",
    "allowed_organization_ids": "organization_id",
    "allowed_domains": "domain",
    "allowed_gcp_projects": "gcp_project",
    "allowed_organizations": "organization",
}


def check_tenant_allowlist(config: HarnessLoginConfig, tenant: Mapping[str, Any]) -> None:
    """Fail closed when *tenant* does not satisfy the configured allowlists.

    A field whose tenant identity is missing or not listed raises. Domain
    comparison is case-insensitive; everything else is exact.
    """
    for field_name, allowed in config.allowlists.items():
        tenant_key = _ALLOWLIST_TENANT_KEYS.get(field_name)
        value = tenant.get(tenant_key) if tenant_key else None
        if not isinstance(value, str) or not value:
            raise HarnessLoginError(
                f"{config.cli} login tenant identity ({field_name}) could not be "
                "verified; enterprise-only allowlist is configured, so the "
                "connection was rejected"
            )
        if field_name == "allowed_domains":
            matches = value.lower() in {item.lower() for item in allowed}
        else:
            matches = value in allowed
        if not matches:
            raise HarnessLoginError(
                f"{config.cli} login belongs to a tenant that is not on the "
                "enterprise allowlist; personal or mismatched accounts are not allowed"
            )


def _reject_personal_plan(config: HarnessLoginConfig, tenant: Mapping[str, Any]) -> None:
    """Reject known personal-plan markers when an allowlist is configured."""
    if not config.restricted:
        return
    if config.cli == "claude" and tenant.get("subscription_type") in _CLAUDE_PERSONAL_PLANS:
        raise HarnessLoginError(
            "Claude login is a personal plan; enterprise-only allowlist is configured"
        )
    if config.cli == "antigravity" and tenant.get("auth_method") == "consumer":
        raise HarnessLoginError(
            "Antigravity login is a consumer account; enterprise-only allowlist is configured"
        )
    if config.cli == "codex" and tenant.get("plan_type") in {"free", "plus", "pro"}:
        raise HarnessLoginError(
            "Codex login is a personal plan; enterprise-only allowlist is configured"
        )


async def parse_and_validate_connect(
    config: HarnessLoginConfig, payload: Mapping[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate a connect payload; return ``(secret, metadata)`` to store.

    Raises :class:`HarnessLoginError` (storing nothing) on malformed
    payloads, personal plans, or allowlist mismatch. When an allowlist is
    configured and the payload carries no verifiable tenant identity, a
    configured ``verifier`` must attest it; otherwise fail closed.
    """
    parser = _PARSERS.get(config.cli)
    if parser is None:
        raise HarnessLoginError(f"unknown harness login provider {config.cli!r}")
    secret, metadata = parser(payload)
    tenant = dict(metadata.get(_TENANT_METADATA_KEY) or {})
    _reject_personal_plan(config, tenant)
    if config.restricted:
        try:
            check_tenant_allowlist(config, tenant)
        except HarnessLoginError:
            if config.verifier is None:
                raise
            attested = await config.verifier(config.cli, secret)
            if not attested:
                raise
            tenant = {**tenant, **attested}
            check_tenant_allowlist(config, tenant)
            metadata[_TENANT_METADATA_KEY] = tenant
    return secret, metadata


def _is_expired(metadata: Mapping[str, Any]) -> bool:
    expires_at = metadata.get("expires_at")
    if isinstance(expires_at, (int, float)):
        return expires_at <= time.time()
    return False


async def resolve_harness_login_credential(
    user_id: str, *, store: Any, client: Any
) -> dict[str, Any] | None:
    """Broker resolver: vend the owner's access token, never a refresh token.

    ``client`` is the :class:`HarnessLoginConfig`. Returns ``None``
    (``connected: false``) when disabled, not connected, undecryptable,
    expired (refresh is a follow-up), or the stored tenant no longer
    satisfies the allowlist.
    """
    config: HarnessLoginConfig | None = client
    if config is None or not config.enabled():
        return None
    import asyncio

    connection = await asyncio.to_thread(store.get, user_id, with_tokens=True)
    if connection is None or not connection.secret:
        return None
    metadata = connection.metadata or {}
    if config.restricted:
        try:
            check_tenant_allowlist(config, metadata.get(_TENANT_METADATA_KEY) or {})
        except HarnessLoginError:
            _logger.warning(
                "harness login vend rejected by allowlist: provider=%s user=%s",
                config.cli,
                user_id,
            )
            return None
    if _is_expired(metadata):
        return None
    access_token = connection.secret.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        return None
    return {
        "token": access_token,
        "provider": config.cli,
        "expires_at": metadata.get("expires_at"),
    }


def build_harness_logins(
    config: Mapping[str, Any] | None,
    *,
    storage_location: str,
    host_config: Mapping[str, Any] | None = None,
) -> dict[str, tuple[HarnessLoginConfig, Any]]:
    """Wire harness-login providers from deployment config, or ``{}``.

    Subscription provider entries are read from the top-level ``providers:``
    block and from ``sandbox.host_config.providers`` (the managed-sandbox
    deployment surface); both merge. Inert (``{}``) when no subscription
    entry names a harness CLI or when no credential cipher is configured —
    the feature additionally sits behind the default-off
    ``harness_logins`` feature flag in ``create_app``.
    """
    from omnigent.onboarding.provider_config import load_providers

    providers: dict[str, Any] = {}
    for source in (host_config, config):
        if source:
            providers.update(load_providers(dict(source)))
    configs = harness_login_configs_from_providers(providers)
    if not configs:
        return {}
    from omnigent.stores.credential_store import build_secret_cipher

    cipher = build_secret_cipher()
    if cipher is None:
        _logger.error(
            "Harness logins are configured but disabled: set the credential "
            "store's encryption key (OMNIGENT_CREDENTIAL_KMS_KEY_ID or "
            "OMNIGENT_CREDENTIAL_VAULT_KEY) to enable them."
        )
        return {}
    from omnigent.connections.harness_logins import HarnessLoginConnectionStore

    return {
        cli: (
            config,
            HarnessLoginConnectionStore(storage_location, cipher, provider=cli),
        )
        for cli, config in configs.items()
    }
