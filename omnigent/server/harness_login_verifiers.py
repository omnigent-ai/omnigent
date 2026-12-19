"""Tenant verifiers for per-user harness logins.

Plug into the ``verifier`` seam of
:class:`~omnigent.server.harness_logins.HarnessLoginConfig`:
``(cli, secret) -> tenant dict | None``. The login broker also uses these
parsers to attest identity right after harvest. A verifier returns only
non-secret tenant identity (organization id, hosted domain, seat-assigning
org, account email); it never logs or returns token material. Any vendor
error, unexpected shape, or missing identity returns ``None`` so the
enterprise allowlist check fails closed.

Vendor-shape honesty (no enterprise accounts were available to verify
against live tenants; shapes below are documented or observed in this
repo, and every parser is tolerant of extra/missing fields):

- Claude: ``claude auth status --json`` (observed in
  ``omnigent/onboarding/harness_accounts.py``: ``loggedIn``, ``authMethod``,
  ``email``, ``organization``/``org``, ``subscriptionType``). The status
  payload may carry an organization *name* rather than the UUID an
  ``allowed_organization_ids`` allowlist names; only id-shaped fields
  (``organizationId``/``orgId``/nested ``id``/``uuid``) attest
  ``organization_id``. The paste/import path instead calls the OAuth
  profile endpoint the CLI itself uses
  (``GET https://api.anthropic.com/api/oauth/profile``); that shape
  (``account.email``, ``organization.uuid``) is community-observed, not
  vendor-documented, so failures fail closed.
- Antigravity: Google ``tokeninfo`` (documented: ``email``, ``hd``,
  ``scope``, ``expires_in``) plus ``loadCodeAssist`` on
  ``cloudcode-pa.googleapis.com`` (shape observed in Gemini CLI:
  ``cloudaicompanionProject``, ``currentTier.id``). ``hd`` is present only
  for Workspace accounts, which is exactly the enterprise signal.
- Copilot: ``GET https://api.github.com/copilot_internal/user`` is the
  undocumented endpoint editor integrations use; it reports
  ``copilot_plan`` and the seat-assigning organizations
  (``organization_login_list``). Shape may drift; when no organization is
  attested the allowlist check fails closed rather than guessing.
- Codex: tenant identity is already in the access-token JWT claims (see
  ``harness_logins._parse_codex``); the verifier only adds the email claim
  when present.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import httpx

from omnigent.server.harness_logins import _jwt_claims

_logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_S = 15.0

_CLAUDE_PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
_GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
_LOAD_CODE_ASSIST_URL = "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist"
_GITHUB_COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"
_GITHUB_USER_URL = "https://api.github.com/user"

#: Claude plans that are personal, mirroring the payload-level check.
_CLAUDE_PERSONAL_PLANS = frozenset({"free", "pro", "max"})


def _string(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _first_string(source: Mapping[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = _string(source.get(key))
        if value:
            return value
    return None


def parse_claude_auth_status(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Attest tenant identity from ``claude auth status --json`` output.

    Returns ``None`` when not logged in. ``organization``/``org`` may be a
    display name; it is recorded as ``organization_name`` and never
    mistaken for the organization id an allowlist checks.
    """
    if payload.get("loggedIn") is not True:
        return None
    nested = payload.get("account")
    source: Mapping[str, Any] = nested if isinstance(nested, dict) else payload
    tenant: dict[str, Any] = {}
    email = _first_string(source, ("email",)) or _first_string(payload, ("email",))
    if email:
        tenant["email"] = email
    organization_id = _first_string(
        source, ("organizationId", "organization_id", "orgId", "org_id")
    ) or _first_string(payload, ("organizationId", "organization_id", "orgId", "org_id"))
    organization = source.get("organization") or payload.get("organization")
    if isinstance(organization, dict):
        organization_id = organization_id or _first_string(organization, ("id", "uuid"))
        name = _first_string(organization, ("name",))
        if name:
            tenant["organization_name"] = name
    elif _string(organization):
        tenant["organization_name"] = _string(organization)
    if organization_id:
        tenant["organization_id"] = organization_id
    subscription = _first_string(source, ("subscriptionType", "plan")) or _first_string(
        payload, ("subscriptionType", "plan")
    )
    if subscription:
        tenant["subscription_type"] = subscription
    auth_method = _first_string(payload, ("authMethod", "auth_method"))
    if auth_method:
        tenant["auth_method"] = auth_method
    return tenant


