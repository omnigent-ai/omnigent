"""Per-user harness-login connections (Codex, Claude, Antigravity, Copilot).

A user connects an enterprise harness login once; the secret is stored
encrypted in the per-user credential store and vended to server-launched
sessions through the host credential broker, refreshed server-side under a
per-connection DB lease (see :func:`refresh_harness_login`). The login
broker (:mod:`omnigent.server.harness_login_broker`) runs the vendor
flows and submits the same payloads paste/import accepts:

- Codex: a pasted personal access token (JWT; tenant claims read from it).
- Claude Code: the harvested ``~/.claude/.credentials.json`` object.
- Antigravity: the harvested ``antigravity-oauth-token`` JSON object.
- Copilot: a pasted fine-grained PAT (``github_pat_…``) or a GitHub App
  user token (``ghu_…``) from the broker device flow.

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
for them, connect requires a ``verifier`` (vendor-API check in
:mod:`omnigent.server.harness_login_verifiers`, or the login broker's
post-harvest attestation) to attest the tenant; without one it fails
closed rather than trusting user-typed identity. Personal-plan markers that *are* in the
payload (Claude ``subscriptionType``, agy ``auth_method: consumer``) are
rejected whenever an allowlist is configured.

Refresh tokens are stored server-side only and never vended: the broker
payload is access-token-only for every harness.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import copy
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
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


#: Connection status machine: ``connected -> expiring -> needs_relogin |
#: revoked``. ``expiring`` is derived from the expiry; the terminal states
#: are persisted in metadata so a dead refresh chain is never retried.
STATUS_CONNECTED = "connected"
STATUS_EXPIRING = "expiring"
STATUS_NEEDS_RELOGIN = "needs_relogin"
STATUS_REVOKED = "revoked"

#: Metadata ``status_reason`` values. Only ``refresh_unavailable`` is
#: retryable: no rotation was attempted, so a later refresh may succeed.
#: The others mean the stored refresh chain must not be presented again.
REASON_REFRESH_UNAVAILABLE = "refresh_unavailable"
REASON_REFRESH_REJECTED = "refresh_rejected"
REASON_REFRESH_UNKNOWN_OUTCOME = "refresh_unknown_outcome"
REASON_NO_REFRESH_TOKEN = "no_refresh_token"
REASON_ALLOWLIST = "allowlist"
REASON_REVOKED = "revoked"

#: Refresh on vend when the access token expires within this margin.
DEFAULT_REFRESH_MARGIN_SECONDS = 300
#: Report ``expiring`` (and sweep) when expiry is within this window.
DEFAULT_EXPIRING_WINDOW_SECONDS = 900
#: Lease TTL; must exceed the refresher's own timeout (see refresher contract).
DEFAULT_REFRESH_LEASE_TTL_SECONDS = 180


@dataclass
class HarnessLoginRefreshResult:
    """A refresher's success: the new secret plus metadata to merge.

    ``metadata`` may carry ``expires_at`` and ``tenant`` (merged over the
    stored tenant); the allowlist is re-checked against the merged tenant
    before anything is stored or vended.
    """

    secret: dict[str, Any]
    metadata: dict[str, Any] = field(default_factory=dict)


class HarnessLoginRefreshUnavailable(Exception):
    """Refresh certainly did not happen (broker down / not configured).

    Raise only when no token rotation can have occurred; the connection
    keeps its status and a later attempt may retry.
    """


class HarnessLoginRefreshRejected(Exception):
    """The vendor definitively rejected the refresh (dead refresh chain).

    :param revoked: ``True`` when the login/seat itself is gone (revoked,
        seat unassigned, tenant removed); ``False`` for a plain rejection
        that a fresh login fixes. Either way the chain is never retried.
    """

    def __init__(self, message: str = "", *, revoked: bool = False) -> None:
        super().__init__(message)
        self.revoked = revoked


#: Injectable refresher: ``(user_id, cli, secret) -> result``. The login broker
#: plugs in here (it re-runs the official CLI; the server never
#: reimplements vendor OAuth or extracts embedded client secrets). Any
#: exception other than the two above is an unknown outcome — the vendor
#: may have rotated the refresh token — and fails closed to
#: ``needs_relogin`` without retry. Implementations must time out well
#: within the refresh lease TTL.
HarnessLoginRefresher = Callable[
    [str, str, Mapping[str, Any]], Awaitable[HarnessLoginRefreshResult]
]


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
    :param provider_entries: Raw subscription provider entries by name, as
        written in deployment config; the per-owner host-config render
        merges these over the deployment ``host_config`` at launch.
    :param refresher: Optional async credential refresher (the login
        broker plugs in here). ``None`` = refresh unavailable: tokens vend
        until expiry, then the connection flips to ``needs_relogin``.
    :param refresh_margin_seconds: Refresh on vend within this of expiry.
    :param expiring_window_seconds: ``expiring`` status / sweep horizon.
    :param refresh_lease_ttl_seconds: DB lease TTL for one refresh attempt.
    :param activity_hook: Called on vend/status activity so ``create_app``
        can lazily start the background sweep once the flag turns on.
    :param broker: Login-broker client (see
        :mod:`omnigent.server.harness_login_broker`), or ``None`` when
        only paste/import connect is offered.
    :param broker_flow: Flow kind the broker runs for this CLI.
    """

    cli: str
    provider_names: tuple[str, ...] = ()
    allowlists: dict[str, tuple[str, ...]] = field(default_factory=dict)
    verifier: Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any] | None]] | None = None
    enabled: Callable[[], bool] = lambda: True
    provider_entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    refresher: HarnessLoginRefresher | None = None
    refresh_margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS
    expiring_window_seconds: int = DEFAULT_EXPIRING_WINDOW_SECONDS
    refresh_lease_ttl_seconds: int = DEFAULT_REFRESH_LEASE_TTL_SECONDS
    activity_hook: Callable[[], None] | None = None
    broker: Any | None = None  # BrokerClient for login-broker flows, if enabled
    broker_flow: str | None = None  # "paste_code" | "device" when broker serves this CLI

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
        raw_entry: dict[str, Any] = {"kind": "subscription", "cli": cli}
        if entry.default_families:
            raw_entry["default"] = sorted(entry.default_families)
        raw_entry.update(entry.tenant_allowlist_config())
        config.provider_entries[entry.name] = raw_entry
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
    refresh_token = payload.get("refresh_token")
    if isinstance(refresh_token, str) and refresh_token:
        secret["refresh_token"] = refresh_token
    metadata = {"expires_at": expires_at, "status": "connected"}
    return secret, {**metadata, _TENANT_METADATA_KEY: tenant}


