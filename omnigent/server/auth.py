"""User identity extraction from incoming requests.

Provides a pluggable :class:`AuthProvider` ABC and a
:class:`UnifiedAuthProvider` that supports three identity sources,
selected via the ``OMNIGENT_AUTH_PROVIDER`` env var:

- ``"header"`` (default): reads the ``X-Forwarded-Email`` header
  from a trusted upstream proxy (override the header name with
  ``OMNIGENT_AUTH_HEADER``, e.g.
  ``Cf-Access-Authenticated-User-Email`` for Cloudflare Access).
  Requests without the header are rejected (401) unless the server
  was explicitly started as a single-user local runtime
  (``OMNIGENT_LOCAL_SINGLE_USER=1``), in which case they fall back
  to the reserved ``"local"`` user.
- ``"oidc"``: reads the ``__Host-ap_session`` signed cookie minted
  after a full OIDC authorization-code+PKCE login flow.
- ``"accounts"``: same signed cookie machinery as OIDC, but minted
  by the built-in username+password ``/auth/login`` endpoint. The
  ``accounts`` provider is the OSS-CUJ-v2 default — first-user-is-admin
  with invite-only signup; see ``designs/oss-cuj/04-implementation-plan.md``.

Cookie validation is identical across OIDC and accounts modes —
both share :class:`AccountsConfig`/:class:`OIDCConfig`-shaped cookie
parameters. The provider is instantiated once at server startup
and closed over by route factories — no per-request import cost.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from starlette.requests import HTTPConnection

logger = logging.getLogger(__name__)

# Opt-in multi-user switch.
_AUTH_ENABLED_ENV = "OMNIGENT_AUTH_ENABLED"

RESERVED_USER_LOCAL = "local"
RESERVED_USER_PUBLIC = "__public__"
_RESERVED_USERS = frozenset({RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC})
_TRUTHY_STRINGS = ("1", "true", "yes")

ADMIN_VIEW_COOKIE = "omnigent_admin_view"
_admin_view_enabled: ContextVar[bool] = ContextVar("admin_view_enabled", default=True)


def effective_admin(eligible: bool) -> bool:
    """Apply the browser view without changing the account's admin role."""
    return eligible and _admin_view_enabled.get()