def parse_claude_profile(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Attest tenant identity from the Claude OAuth profile response."""
    account = payload.get("account")
    organization = payload.get("organization")
    if not isinstance(account, dict) and not isinstance(organization, dict):
        return None
    tenant: dict[str, Any] = {}
    if isinstance(account, dict):
        email = _first_string(account, ("email", "email_address"))
        if email:
            tenant["email"] = email
    if isinstance(organization, dict):
        organization_id = _first_string(organization, ("uuid", "id"))
        if organization_id:
            tenant["organization_id"] = organization_id
        name = _first_string(organization, ("name",))
        if name:
            tenant["organization_name"] = name
        org_type = _first_string(organization, ("organization_type", "type"))
        if org_type:
            # e.g. "claude_enterprise" / "claude_team" vs personal orgs.
            tenant["subscription_type"] = org_type.removeprefix("claude_")
    return tenant or None


def parse_google_tokeninfo(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Attest identity from Google ``tokeninfo`` (``hd`` = Workspace domain)."""
    email = _first_string(payload, ("email",))
    if not email and not _string(payload.get("hd")):
        return None
    tenant: dict[str, Any] = {}
    if email:
        tenant["email"] = email
    domain = _first_string(payload, ("hd",))
    if domain:
        tenant["domain"] = domain.lower()
    elif email and "@" in email:
        # No hosted domain: a consumer account. Record the mail domain for
        # display but mark the method so allowlists still fail closed via
        # the missing ``domain`` check in ``check_tenant_allowlist`` — the
        # domain key is deliberately left unset here.
        tenant["auth_method"] = "consumer"
    return tenant


def parse_load_code_assist(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Extract project/tier from a ``loadCodeAssist`` response (tolerant)."""
    tenant: dict[str, Any] = {}
    project = payload.get("cloudaicompanionProject")
    if isinstance(project, dict):
        project = _first_string(project, ("id", "projectId", "name"))
    if _string(project):
        tenant["gcp_project"] = _string(project)
    tier = payload.get("currentTier")
    if isinstance(tier, dict):
        tier_id = _first_string(tier, ("id",))
        if tier_id:
            tenant["tier"] = tier_id
    return tenant


def parse_copilot_user(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Attest the seat-assigning org from ``copilot_internal/user``.

    ``organization`` (the allowlist key) is set only when exactly the
    seat-assigning organizations are reported; with several, the first is
    recorded and the full list kept in ``organizations`` so the route
    layer can accept any allowed seat org. Personal plans
    (``individual``/``pro``) attest no organization.
    """
    tenant: dict[str, Any] = {}
    plan = _first_string(payload, ("copilot_plan", "plan"))
    if plan:
        tenant["plan_type"] = plan
    organizations: list[str] = []
    for key in ("organization_login_list", "organization_list", "organizations"):
        raw = payload.get(key)
        if isinstance(raw, list):
            for item in raw:
                login = _string(item)
                if login is None and isinstance(item, dict):
                    login = _first_string(item, ("login", "name"))
                if login and login not in organizations:
                    organizations.append(login)
    if organizations:
        tenant["organization"] = organizations[0]
        tenant["organizations"] = organizations
    return tenant or None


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
            if cli == "claude":
                return await self._verify_claude(access_token)
            if cli == "antigravity":
                return await self._verify_antigravity(access_token)
            if cli == "copilot":
                return await self._verify_copilot(access_token)
        except Exception:  # noqa: BLE001 — verification failure must fail closed, not 500
            _logger.warning("harness login tenant verification failed: provider=%s", cli)
            return None
        return None

    async def _verify_claude(self, access_token: str) -> dict[str, Any] | None:
        async with self._client() as client:
            response = await client.get(
                _CLAUDE_PROFILE_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "anthropic-beta": "oauth-2025-04-20",
                },
            )
        if response.status_code != 200:
            return None
        payload = response.json()
        return parse_claude_profile(payload) if isinstance(payload, dict) else None

    async def _verify_antigravity(self, access_token: str) -> dict[str, Any] | None:
        async with self._client() as client:
            tokeninfo = await client.get(
                _GOOGLE_TOKENINFO_URL, params={"access_token": access_token}
            )
            if tokeninfo.status_code != 200:
                return None
            payload = tokeninfo.json()
            tenant = parse_google_tokeninfo(payload) if isinstance(payload, dict) else None
            if tenant is None:
                return None
            # Project/tier are best-effort: a domain allowlist can pass on
            # tokeninfo alone, a project allowlist fails closed without it.
            try:
                assist = await client.post(
                    _LOAD_CODE_ASSIST_URL,
                    headers={"Authorization": f"Bearer {access_token}"},
                    json={"metadata": {"ideType": "ANTIGRAVITY"}},
                )
                if assist.status_code == 200 and isinstance(assist.json(), dict):
                    tenant.update(parse_load_code_assist(assist.json()))
            except Exception:  # noqa: BLE001 — best-effort enrichment only
                _logger.warning("loadCodeAssist lookup failed during agy verification")
            return tenant

    async def _verify_copilot(self, access_token: str) -> dict[str, Any] | None:
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
        }
        async with self._client() as client:
            response = await client.get(_GITHUB_COPILOT_USER_URL, headers=headers)
            if response.status_code != 200:
                return None
            payload = response.json()
            tenant = parse_copilot_user(payload) if isinstance(payload, dict) else None
            if tenant is None:
                return None
            user = await client.get(_GITHUB_USER_URL, headers=headers)
            if user.status_code == 200 and isinstance(user.json(), dict):
                login = _first_string(user.json(), ("login",))
                email = _first_string(user.json(), ("email",))
                if login:
                    tenant["login"] = login
                if email:
                    tenant["email"] = email
            return tenant


def make_tenant_verifier(
    *, transport: httpx.AsyncBaseTransport | None = None
) -> Callable[[str, Mapping[str, Any]], Awaitable[dict[str, Any] | None]]:
    """Build the verifier callable ``HarnessLoginConfig.verifier`` expects."""
    return HarnessTenantVerifier(transport=transport)