def _parse_claude(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    # Preferred: flat fields from the Settings form (access_token,
    # refresh_token, expires_at, subscription_type) — only what vend,
    # refresh and the personal-plan check need. The harvested
    # credentials-file shape (claudeAiOauth) stays accepted for the
    # login broker and API compatibility. Tenant identity is never
    # taken from user-typed fields; allowlists need vendor attestation.
    oauth = payload.get("claudeAiOauth")
    if isinstance(oauth, dict):
        access_token = _require_string(oauth, "accessToken", label="Claude access token")
        refresh_token = oauth.get("refreshToken")
        expires_at = _parse_expiry_field(oauth.get("expiresAt"))
        subscription_type = oauth.get("subscriptionType")
    else:
        access_token = _require_string(payload, "access_token", label="Claude access token")
        refresh_token = payload.get("refresh_token")
        expires_at = _parse_expiry_field(payload.get("expires_at"))
        subscription_type = payload.get("subscription_type")
    tenant: dict[str, Any] = {}
    if isinstance(subscription_type, str) and subscription_type:
        tenant["subscription_type"] = subscription_type
    secret = {"access_token": access_token}
    if isinstance(refresh_token, str) and refresh_token:
        secret["refresh_token"] = refresh_token
    metadata = {
        "expires_at": expires_at,
        "status": "connected",
        _TENANT_METADATA_KEY: tenant,
    }
    return secret, metadata


def _parse_antigravity(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    # Preferred: flat fields from the Settings form (access_token,
    # refresh_token, expires_at, auth_method). The harvested token-file
    # shape (token object) stays accepted for the login broker and API
    # compatibility. Domain/project tenant identity is never taken from
    # user-typed fields; allowlists need vendor attestation.
    token = payload.get("token")
    if isinstance(token, dict):
        access_token = _require_string(token, "access_token", label="Antigravity access token")
        refresh_token = token.get("refresh_token")
        expires_at = _parse_expiry_field(token.get("expiry"))
    else:
        access_token = _require_string(payload, "access_token", label="Antigravity access token")
        refresh_token = payload.get("refresh_token")
        expires_at = _parse_expiry_field(payload.get("expires_at", payload.get("expiry")))
    auth_method = payload.get("auth_method")
    tenant: dict[str, Any] = {}
    if isinstance(auth_method, str) and auth_method:
        tenant["auth_method"] = auth_method
    secret = {"access_token": access_token}
    if isinstance(refresh_token, str) and refresh_token:
        secret["refresh_token"] = refresh_token
    metadata = {
        "expires_at": expires_at,
        "status": "connected",
        _TENANT_METADATA_KEY: tenant,
    }
    return secret, metadata


def _parse_copilot(payload: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    token = _require_string(payload, "access_token", label="Copilot token")
    # Fine-grained PAT (paste fallback) or operator GitHub App user token
    # from the broker device flow. Classic/broad OAuth tokens (gho_…) are
    # general GitHub credentials, not Copilot-scoped: never accepted.
    if not token.startswith(("github_pat_", "ghu_")):
        raise HarnessLoginError(
            "Copilot connect accepts a fine-grained PAT (github_pat_…) with the "
            "Copilot Requests permission, or a GitHub App user token from the "
            "login flow; classic and broad OAuth tokens are not accepted"
        )
    secret = {"access_token": token}
    refresh_token = payload.get("refresh_token")
    if isinstance(refresh_token, str) and refresh_token:
        secret["refresh_token"] = refresh_token
    return secret, {
        "expires_at": _parse_expiry_field(payload.get("expires_at")),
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
                # A seat may be assigned by any of several organizations
                # (Copilot); any allowed one satisfies the allowlist.
                plural = tenant.get(f"{tenant_key}s")
                if isinstance(plural, list):
                    matches = any(item in allowed for item in plural if isinstance(item, str))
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
    if config.cli == "copilot" and tenant.get("plan_type") in {"individual", "pro"}:
        raise HarnessLoginError(
            "Copilot login is a personal plan; enterprise-only allowlist is configured"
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
            _reject_personal_plan(config, tenant)
            check_tenant_allowlist(config, tenant)
            metadata[_TENANT_METADATA_KEY] = tenant
    return secret, metadata


def _expiry_epoch(value: Any) -> float | None:
    """Normalize a pasted expiry to epoch seconds, or None if unparseable.

    Accepts whatever users actually copy out of credential files: epoch
    seconds, epoch milliseconds (Claude ``expiresAt``), epoch microseconds,
    ISO-8601 (agy ``expiry``, with/without ``Z``/offset), space-separated
    ``YYYY-MM-DD HH:MM:SS``, and RFC 2822 dates. Naive datetimes are
    treated as UTC. Numeric strings work too.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _epoch_number_to_seconds(float(value))
    if isinstance(value, str) and value.strip():
        text = value.strip().strip("\"'")
        try:
            return _epoch_number_to_seconds(float(text))
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
        except ValueError:
            try:
                parsed = parsedate_to_datetime(text)
            except (TypeError, ValueError):
                return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    return None


def _epoch_number_to_seconds(value: float) -> float:
    """Scale an epoch number (s/ms/us, by magnitude) to epoch seconds."""
    magnitude = abs(value)
    if magnitude >= 1e15:
        return value / 1_000_000
    if magnitude >= 1e12:
        return value / 1000
    return value


def _parse_expiry_field(value: Any) -> float | None:
    """Strict connect-payload expiry: absent is fine, garbage is an error."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    expires_at = _expiry_epoch(value)
    if expires_at is None:
        raise HarnessLoginError(
            "expires_at could not be parsed; paste epoch seconds, epoch "
            "milliseconds, an ISO-8601 timestamp, or YYYY-MM-DD HH:MM:SS"
        )
    return expires_at


def _is_expired(metadata: Mapping[str, Any], *, now: float | None = None) -> bool:
    expires_at = _expiry_epoch(metadata.get("expires_at"))
    return expires_at is not None and expires_at <= (time.time() if now is None else now)


def derive_harness_login_status(
    metadata: Mapping[str, Any],
    *,
    now: float | None = None,
    expiring_window_seconds: int = DEFAULT_EXPIRING_WINDOW_SECONDS,
) -> str:
    """Current status-machine state for a stored connection's metadata.

    Persisted terminal states (``revoked`` / ``needs_relogin``) win; an
    expired token reads ``needs_relogin`` even before anything persists
    it, and expiry within the window reads ``expiring``.
    """
    stored = metadata.get("status")
    if stored in (STATUS_REVOKED, STATUS_NEEDS_RELOGIN):
        return str(stored)
    expires_at = _expiry_epoch(metadata.get("expires_at"))
    if expires_at is None:
        return STATUS_CONNECTED
    current = time.time() if now is None else now
    if expires_at <= current:
        return STATUS_NEEDS_RELOGIN
    if expires_at <= current + expiring_window_seconds:
        return STATUS_EXPIRING
    return STATUS_CONNECTED


def _refresh_retryable(metadata: Mapping[str, Any]) -> bool:
    """Whether a refresh attempt may still be made for this connection."""
    stored = metadata.get("status")
    if stored == STATUS_REVOKED:
        return False
    if stored == STATUS_NEEDS_RELOGIN:
        return metadata.get("status_reason") == REASON_REFRESH_UNAVAILABLE
    return True


def _refresh_due(
    config: HarnessLoginConfig,
    metadata: Mapping[str, Any],
    *,
    now: float,
    within_seconds: int | None = None,
) -> bool:
    expires_at = _expiry_epoch(metadata.get("expires_at"))
    margin = config.refresh_margin_seconds if within_seconds is None else within_seconds
    return expires_at is not None and expires_at <= now + margin


async def _write_failure_status(
    config: HarnessLoginConfig,
    store: Any,
    user_id: str,
    lease: Any,
    metadata: Mapping[str, Any],
    *,
    status: str,
    reason: str,
) -> bool:
    updated = {**metadata, "status": status, "status_reason": reason}
    written = await asyncio.to_thread(
        store.write_refresh_metadata, user_id, lease=lease, metadata=updated
    )
    _logger.info(
        "harness login refresh failed closed: provider=%s user=%s status=%s reason=%s fenced=%s",
        config.cli,
        user_id,
        status,
        reason,
        not written,
    )
    return written


async def refresh_harness_login(
    user_id: str,
    *,
    config: HarnessLoginConfig,
    store: Any,
    now: float | None = None,
    due_within_seconds: int | None = None,
) -> str:
    """Refresh one connection under its DB lease; return an outcome word.

    Outcomes: ``refreshed``, ``not_due``, ``lease_held``, ``missing``,
    ``disabled``, ``unavailable``, ``needs_relogin``, ``revoked``,
    ``fenced``. The lease is acquired before the secret is re-read, so
    the refresher always sees the current stored chain, and every
    write-back is generation-fenced. Unknown-outcome failures persist
    ``needs_relogin`` and are never retried (the vendor may already have
    rotated the refresh token); only a certainly-not-attempted refresh
    (unavailable) stays retryable.
    """
    if not config.enabled():
        return "disabled"
    current = time.time() if now is None else now
    owner = uuid.uuid4().hex
    lease = await asyncio.to_thread(
        store.acquire_refresh_lease,
        user_id,
        owner=owner,
        ttl_seconds=config.refresh_lease_ttl_seconds,
        now=int(current),
    )
    if lease is None:
        return "lease_held"

    async def release() -> None:
        await asyncio.to_thread(store.release_refresh_lease, user_id, lease=lease)

    connection = await asyncio.to_thread(store.get, user_id, with_tokens=True)
    if connection is None or not connection.secret:
        await release()
        return "missing"
    metadata = dict(connection.metadata or {})
    secret = dict(connection.secret)
    if not _refresh_retryable(metadata):
        await release()
        return str(metadata.get("status") or STATUS_NEEDS_RELOGIN)
    if not _refresh_due(config, metadata, now=current, within_seconds=due_within_seconds):
        await release()
        return "not_due"
    expired = _is_expired(metadata, now=current)
    if not secret.get("refresh_token"):
        if expired:
            await _write_failure_status(
                config,
                store,
                user_id,
                lease,
                metadata,
                status=STATUS_NEEDS_RELOGIN,
                reason=REASON_NO_REFRESH_TOKEN,
            )
            return STATUS_NEEDS_RELOGIN
        await release()
        return "not_due"
    if config.refresher is None:
        if expired:
            await _write_failure_status(
                config,
                store,
                user_id,
                lease,
                metadata,
                status=STATUS_NEEDS_RELOGIN,
                reason=REASON_REFRESH_UNAVAILABLE,
            )
            return STATUS_NEEDS_RELOGIN
        await release()
        return "unavailable"

    try:
        result = await config.refresher(user_id, config.cli, secret)
    except HarnessLoginRefreshUnavailable:
        if expired:
            await _write_failure_status(
                config,
                store,
                user_id,
                lease,
                metadata,
                status=STATUS_NEEDS_RELOGIN,
                reason=REASON_REFRESH_UNAVAILABLE,
            )
            return STATUS_NEEDS_RELOGIN
        await release()
        return "unavailable"
    except HarnessLoginRefreshRejected as exc:
        status = STATUS_REVOKED if exc.revoked else STATUS_NEEDS_RELOGIN
        reason = REASON_REVOKED if exc.revoked else REASON_REFRESH_REJECTED
        await _write_failure_status(
            config, store, user_id, lease, metadata, status=status, reason=reason
        )
        return status
    except asyncio.CancelledError:
        # Rotation may have happened; persist fail-closed, then propagate.
        await asyncio.shield(
            _write_failure_status(
                config,
                store,
                user_id,
                lease,
                metadata,
                status=STATUS_NEEDS_RELOGIN,
                reason=REASON_REFRESH_UNKNOWN_OUTCOME,
            )
        )
        raise
    except Exception:
        _logger.warning(
            "harness login refresh outcome unknown: provider=%s user=%s",
            config.cli,
            user_id,
            exc_info=True,
        )
        await _write_failure_status(
            config,
            store,
            user_id,
            lease,
            metadata,
            status=STATUS_NEEDS_RELOGIN,
            reason=REASON_REFRESH_UNKNOWN_OUTCOME,
        )
        return STATUS_NEEDS_RELOGIN

    new_secret = result.secret if isinstance(result, HarnessLoginRefreshResult) else None
    if (
        not isinstance(new_secret, dict)
        or not isinstance(new_secret.get("access_token"), str)
        or not new_secret["access_token"]
    ):
        # A malformed result after a possible rotation is unknown-outcome.
        await _write_failure_status(
            config,
            store,
            user_id,
            lease,
            metadata,
            status=STATUS_NEEDS_RELOGIN,
            reason=REASON_REFRESH_UNKNOWN_OUTCOME,
        )
        return STATUS_NEEDS_RELOGIN

    new_metadata = {**metadata, **(result.metadata or {})}
    tenant = {
        **(metadata.get(_TENANT_METADATA_KEY) or {}),
        **((result.metadata or {}).get(_TENANT_METADATA_KEY) or {}),
    }
    new_metadata[_TENANT_METADATA_KEY] = tenant
    new_metadata["status"] = STATUS_CONNECTED
    new_metadata.pop("status_reason", None)
    if config.restricted:
        try:
            _reject_personal_plan(config, tenant)
            check_tenant_allowlist(config, tenant)
        except HarnessLoginError:
            attested = None
            if config.verifier is not None:
                try:
                    attested = await config.verifier(config.cli, new_secret)
                except Exception:  # noqa: BLE001 - verifier failure fails closed
                    attested = None
            if attested:
                tenant = {**tenant, **attested}
                new_metadata[_TENANT_METADATA_KEY] = tenant
                try:
                    _reject_personal_plan(config, tenant)
                    check_tenant_allowlist(config, tenant)
                except HarnessLoginError:
                    attested = None
                else:
                    attested = tenant
            if not attested:
                # Tenant/seat no longer allowed: do not store or vend.
                await _write_failure_status(
                    config,
                    store,
                    user_id,
                    lease,
                    metadata,
                    status=STATUS_REVOKED,
                    reason=REASON_ALLOWLIST,
                )
                return STATUS_REVOKED
    written = await asyncio.to_thread(
        store.write_refreshed, user_id, lease=lease, secret=new_secret, metadata=new_metadata
    )
    if not written:
        _logger.warning(
            "harness login refresh fenced out: provider=%s user=%s", config.cli, user_id
        )
        return "fenced"
    _logger.info("harness login refreshed: provider=%s user=%s", config.cli, user_id)
    return "refreshed"


def harness_login_sweep_due(
    config: HarnessLoginConfig, metadata: Mapping[str, Any], *, now: float
) -> bool:
    """Whether the background sweep should attempt this connection now."""
    if not _refresh_retryable(metadata):
        return False
    expires_at = _expiry_epoch(metadata.get("expires_at"))
    if expires_at is None or expires_at > now + config.expiring_window_seconds:
        return False
    if config.refresher is None:
        # Nothing to refresh with; only mark already-expired connections
        # once (stored needs_relogin is then skipped by the check above
        # only when non-retryable, so exclude the retryable marker here).
        return expires_at <= now and metadata.get("status") != STATUS_NEEDS_RELOGIN
    return True


async def sweep_harness_login_refreshes(
    pairs: Sequence[tuple[HarnessLoginConfig, Any]],
    *,
    now: float | None = None,
    batch_limit: int = 50,
) -> dict[str, int]:
    """One background sweep pass over expiring connections; outcome counts.

    Bounded: one metadata-only list per configured CLI per pass and at
    most ``batch_limit`` refresh attempts. The flag is re-checked before
    every attempt, so turning it off stops the pass. Runs in the current
    workspace scope; vend-time refresh covers other workspaces.
    """
    current = time.time() if now is None else now
    counts: dict[str, int] = {}
    attempts = 0
    for config, store in pairs:
        if not config.enabled() or attempts >= batch_limit:
            continue
        connections = await asyncio.to_thread(store.list_all)
        for connection in connections:
            if attempts >= batch_limit or not config.enabled():
                break
            if not harness_login_sweep_due(config, connection.metadata or {}, now=current):
                continue
            attempts += 1
            try:
                outcome = await refresh_harness_login(
                    connection.user_id,
                    config=config,
                    store=store,
                    now=current,
                    due_within_seconds=config.expiring_window_seconds,
                )
            except Exception:
                _logger.warning(
                    "harness login sweep refresh errored: provider=%s user=%s",
                    config.cli,
                    connection.user_id,
                    exc_info=True,
                )
                outcome = "error"
            counts[outcome] = counts.get(outcome, 0) + 1
    return counts


class HarnessLoginRefreshSweeper:
    """Flag-gated background sweep; no loop exists while the flag is off.

    ``ensure_started`` is called from natural triggers (server startup,
    vend/status activity): it starts the loop only when a config is
    enabled, and the loop exits at its next tick after the flag turns
    off, so a live toggle needs no restart and the off path adds no
    timers or queries.
    """

    def __init__(
        self,
        pairs: Sequence[tuple[HarnessLoginConfig, Any]],
        *,
        interval_seconds: float = 300.0,
        batch_limit: int = 50,
    ) -> None:
        self._pairs = list(pairs)
        self._interval_seconds = interval_seconds
        self._batch_limit = batch_limit
        self._task: asyncio.Task[None] | None = None

    def _any_enabled(self) -> bool:
        return any(config.enabled() for config, _store in self._pairs)

    def ensure_started(self) -> None:
        """Start the sweep loop if enabled and not already running."""
        if self._task is not None and not self._task.done():
            return
        if not self._pairs or not self._any_enabled():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = asyncio.create_task(self._loop(), name="harness-login-refresh-sweep")

    async def stop(self) -> None:
        """Cancel the sweep loop, if running."""
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def _loop(self) -> None:
        while self._any_enabled():
            await asyncio.sleep(self._interval_seconds)
            if not self._any_enabled():
                break
            try:
                await sweep_harness_login_refreshes(self._pairs, batch_limit=self._batch_limit)
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.warning("harness login refresh sweep failed", exc_info=True)


async def resolve_harness_login_credential(
    user_id: str, *, store: Any, client: Any
) -> dict[str, Any] | None:
    """Broker resolver: vend the owner's access token, never a refresh token.

    ``client`` is the :class:`HarnessLoginConfig`. Refreshes first when
    within the expiry margin (under the per-connection lease; another
    replica holding it means vend the still-valid token, or nothing when
    already expired). Returns ``None`` (``connected: false``) when
    disabled, not connected, undecryptable, expired with no successful
    refresh, in a terminal status, or the stored tenant no longer
    satisfies the allowlist.
    """
    config: HarnessLoginConfig | None = client
    if config is None or not config.enabled():
        return None
    if config.activity_hook is not None:
        config.activity_hook()
    connection = await asyncio.to_thread(store.get, user_id, with_tokens=True)
    if connection is None or not connection.secret:
        return None
    metadata = connection.metadata or {}
    now = time.time()
    if _refresh_retryable(metadata) and _refresh_due(config, metadata, now=now):
        # Skip lease churn when nothing can refresh a still-valid token.
        can_attempt = config.refresher is not None and bool(connection.secret.get("refresh_token"))
        if can_attempt or _is_expired(metadata, now=now):
            if not (config.refresher is None and metadata.get("status") == STATUS_NEEDS_RELOGIN):
                await refresh_harness_login(user_id, config=config, store=store, now=now)
                connection = await asyncio.to_thread(store.get, user_id, with_tokens=True)
                if connection is None or not connection.secret:
                    return None
                metadata = connection.metadata or {}
    if derive_harness_login_status(
        metadata, now=now, expiring_window_seconds=config.expiring_window_seconds
    ) in (STATUS_NEEDS_RELOGIN, STATUS_REVOKED):
        return None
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
    raw_providers: dict[str, Any] = {}
    for source in (host_config, config):
        if source:
            providers.update(load_providers(dict(source)))
            raw = source.get("providers")
            if isinstance(raw, Mapping):
                raw_providers.update(raw)
    configs = harness_login_configs_from_providers(providers)
    # Prefer the entries exactly as the operator wrote them (an explicit
    # ``default: false`` opt-out, say) over the reconstructed shape.
    for harness_config in configs.values():
        for name in harness_config.provider_entries:
            raw_entry = raw_providers.get(name)
            if isinstance(raw_entry, Mapping):
                harness_config.provider_entries[name] = copy.deepcopy(dict(raw_entry))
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
    from omnigent.server.harness_login_broker import build_broker_client
    from omnigent.server.harness_login_verifiers import make_tenant_verifier

    # Tenant verifiers attest identity for payloads that do not carry it
    # (paste/import under an allowlist); broker flows attest at harvest.
    verifier = make_tenant_verifier()
    broker = build_broker_client()
    flows = broker.available_flows() if broker is not None else {}
    for cli, config in configs.items():
        config.verifier = verifier
        if broker is not None:
            config.refresher = _broker_refresher(broker)
        if cli in flows:
            config.broker = broker
            config.broker_flow = flows[cli]
    return {
        cli: (
            config,
            HarnessLoginConnectionStore(storage_location, cipher, provider=cli),
        )
        for cli, config in configs.items()
    }


def _broker_refresher(broker: Any) -> HarnessLoginRefresher:
    """Adapt the login broker's CLI refresh to the refresher contract.

    The broker re-runs the official CLI in an isolated HOME and returns
    the harvested credential in connect-payload shape; parsing it here
    keeps secret/metadata extraction in one place. A broker failure is
    a definitive needs-relogin (never a partial credential).
    """
    from omnigent.server.harness_login_broker import BrokerError

    async def refresh(
        user_id: str, cli: str, secret: Mapping[str, Any]
    ) -> HarnessLoginRefreshResult:
        try:
            outcome = await broker.refresh(user_id=user_id, cli=cli, credential=secret)
        except BrokerError as exc:
            raise HarnessLoginRefreshRejected(str(exc)) from exc
        parser = _PARSERS.get(cli)
        credential = outcome.get("credential") if isinstance(outcome, Mapping) else None
        if parser is None or not isinstance(credential, Mapping):
            raise HarnessLoginRefreshRejected("broker returned no credential")
        new_secret, metadata = parser(credential)
        tenant = dict(metadata.get(_TENANT_METADATA_KEY) or {})
        attested = outcome.get("tenant")
        if isinstance(attested, Mapping):
            tenant.update(attested)
        metadata[_TENANT_METADATA_KEY] = tenant
        return HarnessLoginRefreshResult(secret=new_secret, metadata=metadata)

    return refresh


#: Model family each harness-login CLI serves; Copilot serves none.
_CLI_FAMILY: dict[str, str | None] = {
    "codex": "openai",
    "claude": "anthropic",
    "antigravity": "gemini",
    "copilot": None,
}

#: Operator lock list inside the deployment ``host_config`` (the verbatim
#: in-host ``config.yaml`` content), e.g.::
#:
#:     locked_provider_families: [anthropic]
#:     providers:
#:       litellm: {kind: gateway, default: [anthropic], ...}
#:
#: A locked family keeps the deployment provider as its default at launch
#: even when the session owner connected a harness login for it; the
#: owner's subscription entry is still rendered (explicitly selectable),
#: it just does not claim the default, and the host does not materialize
#: that login. The key is consumed by the render and stripped from the
#: config installed on the host.
LOCKED_PROVIDER_FAMILIES_KEY = "locked_provider_families"

_LOCKABLE_FAMILIES = frozenset({"anthropic", "openai", "gemini", "pi"})


def _locked_families(host_config: Mapping[str, Any]) -> frozenset[str]:
    """Parse the operator lock list; malformed means lock everything.

    Fail closed: a lock list the operator wrote but we cannot parse must
    not silently widen into "owner defaults win everywhere".
    """
    raw = host_config.get(LOCKED_PROVIDER_FAMILIES_KEY)
    if raw is None:
        return frozenset()
    if not isinstance(raw, (list, tuple)) or not all(
        isinstance(item, str) and item in _LOCKABLE_FAMILIES for item in raw
    ):
        _logger.warning(
            "malformed %s in host_config; locking all families", LOCKED_PROVIDER_FAMILIES_KEY
        )
        return _LOCKABLE_FAMILIES
    return frozenset(raw)


def _entry_default_families(entry: Mapping[str, Any]) -> list[str]:
    """Families an entry's ``default:`` claims, in config shape."""
    default = entry.get("default")
    if isinstance(default, str):
        return [default]
    if isinstance(default, (list, tuple)):
        return [item for item in default if isinstance(item, str)]
    if default is True:
        if entry.get("kind") == "subscription":
            family = _CLI_FAMILY.get(str(entry.get("cli")))
            return [family] if family else []
        return [name for name in ("anthropic", "openai", "gemini") if name in entry]
    return []


def _set_entry_default_families(entry: dict[str, Any], families: list[str]) -> None:
    if families:
        entry["default"] = families
    else:
        entry.pop("default", None)


def render_owner_host_config(
    deployment_host_config: Mapping[str, Any] | None,
    owner_providers: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Render one owner's host config over the deployment ``host_config``.

    Generic per-owner config reflection for any server-launched session
    (managed sandbox, shared host, remote runner): ``sandbox.host_config``
    is one deployment instance of the input. *owner_providers* are the
    subscription provider entries for harness logins the session owner has
    connected. Each merges over the deployment entry of the same name and
    claims its CLI's family default — a connected login is the owner's
    routing intent, so it beats the deployment gateway default — unless
    the operator locked that family
    (:data:`LOCKED_PROVIDER_FAMILIES_KEY`) or the entry explicitly opts
    out with ``default: false``. Copilot serves no family; its entry is
    rendered without claiming a default.

    :returns: The rendered config, or ``None`` when there is nothing to
        install (no deployment config and no owner providers), preserving
        legacy launchers' unset-``host_config`` behavior. Inputs are not
        mutated.
    """
    if not deployment_host_config and not owner_providers:
        return None
    rendered: dict[str, Any] = copy.deepcopy(dict(deployment_host_config or {}))
    locked = _locked_families(rendered)
    rendered.pop(LOCKED_PROVIDER_FAMILIES_KEY, None)
    providers = rendered.get("providers")
    if providers is not None and not isinstance(providers, dict):
        # A malformed deployment providers block is the operator's error
        # to see at host startup, not ours to silently replace.
        return rendered
    providers = dict(providers or {})
    rendered["providers"] = providers

    for name, owner_entry in owner_providers.items():
        entry = copy.deepcopy(dict(owner_entry))
        existing = providers.get(name)
        if isinstance(existing, dict):
            entry = {**copy.deepcopy(existing), **entry}
        providers[name] = entry
        family = _CLI_FAMILY.get(str(entry.get("cli")))
        if family is None or entry.get("default") is False:
            continue
        if family in locked:
            # Rendered and selectable, but the deployment default stands.
            _set_entry_default_families(
                entry, [item for item in _entry_default_families(entry) if item != family]
            )
            continue
        # Owner's connected login wins the family: strip the claim from
        # every other entry so exactly one default serves the family.
        for other_name, other in providers.items():
            if other_name == name or not isinstance(other, dict):
                continue
            claimed = _entry_default_families(other)
            if family in claimed:
                _set_entry_default_families(other, [item for item in claimed if item != family])
        claimed = _entry_default_families(entry)
        if family not in claimed:
            claimed.append(family)
        _set_entry_default_families(entry, claimed)
    if not providers:
        rendered.pop("providers", None)
    return rendered or None


def build_owner_host_config_renderer(
    harness_logins: Mapping[str, tuple[HarnessLoginConfig, Any]],
) -> Callable[[str, Mapping[str, Any] | None], dict[str, Any] | None]:
    """Build the blocking per-owner host-config renderer for launches.

    The returned ``render(owner, deployment_host_config)`` checks which
    harness logins *owner* has connected (and not expired) and renders
    their subscription entries over the deployment config via
    :func:`render_owner_host_config`. Blocking store reads: call from a
    worker thread. Inert while the feature flag is off — the deployment
    config passes through (minus the consumed lock key).
    """

    def render(
        owner: str, deployment_host_config: Mapping[str, Any] | None
    ) -> dict[str, Any] | None:
        owner_providers: dict[str, dict[str, Any]] = {}
        for config, store in harness_logins.values():
            if not config.enabled() or not config.provider_entries:
                continue
            try:
                connection = store.get(owner)
            except Exception:  # a store fault must not block a launch
                _logger.warning(
                    "harness login lookup failed for %s; rendering without it",
                    config.cli,
                    exc_info=True,
                )
                continue
            if connection is None or _is_expired(connection.metadata or {}):
                continue
            owner_providers.update(copy.deepcopy(config.provider_entries))
        return render_owner_host_config(deployment_host_config, owner_providers)

    return render