class AdminViewMiddleware:
    """Apply the browser preference to HTTP requests and WebSocket connections."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        token = _admin_view_enabled.set(
            HTTPConnection(scope).cookies.get(ADMIN_VIEW_COOKIE) != "off"
        )
        try:
            await self._app(scope, receive, send)
        finally:
            _admin_view_enabled.reset(token)


# Path prefixes a restricted (device-grant or machine client-credential)
# access token may reach.
# Fail-closed allowlist: a token carrying a ``scope`` claim is rejected on
# any path not covered here, so it can never touch admin / user-management
# endpoints (``/auth/users``, ``/auth/invite``, ``/auth/setup`` …) even if
# its underlying identity is an admin. Restricted clients only need these.
# First-party login-grant tokens carry no ``scope`` and are NOT restricted
# here — they renew the session JWT and keep its authority (see
# ``_check_cookie`` and ``routes/device_auth.LOGIN_GRANT_CLIENT_ID``).
#
# The allowlist confines the PATH, not the privilege LEVEL within one: the
# ``is_admin`` → ``LEVEL_OWNER`` override inside /v1/sessions keys off the
# token's identity, so an admin subject reaches every tenant's sessions
# there. For a device grant that is delegation working as intended — the
# subject is the human who approved consent. The machine client-credential
# grant delegates no human, so it additionally requires its configured
# subject to be a non-admin principal; see routes/client_credentials.py.
_DELEGATED_ALLOWED_PREFIXES = (
    "/health",
    "/v1/agents",
    "/v1/hosts",
    "/v1/sessions",
    "/v1/mcp",
    "/v1/skills",
    "/v1/runners",
    # Agents save and load their owner's workflows through these routes.
    "/v1/workflows",
    "/oauth/token",
    "/oauth/revoke",
)


def delegated_path_allowed(path: str) -> bool:
    """Return True if a delegated access token may access *path*.

    Fail-closed: matches against :data:`_DELEGATED_ALLOWED_PREFIXES` and
    rejects everything else. Exact match or a ``prefix/…`` sub-path
    counts, so ``/v1/hosts`` and ``/v1/hosts/h1/runners`` pass but
    ``/v1/hostsX`` does not.
    """
    for prefix in _DELEGATED_ALLOWED_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


# Explicit single-user marker. Set by the managed local-server spawn
# paths (`omnigent run` in chat.py, the daemon's
# host/local_server.py) and by the canonical bare loopback
# `omnigent server` (cli.py) — never by deployed multi-user servers.
# Gates the header-mode "local" fallback (see
# :meth:`UnifiedAuthProvider._check_header`) and host_id re-owning in
# routes/host_tunnel.py.
_LOCAL_SINGLE_USER_ENV = "OMNIGENT_LOCAL_SINGLE_USER"

# Name of the trusted identity header read in header-auth mode.
# Overridable so deploys behind a proxy that uses a different header
# name (e.g. Cloudflare Access' ``Cf-Access-Authenticated-User-Email``)
# work without an extra proxy transform. Defaults to the oauth2-proxy /
# Databricks Apps convention. See :func:`resolve_auth_header`.
_AUTH_HEADER_ENV = "OMNIGENT_AUTH_HEADER"
_DEFAULT_AUTH_HEADER = "X-Forwarded-Email"

# Optional prefix stripped from the identity header value in header-auth
# mode. Some trusted proxies namespace the identity they inject — most
# notably Google IAP, whose ``X-Goog-Authenticated-User-Email`` carries an
# ``accounts.google.com:`` prefix (value
# ``accounts.google.com:user@example.com``). Stripping it yields the bare
# email used everywhere else. Unset (the default) strips nothing. See
# :func:`resolve_auth_header_strip_prefix`.
_AUTH_HEADER_STRIP_PREFIX_ENV = "OMNIGENT_AUTH_HEADER_STRIP_PREFIX"

LEVEL_READ = 1
LEVEL_EDIT = 2
LEVEL_MANAGE = 3
LEVEL_OWNER = 4


class SharingMode(str, Enum):
    """Server policy for creating new session permission grants.

    - ``ON``: grants at any level (read/edit/manage) plus workspace/public read.
    - ``READ_ONLY``: grants are capped at read (view) — edit/manage grants are
      rejected; workspace/public read still allowed.
    - ``RESTRICTED_READ_ONLY``: like ``READ_ONLY`` (grants capped at read), but
      sessions whose working directory is a user home directory or the
      filesystem root (see :func:`workspace_sharing_blocked`) cannot be shared
      at all — not even read — because that cwd exposes an entire home/filesystem.
    - ``OFF``: no new grants at all.

    Value is the lowercase name so ``GET /v1/info`` and the
    ``OMNIGENT_SHARING_MODE`` env var round-trip it directly. Defaults to ``ON``.
    """

    OFF = "off"
    READ_ONLY = "read_only"
    RESTRICTED_READ_ONLY = "restricted_read_only"
    ON = "on"

    @classmethod
    def coerce(cls, value: object) -> SharingMode:
        """Map a ``SharingMode``/str/``None`` to a mode, failing open to ``ON``
        for anything unset or unrecognized (env-var parse + callable boundary)."""
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                return cls.ON
        return cls.ON


# Directories whose *direct children* are user home directories, across the
# Unix / macOS / container layouts a runner might use: ``/home`` (Linux),
# ``/Users`` (macOS), and ``/var/home`` (ostree — Silverblue/CoreOS/Flatcar,
# where ``/home`` symlinks here). Matched by path *shape*, never by resolving
# ``~``: the runner and its home may live on a different host than this server
# process, so the local process's home is not a reliable signal. Deliberately
# excludes project-workspace roots (``/workspace``, ``/workspaces/<repo>``) —
# those hold a single checkout, not a whole home, and stay shareable.
_HOME_PARENT_DIRS = ("/home", "/Users", "/var/home")
# Absolute paths that are themselves a home or the filesystem root.
_BLOCKED_WORKSPACE_ROOTS = ("/", "/root")


def workspace_sharing_blocked(workspace: str | None) -> bool:
    """True when a session's working directory is too broad to share under
    :attr:`SharingMode.RESTRICTED_READ_ONLY` — the filesystem root or a user
    home directory, whose whole contents a grant would expose.

    Recognizes the filesystem root (``/``), root's home (``/root``), and any
    direct child of a common home parent (see :data:`_HOME_PARENT_DIRS` — e.g.
    ``/home/alice``, ``/Users/bob``, ``/var/home/carol``). A subdirectory of a
    home (``/home/alice/proj``) is shareable, as is a ``None``/empty workspace
    (no recorded cwd).

    Pattern-based on purpose: the runner (and thus the home the session lives
    in) may be on a different host than this server process, so only the path
    shape is reliable — resolving the local ``~`` would test the wrong host.
    """
    if not workspace:
        return False
    path = os.path.normpath(workspace)
    if path in _BLOCKED_WORKSPACE_ROOTS:
        return True
    parent, _, leaf = path.rpartition("/")
    return bool(leaf) and parent in _HOME_PARENT_DIRS


def env_var_is_truthy(name: str, *, default: bool = False) -> bool:
    """Parse a boolean-style environment variable.

    Truthy values match the existing harness env-var convention:
    ``"1"``, ``"true"``, and ``"yes"`` are true
    case-insensitively. Unset or empty values return ``default``;
    every other value is false.

    :param name: Environment variable name.
    :param default: Value to return when the variable is unset or
        empty.
    :returns: Parsed boolean value.
    """
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in _TRUTHY_STRINGS


def local_single_user_enabled() -> bool:
    """Whether this server is an explicit single-user local runtime.

    Reads ``OMNIGENT_LOCAL_SINGLE_USER``, the marker the managed
    local spawn paths set when starting THE user's own loopback
    server. Deployed multi-user servers never set it, so everything
    it gates (header-mode ``"local"`` fallback, host_id re-owning)
    stays fail-closed there.

    :returns: ``True`` when the single-user marker is set and truthy.
    """
    return env_var_is_truthy(_LOCAL_SINGLE_USER_ENV)


def canonical_owner(user_id: str | None) -> str | None:
    """The owner a project's rows are kept under: its owner, or the local
    user on a single-user server.

    Creation and deletion both need the same person, and an owner-less
    (local-server) project keeps its rows under the reserved local user,
    never under nobody.

    :param user_id: The project's owner, or ``None`` when it has none.
    :returns: The owner to write and to look up rows by.
    """
    if user_id is None and local_single_user_enabled():
        return RESERVED_USER_LOCAL
    return user_id


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def bind_host_is_loopback(host: str) -> bool:
    """Whether *host* only accepts connections from this machine.

    A wildcard (``0.0.0.0`` / ``::``) is not loopback — it accepts traffic
    from every reachable interface. Unparseable values (an unresolved
    hostname) count as non-loopback, so a warning gated on this errs
    toward "reachable".

    :param host: Bind host, e.g. ``"127.0.0.1"``, ``"0.0.0.0"``.
    :returns: ``True`` when the bind is loopback-only.
    """
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def warn_if_single_user_exposed(host: str) -> str | None:
    """Return a warning when a single-user server is network-reachable.

    Header mode with the single-user marker serves every unauthenticated
    request as :data:`RESERVED_USER_LOCAL` — the intended posture on
    loopback, but on a reachable interface it hands that identity to
    anyone who can connect. Accounts/oidc route identity through the
    cookie path, so they are not exposed and stay silent.

    Callers own how the text surfaces: Click's stderr for the CLI, a
    logger for container entrypoints where stderr is buried.

    :param host: The resolved bind host, e.g. ``"0.0.0.0"``.
    :returns: The multi-line warning, or ``None`` when not exposed.
    """
    if bind_host_is_loopback(host):
        return None
    if not local_single_user_enabled() or resolve_auth_source() != "header":
        return None
    return (
        f"SECURITY: {_LOCAL_SINGLE_USER_ENV} is set and the server is bound to "
        f"the non-local interface {host}.\n"
        f'    This server will serve UNAUTHENTICATED requests as the "'
        f'{RESERVED_USER_LOCAL}" user to anyone who can reach this address.\n'
        "    Only do this on a trusted private network.\n"
        f"    Unset {_LOCAL_SINGLE_USER_ENV} to require login instead."
    )


def resolve_auth_header() -> str:
    """Resolve the trusted identity header name for header-auth mode.

    Reads ``OMNIGENT_AUTH_HEADER`` and falls back to
    :data:`_DEFAULT_AUTH_HEADER` (``X-Forwarded-Email``) when unset or
    empty. Header names are case-insensitive per RFC 7230, so the value
    is used as-is — Starlette's ``request.headers`` lookup is itself
    case-insensitive.

    The override exists so a deploy behind a proxy that authenticates
    with a differently-named header can point the server at it directly,
    e.g. ``OMNIGENT_AUTH_HEADER=Cf-Access-Authenticated-User-Email`` for
    Cloudflare Access, instead of standing up an extra hop to rename the
    header to ``X-Forwarded-Email``.

    :returns: The header name to read identity from in header mode.
    """
    raw = os.environ.get(_AUTH_HEADER_ENV, "").strip()
    return raw or _DEFAULT_AUTH_HEADER


def resolve_auth_header_strip_prefix() -> str:
    """Resolve the prefix stripped from the identity header value.

    Reads ``OMNIGENT_AUTH_HEADER_STRIP_PREFIX`` and returns it
    (surrounding whitespace trimmed), or ``""`` when unset or empty —
    the default, meaning the header value is used as-is.

    The motivating case is Google IAP: point
    ``OMNIGENT_AUTH_HEADER=X-Goog-Authenticated-User-Email`` at IAP's
    identity header and set
    ``OMNIGENT_AUTH_HEADER_STRIP_PREFIX=accounts.google.com:`` so the
    namespaced value ``accounts.google.com:user@example.com`` resolves to
    the bare ``user@example.com``. Kept generic rather than IAP-specific
    so any proxy that namespaces its identity header is supported.

    :returns: The prefix to strip, or ``""`` to strip nothing.
    """
    return os.environ.get(_AUTH_HEADER_STRIP_PREFIX_ENV, "").strip()


def _auth_enabled() -> bool:
    """Whether multi-user auth is opted in via the enable switch.

    Reads ``OMNIGENT_AUTH_ENABLED``. The explicit-falsy kill-switch
    semantics mean ``OMNIGENT_AUTH_ENABLED=0`` disables auth even
    though the var is "set", which is how the Docker entrypoint lets an
    operator opt back out of the default-on accounts mode.

    :returns: ``True`` when multi-user auth should be enabled.
    """
    if os.environ.get(_AUTH_ENABLED_ENV, "").strip():
        return env_var_is_truthy(_AUTH_ENABLED_ENV, default=False)
    return False


def resolve_auth_source() -> str:
    """
    Resolve the server's auth provider source from the environment.

    Single source of truth for the auth-mode decision so every spawn
    path (``create_auth_provider`` here, the daemon-owned local server in
    ``host/local_server.py``, and the per-command server in ``chat.py``)
    agrees on which mode a server boots in. The rules mirror
    :func:`create_auth_provider`:

    - An explicit ``OMNIGENT_AUTH_PROVIDER`` (case-insensitive) always
      wins, e.g. ``"header"`` / ``"oidc"`` / ``"accounts"``. This is the
      low-level escape hatch.
    - Otherwise ``header`` is the default, unless the opt-in switch
      ``OMNIGENT_AUTH_ENABLED`` is truthy (see :func:`_auth_enabled`).
      When enabled, the mode depends on whether OIDC config was
      supplied:

      - ``OMNIGENT_OIDC_ISSUER`` is set → ``"oidc"`` (the operator
        brought their own IdP). The issuer is the canonical, always-
        required OIDC identifier; :func:`OIDCConfig.from_env` then fails
        loud if the rest of the OIDC config is missing.
      - otherwise → ``"accounts"`` (the built-in username+password
        login flow).

    :returns: The resolved source string, e.g. ``"accounts"``,
        ``"header"``, or ``"oidc"`` (or any explicit lower-cased value of
        ``OMNIGENT_AUTH_PROVIDER``). The caller is responsible for
        rejecting unknown values.
    """
    raw_source = os.environ.get("OMNIGENT_AUTH_PROVIDER")
    if raw_source and raw_source.strip():
        return raw_source.strip().lower()
    # Opt-in multi-user — see create_auth_provider's docstring.
    if _auth_enabled():
        # An operator-supplied OIDC issuer selects the native
        # authorization-code flow; otherwise the built-in accounts flow.
        if os.environ.get("OMNIGENT_OIDC_ISSUER", "").strip():
            return "oidc"
        return "accounts"
    return "header"


class AuthProvider(ABC):
    """Extract a user ID from an incoming request.

    Implementations must return a user ID string or ``None``.
    When ``None`` is returned, the route helpers respond with 401.
    """

    @abstractmethod
    def get_user_id(self, request: HTTPConnection) -> str | None:
        """Return the authenticated user ID, or ``None``."""
        ...

    def mint_runner_token(self, user_id: str, ttl_seconds: int) -> str | None:  # noqa: ARG002
        """
        Mint a short-lived bearer a managed-sandbox runner presents as *user_id*.

        A managed runner runs in a sandbox with no logged-in user
        credential of its own, so the server mints one for its HTTP
        callbacks when auth is enabled (see the
        ``POST /v1/runners/{id}/token`` endpoint). Default: ``None`` — no
        minting (single-user / no-auth, or a provider whose identity is
        asserted externally and can't be minted server-side, e.g.
        header/proxy auth). The runner then authenticates with its tunnel
        binding token alone.

        :param user_id: The session owner the runner acts as, e.g.
            ``"alice@example.com"``.
        :param ttl_seconds: Token lifetime in seconds.
        :returns: A bearer token string, or ``None`` when this provider
            cannot mint one.
        """
        return None


_CONNECTION_IDENTITY_KEY = "omnigent.account_identity"
# Shown when logout could not be recorded in the shared store. The session is
# left fully intact, so signing out again can succeed once the store recovers.
LOGOUT_NOT_RECORDED_MESSAGE = (
    "Sign-out failed: the server could not record it, so you are still signed in. "
    "Try again in a moment."
)
# Scope key holding the claims of a session cookie that is due for renewal;
# set by ``_check_cookie`` and consumed by :class:`SessionRenewalMiddleware`.
_SESSION_RENEWAL_KEY = "omnigent.session_renewal"
# Sent by the web UI on every API request: whole seconds since the user last
# interacted with the tab. Only requests carrying it can renew a session, so
# background polling never extends one past the last interaction plus the idle
# window. The value is client-reported: code holding the cookie could fake it,
# as it could already keep a session alive by making requests. It guards an
# unattended screen, not a compromised device; the absolute lifetime caps both.
ACTIVITY_AGE_HEADER = "x-omnigent-activity-age"
# Larger ages are rejected, not clamped: clamping would turn a longer idle
# period into a shorter one and could renew under a very long idle limit.
_MAX_ACTIVITY_AGE_SECONDS = 400 * 24 * 3600


def _activity_age_seconds(request: HTTPConnection) -> int | None:
    """Parse the activity-age header: an integer in ``[0, cap]``, else ``None``."""
    raw = request.headers.get(ACTIVITY_AGE_HEADER)
    if raw is None:
        return None
    raw = raw.strip()
    if not raw or len(raw) > 12 or not raw.isascii() or not raw.isdigit():
        return None
    age = int(raw)
    return age if age <= _MAX_ACTIVITY_AGE_SECONDS else None


@dataclass(frozen=True)
class _RenewalOffer:
    """A session cookie due for renewal and when its user was last active."""

    payload: dict[str, Any]
    last_activity: int


@dataclass(frozen=True)
class _ConnectionIdentity:
    provider: AuthProvider
    workspace_id: int
    user_id: str | None
    generation: str | None


class UnifiedAuthProvider(AuthProvider):
    """Unified authentication provider that supports header-based,
    OIDC, and accounts cookie-based identity extraction.

    Exactly one source is active per deployment, selected by
    ``OMNIGENT_AUTH_PROVIDER``. OIDC and accounts modes share
    the same cookie machinery — the difference is only in how the
    cookie was minted (OIDC IdP callback vs ``/auth/login``).

    :param source: The active identity source: ``"header"``,
        ``"oidc"``, or ``"accounts"``.
    :param oidc_config: OIDC configuration. Required when
        ``source`` is ``"oidc"``, ``None`` otherwise.
    :param accounts_config: Accounts configuration. Required when
        ``source`` is ``"accounts"``, ``None`` otherwise.
    :param local_single_user: When ``True``, header mode falls back
        to the reserved ``"local"`` identity for requests without
        the identity header — the explicit single-user posture of
        the user's own loopback server. When ``False``, such
        requests are rejected (``None`` → 401, fail closed).
        ``None`` (the default) resolves from
        ``OMNIGENT_LOCAL_SINGLE_USER`` at construction (see
        :func:`local_single_user_enabled`). Only consulted in
        header mode. Tests pass an explicit bool.
    :param header_name: The trusted identity header read in header
        mode. ``None`` (the default) resolves from
        ``OMNIGENT_AUTH_HEADER`` at construction, falling back to
        ``X-Forwarded-Email`` (see :func:`resolve_auth_header`).
        Only consulted in header mode. Tests pass an explicit name.
    :param header_strip_prefix: A prefix stripped from the identity
        header value in header mode — e.g. ``accounts.google.com:`` so
        Google IAP's ``accounts.google.com:user@example.com`` resolves
        to the bare email. ``None`` (the default) resolves from
        ``OMNIGENT_AUTH_HEADER_STRIP_PREFIX`` at construction, falling
        back to ``""`` (strip nothing; see
        :func:`resolve_auth_header_strip_prefix`). Only consulted in
        header mode. Tests pass an explicit prefix.
    """

    def __init__(
        self,
        source: str,
        oidc_config: OIDCConfig | None = None,
        accounts_config: AccountsConfig | None = None,
        local_single_user: bool | None = None,
        header_name: str | None = None,
        header_strip_prefix: str | None = None,
    ) -> None:
        self._source = source
        self._oidc_config = oidc_config
        self._accounts_config = accounts_config
        self._local_single_user = (
            local_single_user if local_single_user is not None else local_single_user_enabled()
        )
        self._header_name = header_name if header_name is not None else resolve_auth_header()
        self._header_strip_prefix = (
            header_strip_prefix
            if header_strip_prefix is not None
            else resolve_auth_header_strip_prefix()
        )
        # Token digest -> (user id, monotonic deadline no later than ``exp``,
        # decoded claims). Claims let a cache hit still apply the logout and
        # absolute-lifetime checks and offer renewal.
        self._cookie_cache: dict[str, tuple[str, float, dict[str, Any]]] = {}
        # Browser-session ids (``sid``) ended by logout in this process -> the
        # wall-clock time after which no token of that session can be valid.
        # A local fast path; the shared store below is authoritative.
        self._ended_sessions: dict[str, float] = {}
        # Set by create_app: durable, cross-replica record of ended sessions.
        self._session_revocations: BrowserSessionRevocationStore | None = None
        # Set by create_app when a device-grant store is wired. Returns
        # True if a grant_id has been revoked (or is unknown → fail
        # closed). Consulted only for delegated tokens (those carrying a
        # ``grant_id`` claim); left None disables the check.
        self._grant_revoked: Callable[[str], bool] | None = None
        # Accounts JWTs validate generation and revocation on every request.
        # OIDC and machine principals retain their independent lifecycle.
        self._account_check: Callable[[str, str], bool] | None = None

    def set_grant_revocation_check(self, check: Callable[[str], bool]) -> None:
        """Wire the device-grant revocation lookup.

        :param check: Callable mapping a ``grant_id`` to True when the
            grant is revoked or unknown (fail closed).
        """
        self._grant_revoked = check

    def set_session_revocation_store(self, store: BrowserSessionRevocationStore) -> None:
        """Wire the shared store that records browser sessions ended by logout.

        Sliding renewal is enabled only once this is wired: without a
        durable, cross-replica record, a logged-out cookie copy could be
        renewed on another replica or after a restart. Unwired, cookies
        keep their fixed login-time expiry.
        """
        self._session_revocations = store

    @property
    def renews_browser_sessions(self) -> bool:
        """Whether session cookies slide forward (see :meth:`set_session_revocation_store`)."""
        return self._source in ("accounts", "oidc") and self._session_revocations is not None

    def set_account_check(self, check: Callable[[str, str], bool]) -> None:
        """Wire uncached generation/revocation validation in accounts mode."""
        self._account_check = check

    def accepts_account_generation(self, user_id: str, generation: str | None) -> bool:
        return self._account_check is None or (
            isinstance(generation, str) and self._account_check(user_id, generation)
        )

    def revoke_user_sessions(self, user_id: str) -> None:
        """Drop this process's cached identity for every token of *user_id*.

        Accounts tokens already validate revocation on every request. This
        also clears any entries cached before account validation was wired.

        :param user_id: The deleted account, e.g. ``"alice"``.
        """
        stale = [
            key
            for key, (cached_user, _, _) in list(self._cookie_cache.items())
            if cached_user == user_id
        ]
        for key in stale:
            del self._cookie_cache[key]

    @property
    def login_url(self) -> str | None:
        """Where the frontend should redirect on 401.

        - ``"oidc"`` → ``"/auth/login"`` (server-side GET that
          builds the PKCE state cookie and redirects to the IdP's
          authorize endpoint).
        - ``"accounts"`` → ``"/login"`` (SPA route — the React
          ``LoginPage`` renders a username + password form and
          POSTs to ``/auth/login``). Distinct from OIDC because
          accounts mode has no IdP handoff; the form lives in the
          browser.
        - ``"header"`` → ``None`` (no login page; missing identity
          is the proxy's responsibility).
        """
        if self._source == "oidc":
            return "/auth/login"
        if self._source == "accounts":
            return "/login"
        return None

    @property
    def session_cookie_name(self) -> str | None:
        """The session cookie this server sets, or ``None`` without one.

        ``__Host-ap_session`` on HTTPS and ``ap_session`` on plain HTTP,
        for the ``oidc`` and ``accounts`` sources; header mode has none.
        """
        if self._source == "oidc" and self._oidc_config is not None:
            return self._oidc_config.session_cookie_name
        if self._source == "accounts" and self._accounts_config is not None:
            return self._accounts_config.session_cookie_name
        return None

    def get_user_id(self, request: HTTPConnection) -> str | None:
        """Extract user identity from the active source.

        - ``"header"``: Read the configured identity header
          (default ``X-Forwarded-Email``; see
          :func:`resolve_auth_header`).
        - ``"oidc"`` / ``"accounts"``: Read ``__Host-ap_session``
          cookie, validate HS256 signature and expiry, return
          ``sub`` claim.

        :param request: The incoming HTTP request or WebSocket
            handshake (both are ``HTTPConnection``).
        :returns: Authenticated user ID, or ``None`` (→ 401).
        """
        from omnigent.db.account_authority import bind_account_authority, clear_account_authority
        from omnigent.db.db_models import current_workspace_id

        clear_account_authority()
        identity = request.scope.get(_CONNECTION_IDENTITY_KEY)
        if (
            isinstance(identity, _ConnectionIdentity)
            and identity.provider is self
            and identity.workspace_id == current_workspace_id()
        ):
            if identity.user_id is not None and identity.generation is not None:
                bind_account_authority(identity.user_id, identity.generation)
            return identity.user_id
        if self._source in ("oidc", "accounts"):
            return self._check_cookie(request)
        return self._check_header(request)

    def mint_runner_token(self, user_id: str, ttl_seconds: int) -> str | None:
        """
        Mint a short-lived owner JWT for a managed-sandbox runner.

        Accounts / OIDC modes sign a session JWT in the same HS256 format
        :meth:`_check_cookie` validates, so the runner can present it as
        ``Authorization: Bearer <jwt>`` on its HTTP callbacks and resolve
        to *user_id*. Header/proxy mode returns ``None`` — identity there
        is asserted by the upstream proxy and can't be minted server-side.

        :param user_id: The session owner the runner acts as, e.g.
            ``"alice@example.com"``.
        :param ttl_seconds: Token lifetime in seconds.
        :returns: An HS256-signed JWT, or ``None`` for header mode, an
            empty/reserved user, or a missing cookie config.
        """
        if not user_id or user_id in _RESERVED_USERS:
            return None
        if self._source not in ("oidc", "accounts"):
            return None
        cookie_config = self._oidc_config if self._source == "oidc" else self._accounts_config
        if cookie_config is None:
            return None
        from omnigent.db.account_authority import account_generation
        from omnigent.server.oidc import mint_session_token

        return mint_session_token(
            user_id,
            cookie_config.cookie_secret,
            ttl_seconds,
            self._source,
            account_generation=account_generation(user_id),
        )

    def _check_cookie(self, request: HTTPConnection) -> str | None:
        """Validate the session cookie or Bearer token and return the
        user ID.

        Checks the session cookie first (browser clients), then
        falls back to ``Authorization: Bearer <jwt>`` (CLI clients
        authenticated via ``omnigent login``). Both carry the same
        HS256-signed JWT.

        Uses a TTL credential cache keyed by HMAC-SHA256 digest of
        the raw token to avoid repeated JWT decoding on every
        request.

        :param request: The incoming HTTP request or WebSocket.
        :returns: User ID from the JWT's ``sub`` claim, or
            ``None`` if no valid token is found.
        """
        import jwt

        from omnigent.server.oidc import hmac_digest

        # Both OIDC and accounts modes use the same cookie machinery
        # — read the active config wherever it lives. The two configs
        # share `cookie_secret` and `session_cookie_name` properties
        # by construction (see AccountsConfig docstring).
        cookie_config = self._oidc_config if self._source == "oidc" else self._accounts_config
        if cookie_config is None:
            return None
        cookie_name = cookie_config.session_cookie_name
        token = request.cookies.get(cookie_name)
        from_cookie = bool(token)
        auth_header = request.headers.get("Authorization", "")
        # A request that also carries a Bearer credential never renews the cookie.
        cookie_only = from_cookie and not auth_header.startswith("Bearer ")
        if not token:
            # Fall back to Bearer token for CLI clients.
            if auth_header.startswith("Bearer "):
                token = auth_header[7:]
        if not token:
            return None

        cache_key = hmac_digest(token, cookie_config.cookie_secret)
        cached = self._cookie_cache.get(cache_key)
        if self._account_check is None and cached is not None and cached[1] > time.monotonic():
            cached_user, _, cached_payload = cached
            now = time.time()
            # The deadline is monotonic; wall time is what ``exp`` is measured in.
            if cached_payload.get("exp", 0) <= now:
                self._cookie_cache.pop(cache_key, None)
                return None
            # A logout on any replica must hold at once, so a cached cookie
            # session is still checked against the shared revocation store.
            if not self._session_still_live(
                cached_payload, from_cookie=from_cookie, now=now, durable=True
            ):
                return None
            self._offer_renewal(request, cached_payload, cookie_only=cookie_only)
            self._evict_if_superseded(request, cache_key)
            return cached_user

        try:
            payload = jwt.decode(
                token,
                cookie_config.cookie_secret,
                algorithms=["HS256"],
            )
        except jwt.InvalidTokenError:
            return None

        user_id = payload.get("sub")
        if not isinstance(user_id, str) or not user_id or user_id in _RESERVED_USERS:
            return None
        if not self._session_still_live(
            payload, from_cookie=from_cookie, now=time.time(), durable=True
        ):
            return None

        # Machine-issued tokens carry ``grant_id`` (store-backed grant),
        # ``scope`` (restricted authority), or both. Each claim gets its own
        # request-scoped check below, and a token carrying either is never
        # served from the plain user-id cache — the cache is token-keyed, so
        # a hit on one path would replay past both checks on every other.
        grant_id = payload.get("grant_id")
        scope = payload.get("scope")
        # Only client-credentials tokens (scope without a grant) are machine
        # principals. Every user-backed credential carries the account generation.
        if self._account_check is not None and not (scope is not None and grant_id is None):
            generation = payload.get("account_generation")
            if not isinstance(generation, str) or not self._account_check(user_id, generation):
                return None
            from omnigent.db.account_authority import bind_account_authority

            bind_account_authority(user_id, generation)

        if grant_id is not None or scope is not None:
            # A ``grant_id`` names a revocable stored grant, so it is checked
            # live against the denylist. The client-credentials grant has no
            # stored grant and omits the claim; the lookup is skipped for it
            # (its revocation is secret rotation plus the capped TTL) rather
            # than run with ``None``, which fails closed on every request.
            if grant_id is not None:
                if not isinstance(grant_id, str):
                    return None
                if self._grant_revoked is not None and self._grant_revoked(grant_id):
                    return None
            # The allowlist confines any token whose authority was RESTRICTED
            # at mint — a third-party device client acting for a user, or a
            # machine client acting as itself — both marked by ``scope``. A
            # first-party login grant carries no scope: its bearer is the
            # user's own CLI/host and the token renews the session JWT it
            # replaced, so it keeps that authority (revocable via ``grant_id``).
            if scope is not None and not delegated_path_allowed(request.url.path):
                return None
            return user_id

        if self._account_check is None:
            remaining = payload.get("exp", 0) - time.time()
            if remaining > 0:
                self._prune_cookie_cache()
                self._cookie_cache[cache_key] = (user_id, time.monotonic() + remaining, payload)

        self._offer_renewal(request, payload, cookie_only=cookie_only)
        self._evict_if_superseded(request, cache_key)
        return user_id

    def _session_config(self) -> OIDCConfig | AccountsConfig | None:
        return self._oidc_config if self._source == "oidc" else self._accounts_config

    def _prune_cookie_cache(self) -> None:
        """Drop cache entries whose token has expired, so none outlive it."""
        now = time.monotonic()
        for key, (_, deadline, _) in list(self._cookie_cache.items()):
            if deadline <= now:
                self._cookie_cache.pop(key, None)

    def _evict_if_superseded(self, request: HTTPConnection, cache_key: str) -> None:
        """Once a renewal is staged, drop the replaced token's entry and expired ones."""
        if _SESSION_RENEWAL_KEY in request.scope:
            self._cookie_cache.pop(cache_key, None)
            self._prune_cookie_cache()

    def _session_still_live(
        self,
        payload: dict[str, Any],
        *,
        from_cookie: bool,
        now: float,
        durable: bool = False,
    ) -> bool:
        """Apply the browser-session checks the JWT ``exp`` cannot express.

        A token carrying ``auth_time`` is rejected once its login is older
        than the absolute session lifetime. A session cookie whose ``sid``
        was ended by logout is rejected; the check is cookie-only so a CLI
        holding the same JWT as a Bearer (the OIDC CLI-ticket flow) is not
        signed out by a browser logout. Legacy tokens without ``auth_time``
        are bounded by ``exp`` alone.

        :param payload: Signature-verified JWT claims.
        :param from_cookie: Whether the token came from the session cookie.
        :param now: Current wall-clock time, read once by the caller.
        :param durable: Also consult the shared revocation store, so a
            logout on another replica or before a restart counts.
        :returns: ``False`` when the token must be treated as unauthenticated.
        """
        auth_time = payload.get("auth_time")
        if auth_time is None:
            return True
        config = self._session_config()
        if config is None or not isinstance(auth_time, int) or isinstance(auth_time, bool):
            return False
        if now >= auth_time + config.session_max_lifetime_seconds:
            return False
        sid = payload.get("sid")
        if not from_cookie or not isinstance(sid, str):
            return True
        if sid in self._ended_sessions:
            return False
        store = self._session_revocations
        return not (durable and store is not None and store.is_revoked(sid))

    def _renewed_expiry(self, payload: dict[str, Any], now: int, last_activity: int) -> int | None:
        """Return the ``exp`` a renewal of *payload* at *now* would get, or ``None``.

        The renewed ``exp`` is the user's last interaction plus the idle
        window, capped at ``auth_time`` plus the absolute lifetime. ``None``
        when the token is not a renewable browser session (no
        ``auth_time``/``sid``, i.e. legacy or machine-minted), has already
        expired, is still in the first half of its idle window, or renewal
        would not move ``exp`` later (idle since the last renewal, or pinned
        at the absolute lifetime).
        """
        config = self._session_config()
        auth_time = payload.get("auth_time")
        exp = payload.get("exp")
        sid = payload.get("sid")
        if (
            config is None
            or not isinstance(auth_time, int)
            or not isinstance(exp, int)
            or not isinstance(sid, str)
            or exp <= now
        ):
            return None
        ttl_seconds = config.session_ttl_hours * 3600
        if exp - now >= ttl_seconds / 2:
            return None
        renewed_exp = min(
            last_activity + ttl_seconds, auth_time + config.session_max_lifetime_seconds
        )
        return renewed_exp if renewed_exp > exp else None

    def _offer_renewal(
        self, request: HTTPConnection, payload: dict[str, Any], *, cookie_only: bool
    ) -> None:
        """Mark an HTTP request whose session cookie is due for renewal.

        Only a plain user session presented as the cookie, with no Bearer
        header alongside it and a valid :data:`ACTIVITY_AGE_HEADER`,
        qualifies: Bearer callers, delegated/machine tokens (``grant_id`` /
        ``scope``), WebSocket handshakes (which cannot reliably set cookies)
        and requests without the header (CLI, scripts, unwrapped calls)
        never do.
        """
        if not self.renews_browser_sessions:
            return
        if not cookie_only or request.scope.get("type") != "http":
            return
        if payload.get("grant_id") is not None or payload.get("scope") is not None:
            return
        age = _activity_age_seconds(request)
        if age is None:
            return
        now = int(time.time())
        if self._renewed_expiry(payload, now, now - age) is not None:
            request.scope[_SESSION_RENEWAL_KEY] = _RenewalOffer(payload, now - age)

    def renew_browser_session(
        self, payload: dict[str, Any], *, last_activity: int
    ) -> tuple[str, int] | None:
        """Mint the successor of a session cookie marked for renewal.

        Everything is re-checked against one clock reading taken at
        response time: the old token's ``exp``, the absolute lifetime,
        logout (locally and in the shared store) and, in accounts mode, the
        account generation. So a request that outlives its token, or races
        a logout or account change, never hands back a live cookie. The new
        JWT keeps ``sub``, ``provider``, ``account_generation``,
        ``auth_time`` and ``sid``; only ``iat`` and ``exp`` move, and the
        cookie's Max-Age is ``exp - iat``.

        :param payload: The verified claims ``_check_cookie`` marked.
        :param last_activity: Epoch second of the user's last interaction,
            from the request's :data:`ACTIVITY_AGE_HEADER`.
        :returns: ``(jwt, max_age_seconds)``, or ``None`` to skip renewal.
        """
        if not self.renews_browser_sessions:
            return None
        now = int(time.time())
        config = self._session_config()
        renewed_exp = self._renewed_expiry(payload, now, last_activity)
        if (
            config is None
            or renewed_exp is None
            or not self._session_still_live(payload, from_cookie=True, now=now, durable=True)
        ):
            return None
        user_id = payload["sub"]
        generation = payload.get("account_generation")
        if self._account_check is not None and not (
            isinstance(generation, str) and self._account_check(user_id, generation)
        ):
            return None
        from omnigent.server.oidc import mint_session_token

        provider = payload.get("provider")
        max_age = renewed_exp - now
        token = mint_session_token(
            user_id,
            config.cookie_secret,
            max_age,
            provider if isinstance(provider, str) else self._source,
            account_generation=generation if isinstance(generation, str) else None,
            auth_time=payload["auth_time"],
            session_id=payload["sid"],
            issued_at=now,
        )
        return token, max_age

    def end_browser_session(self, request: HTTPConnection) -> bool:
        """End the browser session whose cookie *request* carries (logout).

        Records the cookie's ``sid`` in the shared revocation store, then
        locally, until the session's absolute expiry, so neither it nor any
        renewal of it authenticates as a cookie again on any replica, and
        evicts its cached entries. The logout is all-or-nothing: if the
        store write fails it is logged and nothing is recorded, not even
        locally, so the session stays equally valid on every replica and
        the user can retry; the caller must then keep the cookie. The
        signature is verified but an expired cookie still counts: a request
        that authenticated just before expiry may still be renewing it. A
        cookie without a ``sid`` (legacy) is never renewed, so clearing it
        is enough.

        :param request: The logout request.
        :returns: ``False`` only when the shared store could not record the
            session (nothing was changed); ``True`` when it was recorded or
            there was nothing to record.
        """
        import jwt

        config = self._session_config()
        if config is None:
            return True
        token = request.cookies.get(config.session_cookie_name)
        if not token:
            return True
        try:
            payload = jwt.decode(
                token,
                config.cookie_secret,
                algorithms=["HS256"],
                options={"verify_exp": False},
            )
        except jwt.InvalidTokenError:
            return True
        sid = payload.get("sid")
        auth_time = payload.get("auth_time")
        user_id = payload.get("sub")
        if not isinstance(sid, str) or not isinstance(auth_time, int):
            return True
        now = time.time()
        until = auth_time + config.session_max_lifetime_seconds
        if until <= now:
            return True
        if self._session_revocations is not None:
            try:
                self._session_revocations.revoke(
                    sid, user_id=user_id if isinstance(user_id, str) else "", expires_at=until
                )
            except Exception:
                logger.exception(
                    "Could not record logout of a browser session in the shared store; "
                    "the session is left signed in so the user can retry"
                )
                return False
        for ended_sid, ended_until in list(self._ended_sessions.items()):
            if ended_until <= now:
                self._ended_sessions.pop(ended_sid, None)
        self._ended_sessions[sid] = until
        for key, (_, _, cached_payload) in list(self._cookie_cache.items()):
            if cached_payload.get("sid") == sid:
                self._cookie_cache.pop(key, None)
        return True

    def _check_header(self, request: HTTPConnection) -> str | None:
        """Read the trusted identity header and return the user ID.

        The header name is :attr:`_header_name` (``X-Forwarded-Email``
        by default, overridable via ``OMNIGENT_AUTH_HEADER`` — e.g.
        ``Cf-Access-Authenticated-User-Email`` for Cloudflare Access).

        When :attr:`_header_strip_prefix` is set (from
        ``OMNIGENT_AUTH_HEADER_STRIP_PREFIX``), it is removed from the
        front of the header value first — e.g. Google IAP's
        ``X-Goog-Authenticated-User-Email`` value
        ``accounts.google.com:user@example.com`` becomes the bare
        ``user@example.com``. A value that is only the prefix (empty
        after stripping) is rejected, like a reserved name.

        When the header is present, its value is used as the identity
        (reserved names like ``"local"`` are rejected). When absent,
        the request is rejected (``None`` → 401): a missing or
        dropped proxy header must fail closed, never resolve to a
        shared default identity that every unauthenticated request
        would then share.

        The one exception is the explicit single-user local runtime
        (``local_single_user=True``, from
        ``OMNIGENT_LOCAL_SINGLE_USER=1``): there the absent header
        falls back to :data:`RESERVED_USER_LOCAL`, because the
        server's only user IS the local user and no proxy exists to
        inject identity.

        :param request: The incoming HTTP request or WebSocket.
        :returns: User ID from the header; ``"local"`` when the
            header is absent on a single-user local runtime; else
            ``None`` (→ 401).
        """
        email = request.headers.get(self._header_name)
        if email:
            if self._header_strip_prefix:
                email = email.removeprefix(self._header_strip_prefix)
            if not email or email in _RESERVED_USERS:
                return None
            return email
        if self._local_single_user:
            return RESERVED_USER_LOCAL
        return None


def authentication_requires_identity(provider: AuthProvider | None) -> bool:
    """Whether missing credentials are denied rather than mapped to the local user."""
    return provider is not None and not (
        isinstance(provider, UnifiedAuthProvider)
        and provider._source == "header"
        and provider._local_single_user
    )


def auth_mode(provider: AuthProvider | None) -> str:
    """Name the sign-in mode a client should expect from an app's provider.

    :param provider: The app's auth provider, or ``None`` when auth is off.
    :returns: ``"oidc"``, ``"accounts"``, or ``"header"`` for the built-in
        sources, ``"custom"`` for an embedding application's own provider,
        and ``"none"`` when there is no provider.
    """
    if provider is None:
        return "none"
    if isinstance(provider, UnifiedAuthProvider) and provider._source in (
        "oidc",
        "accounts",
        "header",
    ):
        return provider._source
    return "custom"


def canonical_grantee_id(provider: AuthProvider | None, user_id: str) -> str:
    """Return the ID a typed grantee signs in as, so a share reaches them.

    OIDC and accounts sign-in lowercase identities, so ``Alice@Example.com``
    must be granted as ``alice@example.com``. The machine client authenticates
    as its configured subject exactly, so that ID keeps its case, as IDs do in
    other modes.

    :param provider: The app's auth provider, or ``None`` when auth is off.
    :param user_id: The grantee as typed, e.g. ``" Alice@Example.com"``.
    :returns: The trimmed ID, lowercased in ``oidc`` and ``accounts`` modes
        unless it is the machine client's subject.
    """
    # Imported here because client_credentials imports this module.
    from omnigent.server.routes.client_credentials import configured_machine_sub

    trimmed = user_id.strip()
    if auth_mode(provider) in ("oidc", "accounts") and trimmed != configured_machine_sub():
        return trimmed.lower()
    return trimmed


class AccountAuthorityMiddleware:
    """Select account checks from the app's provider for every ASGI scope.

    Lifespan timers, child tasks, and worker threads inherit the same policy
    as HTTP and WebSocket handlers without sharing it across applications.
    """

    def __init__(self, app: ASGIApp, auth_provider: AuthProvider | None) -> None:
        self._app = app
        self._checks_enabled = (
            isinstance(auth_provider, UnifiedAuthProvider) and auth_provider._source == "accounts"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        from omnigent.db.account_authority import account_checks_scope

        with account_checks_scope(self._checks_enabled):
            await self._app(scope, receive, send)


class AccountAuthenticationMiddleware:
    """Validate each accounts HTTP request or WebSocket handshake in a worker.

    The immutable result belongs to one ASGI scope. Synchronous route helpers
    reuse it and restore the captured authority in their own task context.
    """

    def __init__(self, app: ASGIApp, auth_provider: UnifiedAuthProvider) -> None:
        self._app = app
        self._auth_provider = auth_provider

    def _authenticate(self, connection: HTTPConnection) -> _ConnectionIdentity:
        from omnigent.db.account_authority import account_generation
        from omnigent.db.db_models import current_workspace_id

        user_id = self._auth_provider.get_user_id(connection)
        return _ConnectionIdentity(
            self._auth_provider,
            current_workspace_id(),
            user_id,
            account_generation(user_id) if user_id is not None else None,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return
        from omnigent.db.account_authority import account_authority_scope

        with account_authority_scope(None, None):
            connection = HTTPConnection(scope)
            identity = await asyncio.to_thread(self._authenticate, connection)
            scope[_CONNECTION_IDENTITY_KEY] = identity
            try:
                self._auth_provider.get_user_id(connection)
                await self._app(scope, receive, send)
            finally:
                scope.pop(_CONNECTION_IDENTITY_KEY, None)


class SessionRenewalMiddleware:
    """Slide a browser session cookie forward on successful HTTP responses.

    ``_check_cookie`` marks a request whose session cookie is past half its
    idle window; this layer then appends a fresh cookie, built by the same
    helper as login, to the response. Skipped for error responses and for
    any response that already sets the session cookie (login, logout).
    """

    def __init__(self, app: ASGIApp, auth_provider: UnifiedAuthProvider) -> None:
        self._app = app
        self._auth_provider = auth_provider

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        async def send_with_renewal(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = await self._with_renewed_cookie(scope, message)
            await send(message)

        await self._app(scope, receive, send_with_renewal)

    async def _with_renewed_cookie(self, scope: Scope, message: Message) -> Message:
        from starlette.responses import Response

        from omnigent.server.oidc import set_session_cookie

        offer = scope.pop(_SESSION_RENEWAL_KEY, None)
        config = self._auth_provider._session_config()
        if (
            not isinstance(offer, _RenewalOffer)
            or config is None
            or message.get("status", 500) >= 400
        ):
            return message
        headers = list(message.get("headers", ()))
        cookie_prefix = f"{config.session_cookie_name}=".encode("latin-1")
        if any(
            name.lower() == b"set-cookie" and value.startswith(cookie_prefix)
            for name, value in headers
        ):
            return message
        # Renewal may consult the database (revocations, account generation).
        renewed = await asyncio.to_thread(
            self._auth_provider.renew_browser_session,
            offer.payload,
            last_activity=offer.last_activity,
        )
        if renewed is None:
            return message
        token, max_age = renewed
        carrier = Response()
        set_session_cookie(
            carrier,
            token,
            cookie_name=config.session_cookie_name,
            secure=config.secure_cookies,
            max_age_seconds=max_age,
        )
        headers.extend(header for header in carrier.raw_headers if header[0] == b"set-cookie")
        return {**message, "headers": headers}


def create_auth_provider() -> AuthProvider:
    """Factory: read ``OMNIGENT_AUTH_PROVIDER`` and return a
    :class:`UnifiedAuthProvider` configured for the selected source.

    Defaults to ``"header"`` when the env var is unset — a bare
    ``omnigent server`` is single-user, no-login out of the box.
    Header mode rejects requests without the configured identity
    header (default ``X-Forwarded-Email``, overridable via
    ``OMNIGENT_AUTH_HEADER``) — 401, fail closed; see
    :meth:`UnifiedAuthProvider._check_header` — unless the server
    is an explicit single-user local runtime
    (``OMNIGENT_LOCAL_SINGLE_USER=1``, set by the managed local
    spawn paths and the canonical bare loopback ``omnigent
    server``), where the absent header falls back to the reserved
    ``"local"`` user — the convenient posture for local development
    without minting cookies / typing passwords.

    Opt-in multi-user (accounts / OIDC)
    -----------------------------------
    Set ``OMNIGENT_AUTH_ENABLED=1`` (or any truthy value) to turn on
    multi-user auth. With no OIDC config present this selects
    ``accounts`` mode — the built-in login flow with
    first-user-is-admin setup. Set the ``OMNIGENT_OIDC_*`` env vars
    (at minimum ``OMNIGENT_OIDC_ISSUER``) alongside it and the same
    switch instead selects ``oidc`` — the native authorization-code
    flow against your own IdP. Containerized / remote deploys (Docker,
    HF Spaces, Render, Railway) flip this on in their entrypoints so a
    deployed instance is authenticated by default; a bare local server
    leaves it off. An explicit ``OMNIGENT_AUTH_PROVIDER`` always wins
    over this switch — it only governs the env-unset default. Deploys
    behind an SSO proxy that injects ``X-Forwarded-Email`` set
    ``OMNIGENT_AUTH_PROVIDER=header`` (Databricks Apps, oauth2-proxy);
    proxies that authenticate with a different header name also set
    ``OMNIGENT_AUTH_HEADER`` (e.g.
    ``Cf-Access-Authenticated-User-Email`` for Cloudflare Access — see
    :func:`resolve_auth_header`).

    (``OMNIGENT_AUTH_ENABLED`` is the opt-in gate: header is the
    shipped default, so the var is an enable switch, not a kill switch.)

    Validates the source's required env vars at startup (fail
    loud) — OIDC fetches the discovery document, accounts decodes
    the cookie secret.

    :returns: Configured auth provider.
    :raises RuntimeError: On unknown source or invalid config.
    """
    source = resolve_auth_source()

    if source not in ("header", "oidc", "accounts"):
        raise RuntimeError(
            f"Unknown OMNIGENT_AUTH_PROVIDER={source!r}. Valid: 'header', 'oidc', 'accounts'"
        )

    oidc_config: OIDCConfig | None = None
    accounts_config: AccountsConfig | None = None
    if source == "oidc":
        from omnigent.server.oidc import OIDCConfig

        oidc_config = OIDCConfig.from_env()
    elif source == "accounts":
        # Reaching here means accounts mode was deliberately selected
        # — either OMNIGENT_AUTH_PROVIDER=accounts or the
        # OMNIGENT_AUTH_ENABLED=1 opt-in without OIDC config
        # (resolved above). No second gate: the selection already
        # expressed intent.
        from omnigent.server.accounts_config import AccountsConfig

        accounts_config = AccountsConfig.from_env()

    return UnifiedAuthProvider(
        source=source,
        oidc_config=oidc_config,
        accounts_config=accounts_config,
    )


# Backwards-compatible re-export of forward-referenced config
# types — both are imported lazily inside `create_auth_provider`
# to keep startup cost off the import path that doesn't use them.
if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

    from omnigent.server.accounts_config import AccountsConfig
    from omnigent.server.browser_session_store import BrowserSessionRevocationStore
    from omnigent.server.oidc import OIDCConfig
