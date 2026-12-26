"""CLI-side auth storage for ``omnigent login``.

Persists per-server auth state in ``~/.omnigent/auth_tokens.json``
keyed by server URL. Three record shapes live side by side:

- **Session JWTs** from the browser-based OIDC / accounts login flow
  (``{"token": ..., "user_id": ..., "expires_at": ...}``).
- **Databricks Apps pointer records**
  (``{"auth_type": "databricks", "workspace_host": ...}``) written by
  ``omnigent login <apps-url>``. These deliberately store NO token:
  Databricks OAuth access tokens expire after ~1 hour, so the record
  just names the workspace whose host-keyed Databricks CLI OAuth cache
  (``databricks auth login --host <ws>``) mints fresh bearers on
  demand.
- **Workspace routing selectors** (``{"org_id": ...}``) remembered while
  normalizing a managed URL. They may stand alone or augment either credential
  record so subprocesses route to the same workspace.

See ``designs/OIDC_AUTH.md`` §CLI Login Flow.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import stat
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlencode, urlsplit

from starlette.routing import compile_path

from omnigent.planes.routes import PROJECT_ROUTE_HANDLERS
from omnigent.process_logging import data_dir
from omnigent.util.server_url import ServerUrl, is_workspace_hosted_url

if TYPE_CHECKING:
    import httpx
    from omnigent_client import OmnigentClient

    from omnigent.runner.transports.ws_tunnel.event_delivery import RunnerEventDispatcher

_logger = logging.getLogger(__name__)
_TOKEN_FILE_NAME = "auth_tokens.json"

# Treat a stored token with less than this much life left as needing
# renewal. Shared by the "is it still usable" read path and the refresh
# path's already-renewed check, so a caller that decides to refresh is
# never handed back the same near-expiry token it wanted to replace.
# Comfortably longer than a WebSocket handshake, far shorter than the
# server's 1-hour access-token TTL.
REFRESH_MIN_REMAINING_SECONDS = 90.0


def _token_file_path() -> Path:
    """Return the path to the auth token storage file.

    Uses the shared Omnigent state directory, honoring
    ``OMNIGENT_DATA_DIR``.

    :returns: Path to ``<data-dir>/auth_tokens.json``.
    """
    return data_dir() / _TOKEN_FILE_NAME


def _normalize_server_url(server_url: str) -> str:
    """Normalize a server URL for use as a dict key.

    Strips trailing slashes so ``http://localhost:6767`` and
    ``http://localhost:6767/`` resolve to the same entry.

    :param server_url: The server URL to normalize.
    :returns: Normalized URL string.
    """
    return server_url.rstrip("/")


def _safe_log_url(url: str) -> str:
    """Strip credential-bearing parts from a URL before it reaches a log.

    A URL can carry secrets in its userinfo (``https://user:token@host``) or
    query string (``?access_token=...``), so logging one verbatim risks
    leaking them. Keep the non-secret identity — scheme, host, port, path —
    and drop userinfo, query, and fragment. Server URLs here carry no
    credentials, but sanitizing at the sink keeps that guarantee local to the
    log call instead of trusting every caller.

    :param url: A server URL, e.g. ``"https://ws.example.com/api/2.0/omnigent"``.
    :returns: The sanitized URL, or ``"<server>"`` when it cannot be parsed.
    """
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return "<server>"
    if not parts.scheme or not host:
        return "<server>"
    netloc = host if port is None else f"{host}:{port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _write_tokens_file(path: Path, data: dict[str, dict[str, str | float]]) -> None:
    """Atomically write the auth-tokens file, never exposing it readable.

    The previous sequence was ``path.write_text(...)`` followed by ``os.chmod``.
    ``write_text`` creates a missing file at the process umask (``0o644`` on a
    typical box), so on the very first login — exactly when a session JWT is
    first persisted — the token sat world-readable on disk until the ``chmod``
    landed. ``clear_token`` did not ``chmod`` at all, relying on the mode of a
    file that may not have been created here.

    Mirrors ``claude_native_bridge._atomic_write_user_json``: write a
    ``0o600`` temp beside the target, ``fsync``, then ``os.replace``. The temp
    is created by :mod:`tempfile` with owner-only permissions before any bytes
    are written, and the rename means a crash mid-write can no longer truncate
    the file and lose every stored token.

    Hardens the parent to ``0o700`` first (``mkdir`` alone won't
    re-permission an existing ``0o755`` dir), so every writer routes
    through here — including ``clear_token``.

    :param path: Destination file, i.e. ``~/.omnigent/auth_tokens.json``.
    :param data: The full token map to serialise.
    :returns: None.
    :raises OSError: If the temp cannot be written or replaced into place.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path.parent, stat.S_IRWXU)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()


def _store_entry(server_url: str, entry: dict[str, str | float]) -> None:
    """Create or update a server's record in the auth-tokens file.

    Writes ``~/.omnigent/auth_tokens.json`` with user-only
    read/write permissions (``0o600``) — the file may hold session
    JWTs, which are sensitive.

    :param server_url: The server URL the record is keyed by, e.g.
        ``"http://localhost:6767"``.
    :param entry: The record to store, e.g.
        ``{"token": "...", "user_id": "...", "expires_at": 1750000000.0}``.
    """
    path = _token_file_path()

    data: dict[str, dict[str, str | float]] = {}
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            data = {}

    # Corrupt token files (non-dict JSON) read as empty — never crash.
    if not isinstance(data, dict):
        data = {}

    data[_normalize_server_url(server_url)] = entry

    _write_tokens_file(path, data)


def store_token(
    server_url: str,
    token: str,
    user_id: str,
    expires_at: float,
    refresh_token: str | None = None,
) -> None:
    """Persist a session token for a server.

    :param server_url: The server URL, e.g.
        ``"http://localhost:6767"``.
    :param token: The session JWT string.
    :param user_id: The authenticated user's email, e.g.
        ``"alice@example.com"``.
    :param expires_at: Unix timestamp when the token expires.
    :param refresh_token: Login-issued refresh grant token, when the
        server handed one out. Lets :func:`refresh_stored_token` renew
        the access token past expiry without a human re-running
        ``omnigent login``.
    """
    entry: dict[str, str | float] = {
        "token": token,
        "user_id": user_id,
        "expires_at": expires_at,
    }
    if refresh_token is not None:
        entry["refresh_token"] = refresh_token
    existing_org_id = load_databricks_org_id(server_url)
    if existing_org_id is not None:
        entry["org_id"] = existing_org_id
    _store_entry(server_url, entry)


def store_databricks_auth(
    server_url: str,
    workspace_host: str,
    user_id: str | None = None,
    org_id: str | None = None,
) -> None:
    """Persist a Databricks Apps auth pointer record for a server.

    Unlike :func:`store_token` this stores no bearer: Databricks OAuth
    access tokens expire after ~1 hour, so the record only names the
    workspace host whose ``databricks auth login --host <ws>`` OAuth
    cache the auth chain should mint fresh tokens from (see
    ``omnigent.inner.databricks_executor._resolve_databricks_auth``).

    :param server_url: The Databricks Apps server URL, e.g.
        ``"https://myapp-123.aws.databricksapps.com"``.
    :param workspace_host: The workspace that fronts the app, e.g.
        ``"https://example.databricks.com"``.
    :param user_id: The authenticated user's email when known, e.g.
        ``"alice@example.com"``. Display-only.
    :param org_id: The workspace org id when known (from the
        ``x-databricks-org-id`` response header), e.g.
        ``"2850744067564480"``. Used to build workspace web-UI links
        (the ``?o=`` query param).
    """
    entry: dict[str, str | float] = {
        "auth_type": "databricks",
        "workspace_host": workspace_host.rstrip("/"),
    }
    if user_id:
        entry["user_id"] = user_id
    if org_id:
        entry["org_id"] = org_id
    else:
        existing_org_id = load_databricks_org_id(server_url)
        if existing_org_id is not None:
            entry["org_id"] = existing_org_id
    _store_entry(server_url, entry)


def store_databricks_org_id(server_url: str, org_id: str) -> None:
    """Persist a verified workspace selector without replacing existing credentials.

    Call after successful authentication and workspace validation. Before that,
    use :func:`pin_databricks_org_id` to route this process and its children
    without changing a saved login.

    :param server_url: Canonical server API base.
    :param org_id: Workspace selector accepted by the server.
    """
    existing = _load_entry(server_url) or {}
    if existing.get("org_id") == org_id:
        return
    _store_entry(server_url, {**existing, "org_id": org_id})


def _load_entry(server_url: str) -> dict[str, str | float] | None:
    """Load the raw stored record for a server, if any.

    :param server_url: The server URL, e.g.
        ``"http://localhost:6767"``.
    :returns: The stored record dict, or ``None`` when the file or
        entry is missing/unreadable.
    """
    path = _token_file_path()
    if not path.exists():
        return None

    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None

    # A token file holding valid JSON of the wrong shape (``[]``, ``null``,
    # a bare string) is corrupt, not fatal — read as "nothing stored".
    if not isinstance(data, dict):
        return None
    entry = data.get(_normalize_server_url(server_url))
    return entry if isinstance(entry, dict) else None


def load_token(
    server_url: str, *, min_remaining_seconds: float = 0.0, warn_expired: bool = True
) -> str | None:
    """Load a stored session token for a server.

    Returns ``None`` if no token is stored, the token has expired,
    or the file is unreadable. Databricks pointer records (which hold
    no token) also return ``None`` — resolve those via
    :func:`load_databricks_workspace_host` instead.

    :param server_url: The server URL, e.g.
        ``"http://localhost:6767"``.
    :param min_remaining_seconds: Require at least this much remaining
        lifetime. ``0`` (the default) accepts any not-yet-expired token —
        the historical behaviour. A caller that can renew passes
        :data:`REFRESH_MIN_REMAINING_SECONDS` so a token about to lapse
        mid-handshake is refreshed instead of used.
    :param warn_expired: Log the once-per-process expiry warning. A caller
        about to renew passes ``False`` so a successful refresh isn't
        preceded by a stale "expired" warning.
    :returns: The session JWT string, or ``None``.
    """
    entry = _load_entry(server_url)
    if entry is None:
        return None

    # Records holding no session JWT — Databricks pointer records, malformed
    # entries — read as "nothing stored". Checking expiry first would treat
    # their missing expires_at as 0 and warn "expired on 1970-01-01" on
    # every process, even though no login session ever existed.
    token = entry.get("token")
    if not isinstance(token, str):
        return None

    expires_at = entry.get("expires_at", 0)
    if isinstance(expires_at, (int, float)) and expires_at < time.time():
        if warn_expired:
            _warn_expired_once(server_url, expires_at, has_refresh="refresh_token" in entry)
        return None
    # Near-expiry but still valid: decline quietly (no expiry warning — it
    # has not expired) so the caller can choose to renew.
    if (
        min_remaining_seconds > 0
        and isinstance(expires_at, (int, float))
        and expires_at - time.time() < min_remaining_seconds
    ):
        return None

    return token


# Servers already warned about an expired stored token, so a poll/retry
# loop doesn't repeat the warning every few seconds.
_warned_expired_servers: set[str] = set()


def _warn_expired_once(server_url: str, expires_at: float, *, has_refresh: bool) -> None:
    """Warn (once per process per server) that a stored token expired.

    Expiry used to be a DEBUG line, which left the host dialing
    unauthenticated into a misleading 403 with no breadcrumb — an
    operator's first actionable signal must name the cause and the
    remedy.
    """
    normalized = _normalize_server_url(server_url)
    if normalized in _warned_expired_servers:
        return
    _warned_expired_servers.add(normalized)
    expired_on = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(expires_at))
    if has_refresh:
        _logger.warning(
            "Stored login session for %s expired on %s; refresh will be "
            "attempted on the next command if possible",
            normalized,
            expired_on,
        )
    else:
        _logger.warning(
            "Stored login session for %s expired on %s and holds no refresh "
            "material. Run `omnigent login %s` to re-authenticate.",
            normalized,
            expired_on,
            normalized,
        )


def stored_token_status(server_url: str) -> str:
    """Classify the stored auth state for a server.

    Lets callers distinguish "never logged in" from "logged in but the
    session lapsed" — the difference between proceeding unauthenticated
    (header-mode servers accept that) and surfacing an actionable
    re-login message.

    :param server_url: The server URL.
    :returns: ``"ok"`` (valid token stored), ``"expired"`` (entry exists
        but the token lapsed), or ``"absent"`` (no token entry at all;
        includes Databricks pointer records, which hold no token).
    """
    entry = _load_entry(server_url)
    if entry is None or not isinstance(entry.get("token"), str):
        return "absent"
    expires_at = entry.get("expires_at", 0)
    if isinstance(expires_at, (int, float)) and expires_at < time.time():
        return "expired"
    return "ok"


@contextlib.contextmanager
def _token_file_lock(timeout: float | None = None) -> Iterator[None]:
    """Exclusive advisory lock over token-file read-modify-write cycles.

    Serializes concurrent refreshes on one machine (host + CLI sharing
    ``auth_tokens.json``) so only one performs the network exchange and
    the other picks up its result. Best-effort on platforms without
    ``fcntl`` (Windows): the refresh still works, only the local
    serialization is lost.

    :param timeout: Optional maximum wait for the lock, in seconds.
    :raises TimeoutError: If the supplied wait expires.
    :raises OSError: If the lock file cannot be created or opened — the
        caller degrades to "cannot refresh" (a state directory we cannot
        write is one we could not persist the result to either).
    """
    deadline = time.monotonic() + max(0.0, timeout) if timeout is not None else None
    lock_path = _token_file_path().with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        import fcntl
    except ImportError:
        yield
        return
    with open(lock_path, "w") as lock_file:
        if deadline is None:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        else:
            while True:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("token refresh lock deadline exhausted") from None
                    time.sleep(min(0.05, remaining))
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def refresh_stored_token(
    server_url: str, *, timeout: float = 10.0, lock_timeout: float | None = None
) -> str | None:
    """Renew the stored access token from its login-issued refresh grant.

    POSTs ``grant_type=refresh_token`` to the server's ``/oauth/token``,
    persists the result, and returns the fresh access token. Safe to call
    opportunistically: returns ``None`` when there is nothing to refresh
    (no entry / no refresh material) or when the server refuses (grant
    revoked, past its absolute lifetime, or an older server without the
    endpoint).

    Runs under the token-file lock and re-checks state after acquiring
    it, so of two concurrent callers only one performs the network
    refresh and the other returns the already-renewed token.

    :param server_url: The server URL, e.g. ``"http://localhost:6767"``.
    :param timeout: HTTP timeout in seconds.
    :param lock_timeout: Optional lock wait in seconds. The HTTP timeout is also
        clipped to the allowance left after acquiring the lock. By default,
        lock acquisition keeps its existing unbounded wait.
    :returns: A valid access token, or ``None``.
    """
    deadline = time.monotonic() + max(0.0, lock_timeout) if lock_timeout is not None else None
    normalized = _normalize_server_url(server_url)
    # Cheap pre-check BEFORE touching the lock file: with no refresh
    # material there is nothing to do, and creating a lock file would
    # raise on a read-only state directory — masking the caller's other
    # credential sources (e.g. the Databricks SDK fallback).
    pre = _load_entry(server_url)
    if pre is None or not isinstance(pre.get("refresh_token"), str) or not pre["refresh_token"]:
        return None
    try:
        lock_timeout = max(0.0, deadline - time.monotonic()) if deadline is not None else None
        lock = (
            _token_file_lock() if lock_timeout is None else _token_file_lock(timeout=lock_timeout)
        )
        with lock:
            if deadline is not None:
                timeout = min(timeout, deadline - time.monotonic())
                if timeout <= 0:
                    return None
            return _refresh_locked(server_url, normalized, timeout)
    except OSError as exc:
        # Cannot lock/persist (read-only or full state dir) — a refresh we
        # could not store is worse than none, so decline and let the caller
        # fall through to its other credential sources.
        _logger.debug("Token refresh for %s skipped, state dir unusable: %s", normalized, exc)
        return None


def _refresh_locked(server_url: str, normalized: str, timeout: float) -> str | None:
    """Perform the refresh exchange; caller holds the token-file lock."""
    # Log only the sanitized URL — the raw one may embed credentials, and the
    # refresh token is never logged.
    safe = _safe_log_url(normalized)
    entry = _load_entry(server_url)
    if entry is None:
        return None
    # Another process may have refreshed while we waited on the lock. A
    # freshly minted token is far from expiry, so this cleanly separates
    # "someone already renewed" from "this is the same near-expiry token".
    expires_at = entry.get("expires_at", 0)
    token = entry.get("token")
    if (
        isinstance(token, str)
        and isinstance(expires_at, (int, float))
        and expires_at - time.time() > REFRESH_MIN_REMAINING_SECONDS
    ):
        return token
    refresh_token = entry.get("refresh_token")
    if not isinstance(refresh_token, str) or not refresh_token:
        return None

    import httpx

    try:
        from omnigent.telemetry.request_headers import client_identity_headers

        resp = httpx.post(
            f"{normalized}/oauth/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            headers=client_identity_headers(),
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        _logger.warning("Token refresh against %s failed: %s", safe, exc)
        return None
    if resp.status_code == 404:
        # No ``/oauth/token`` route: a local/header-mode dev server or an
        # older build that never issues refreshable sessions. Re-login
        # cannot add the route, so the "run `omnigent login`" advice below
        # is misleading. On a loopback target this is the expected case and
        # would otherwise spam a warning on every near-expiry reconnect, so
        # keep it at debug; a remote 404 (wrong URL / too-old server) still
        # warrants a visible, non-credential-blaming note.
        from omnigent_client._http import is_loopback_url

        if is_loopback_url(normalized):
            _logger.debug(
                "Token refresh against %s skipped: server has no /oauth/token endpoint.",
                safe,
            )
        else:
            _logger.warning(
                "Token refresh against %s returned HTTP 404 — the server does not "
                "expose /oauth/token (wrong URL or a build without session refresh).",
                safe,
            )
        return None
    if resp.status_code != 200:
        _logger.warning(
            "Token refresh against %s refused (HTTP %d) — run `omnigent login %s` "
            "to re-authenticate.",
            safe,
            resp.status_code,
            safe,
        )
        return None
    try:
        payload = resp.json()
    except ValueError:
        _logger.warning("Token refresh against %s returned a malformed response", safe)
        return None
    if not isinstance(payload, dict):
        _logger.warning("Token refresh against %s returned a malformed response", safe)
        return None
    access_token = payload.get("access_token")
    new_refresh = payload.get("refresh_token")
    # Only overwrite the stored pair with genuinely usable material —
    # a null/non-string field must never clobber a working credential.
    if not isinstance(access_token, str) or not access_token:
        _logger.warning("Token refresh against %s returned no access token", safe)
        return None
    if not isinstance(new_refresh, str) or not new_refresh:
        # A server that renews without returning refresh material keeps the
        # one we already hold (login grants deliberately do not rotate).
        new_refresh = refresh_token
    expires_in = _coerce_expires_in(payload.get("expires_in"))

    user_id = entry.get("user_id")
    store_token(
        server_url,
        token=access_token,
        user_id=user_id if isinstance(user_id, str) else "",
        expires_at=time.time() + expires_in,
        refresh_token=new_refresh,
    )
    # A fresh token means any earlier expiry warning is stale; allow
    # a new one if this credential ever lapses again.
    _warned_expired_servers.discard(normalized)
    _logger.info("Refreshed login session for %s", safe)
    return access_token


def load_or_refresh_token(server_url: str) -> str | None:
    """Return a usable session token, renewing it from the refresh grant when it lapsed.

    The access token lives an hour while its login grant lives far longer, so
    a caller that only read the stored token would go out unauthenticated
    long before the login actually ended.

    :param server_url: The server URL, e.g. ``"http://localhost:6767"``.
    :returns: A session JWT, or ``None`` when no login can authenticate.
    """
    # Expiry is warned only if renewal below fails, not before it succeeds.
    token = load_token(
        server_url, min_remaining_seconds=REFRESH_MIN_REMAINING_SECONDS, warn_expired=False
    )
    if token:
        return token
    refreshed = refresh_stored_token(server_url)
    if refreshed:
        return refreshed
    # Renewal impossible: a near-expiry token that has not lapsed still works.
    return load_token(server_url)


def has_refreshable_login(server_url: str) -> bool:
    """Report whether a stored login can authenticate now or be renewed.

    :param server_url: The server URL, e.g. ``"http://localhost:6767"``.
    :returns: ``True`` for a valid session token or held refresh material;
        ``False`` for no entry, a lapsed token with nothing to renew it, or
        a Databricks pointer record.
    """
    entry = _load_entry(server_url)
    if entry is None:
        return False
    refresh_token = entry.get("refresh_token")
    if isinstance(refresh_token, str) and refresh_token:
        return True
    return load_token(server_url) is not None


def _coerce_expires_in(raw: object) -> float:
    """Return a sane access-token lifetime in seconds from *raw*.

    Falls back to one hour for anything missing, non-numeric, or
    non-finite — ``float("NaN")``/``float("Infinity")`` parse happily but
    would yield an expiry that never compares as expired, pinning a dead
    token forever.
    """
    default = 3600.0
    try:
        value = float(raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value) or value <= 0:
        return default
    return value


def load_databricks_workspace_host(server_url: str) -> str | None:
    """Load the workspace host from a Databricks Apps pointer record.

    :param server_url: The server URL, e.g.
        ``"https://myapp-123.aws.databricksapps.com"``.
    :returns: The workspace host, e.g.
        ``"https://example.databricks.com"``, or ``None`` when the
        stored record (if any) is not a Databricks pointer record.
    """
    entry = _load_entry(server_url)
    if entry is None or entry.get("auth_type") != "databricks":
        return None
    host = entry.get("workspace_host")
    return host if isinstance(host, str) and host else None


# The ``?o=`` server URL this process and its children are bound to, e.g.
# ``"https://acct.example.com/api/2.0/omnigent?o=123"``. It overrides the stored
# record, which every workspace behind that server shares.
PINNED_DATABRICKS_ORG_ENV_VAR = "OMNIGENT_DATABRICKS_ORG_PIN"


def databricks_org_pin(server_url: str, org_id: str | None) -> str:
    """Return the :data:`PINNED_DATABRICKS_ORG_ENV_VAR` value binding *org_id* to *server_url*.

    :param server_url: The server URL, e.g. ``"https://acct.example.com/api/2.0/omnigent"``.
    :param org_id: The workspace org id, or ``None`` to freeze selector absence.
    :returns: e.g. ``"https://acct.example.com/api/2.0/omnigent?o=2850744067564480"``.
    """
    # An empty selector is a binding too: descendants must not discover a
    # different workspace from a later login's shared record.
    return f"{ServerUrl(api_base=server_url).api_base}?{urlencode({'o': org_id or ''})}"


def _pinned_databricks_server(server_url: str) -> ServerUrl | None:
    """Read a matching process pin, including an explicit empty selector."""
    pin = os.environ.get(PINNED_DATABRICKS_ORG_ENV_VAR)
    if not pin:
        return None
    try:
        if "o" not in parse_qs(urlsplit(pin).query, keep_blank_values=True):
            return None
        pinned = ServerUrl(api_base=pin)
        return pinned if pinned.api_base == ServerUrl(api_base=server_url).api_base else None
    except ValueError:
        return None


def pinned_databricks_org_id(server_url: str) -> str | None:
    """Return this process's pinned org id when it was pinned for *server_url*.

    :param server_url: The server URL being called.
    :returns: The pinned org id, or ``None`` when unpinned or pinned to another server.
    """
    pinned = _pinned_databricks_server(server_url)
    return pinned.org_id if pinned is not None else None


def pin_databricks_org_id(server_url: str, org_id: str | None) -> None:
    """Bind this process, and the children it spawns, to *org_id* for *server_url*.

    :param server_url: The server URL, e.g. ``"https://acct.example.com/api/2.0/omnigent"``.
    :param org_id: The workspace selected for it, or ``None`` to freeze selector absence.
    """
    os.environ[PINNED_DATABRICKS_ORG_ENV_VAR] = databricks_org_pin(server_url, org_id)


def load_databricks_org_id(server_url: str) -> str | None:
    """Load the workspace org id from this process's pin or the stored server record.

    :param server_url: The server URL, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``.
    :returns: The pinned org id (including pinned absence), or the saved org id
        when this process has no matching pin.
    """
    pinned = _pinned_databricks_server(server_url)
    if pinned is not None:
        return pinned.org_id
    entry = _load_entry(server_url)
    if entry is None:
        return None
    org_id = entry.get("org_id")
    return org_id if isinstance(org_id, str) and org_id else None


# Workspace-routing header. When a Databricks host fronts many workspaces
# under one hostname, the bare host is the account; the API proxy routes a
# workspace request by this header (equivalently to the ``?o=`` query param).
DATABRICKS_ORG_ID_HEADER = "X-Databricks-Org-Id"

# Replica-routing header for a host-sharded deployment. The sharding layer
# routes requests by this value — else the default fallback — so a host's
# control tunnel, its runners' tunnels, and their session traffic all land on
# one replica when they carry the same key (the host_id). Omitted for an
# unsharded / single-replica deployment, which needs no sticky routing.
OMNIGENT_SLICE_KEY_HEADER = "X-Databricks-Omnigent-Slice-Key"
# httpx request extension marking a deliberate unkeyed re-send; routing hooks keep it unkeyed.
UNKEYED_REQUEST_EXTENSION = "omnigent_unkeyed"

# Opaque extra request headers for dev/test: a JSON object of header name→value
# in :data:`DATABRICKS_EXTRA_HEADERS_ENV_VAR`. Databricks deployments use it to
# carry request-routing selector headers so a request pins to a specific server
# instance/replica instead of the default one. Folded into
# :func:`databricks_request_headers` below so it travels with every
# client→server connection built through that one helper — a per-call-site
# bearer that skips this helper misses the selectors. Unset in prod.
DATABRICKS_EXTRA_HEADERS_ENV_VAR = "OMNIGENT_DATABRICKS_EXTRA_HEADERS"


def _databricks_extra_headers() -> dict[str, str]:
    """Return the opaque extra request headers when configured, else ``{}``.

    Reads :data:`DATABRICKS_EXTRA_HEADERS_ENV_VAR`, a JSON object of header
    name→value. Missing or malformed (unset, not JSON, or not an object) →
    ``{}``, so production and local runs are unaffected.

    :returns: A header dict parsed from the env var, or an empty dict.
    """
    raw = os.environ.get(DATABRICKS_EXTRA_HEADERS_ENV_VAR, "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): str(value) for key, value in parsed.items()}


_PROJECT_ROUTES = tuple(
    (method, compile_path(template)[0]) for method, template in PROJECT_ROUTE_HANDLERS
)


def project_routing_key(url: httpx.URL, method: str) -> str | None:
    """Return the project ID for requests currently served by the project plane."""
    path = url.path
    start = path.find("/v1/")
    if start < 0 or not path.startswith("/v1/projects/", start):
        return None
    route = path[start:]
    for verb, pattern in _PROJECT_ROUTES:
        if verb == method and (match := pattern.fullmatch(route)):
            return match["project_id"]
    return None


def databricks_request_headers(
    server_url: str,
    *,
    bearer_token: str | None = None,
    host_id: str | None = None,
    org_id: str | None = None,
) -> dict[str, str]:
    """Build the headers for a request to a Databricks-fronted server.

    The single source of truth for server-request headers. It always
    includes the :data:`DATABRICKS_ORG_ID_HEADER` workspace-routing header
    when ``omnigent login https://<host>/?o=<id>`` recorded a selector, and
    adds ``Authorization`` when a bearer is supplied. Folding both into one
    builder makes routing travel with auth: a caller that has a token gets
    routing for free, and a caller whose credential is set elsewhere (an
    httpx ``Auth`` that mints per request, or the managed-host token header)
    omits the token and still gets routing.

    Both routing values are omitted when absent, so single-workspace and
    local-unauthenticated callers get only the identity headers.

    Always sets ``User-Agent`` to this component's identity, e.g.
    ``omnigent-runner/0.22.0 python-httpx/0.28.1`` (see
    :func:`~omnigent.telemetry.request_headers.client_user_agent`).

    Also folds in this machine's telemetry installation ID (omitted when
    telemetry is opted out of), so a server-side emitter can attribute an event
    to the machine that produced it without a lookup.

    Also folds in any opaque dev/test headers from
    :data:`DATABRICKS_EXTRA_HEADERS_ENV_VAR` (request-routing selectors set by
    some Databricks deployments) so every chokepoint that builds headers through
    this one helper carries them when set.

    :param server_url: The server URL, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``.
    :param bearer_token: The workspace bearer token, or ``None`` when the
        credential is supplied by a separate mechanism (or there is none).
    :param host_id: The host a request is scoped to (its control tunnel, its
        runners, and their session traffic all name it so they co-locate on one
        replica). Pass it unconditionally: it is emitted (as the
        :data:`OMNIGENT_SLICE_KEY_HEADER` routing header) only when *server_url*
        is a host-sharded mount or ``OMNIGENT_HOST_SLICE_KEY_ENABLED=1``
        explicitly enables host routing on an OSS server. ``None`` defaults to
        the runner's own host_id inside a runner process (via
        ``OMNIGENT_RUNNER_SLICE_KEY``), then this machine's host identity, then
        its stored random key; ``""`` sends no key.
    :param org_id: An explicit workspace selector captured from the current
        server URL. When omitted, the selector from the stored login record is
        used. An explicit value wins over stored state.
    :returns: A header dict carrying ``User-Agent`` plus ``Authorization``,
        ``X-Databricks-Org-Id``, ``X-Databricks-Omnigent-Slice-Key``,
        ``X-Omnigent-Installation-Id``, and/or the configured extra headers as
        available.
    """
    from omnigent.telemetry.request_headers import (
        client_identity_headers,
        pop_client_user_agent,
        telemetry_request_headers,
    )

    # Include component identity and, when telemetry is enabled, installation identity.
    headers: dict[str, str] = {**client_identity_headers(), **telemetry_request_headers()}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    org_id = org_id or load_databricks_org_id(server_url)
    if org_id:
        headers[DATABRICKS_ORG_ID_HEADER] = org_id
    # Resolve the slice-key host_id when the caller names none, so every
    # request still carries a key (routed by the sharding layer rather than
    # depending on its default). Two ordered fallbacks, both host_ids:
    #   1. In a runner process, the runner's own host_id (exported at launch as
    #      OMNIGENT_RUNNER_SLICE_KEY) — keys the runner's server traffic
    #      (transcript posts, uploads, policy checks) onto its host's replica,
    #      co-located with its tunnel.
    #   2. Otherwise, on the CLI, this machine's OWN host_id if it already has a
    #      host identity — a host-less CLI request (session list, /me-adjacent
    #      reads, export) then keys to the replica holding this CLI's own hosts'
    #      tunnels. Read-only (never mints an identity).
    #   3. Otherwise this machine's stored random key, so a non-host machine's
    #      requests spread across replicas instead of all routing by workspace id.
    # ``host_id=""`` opts out: it reaches a host whose tunnels connected unkeyed.
    # An explicit opt-in also supports OSS ingress routing by the same host key.
    slice_key_setting = os.environ.get("OMNIGENT_HOST_SLICE_KEY_ENABLED")
    host_routing = is_workspace_hosted_url(server_url) or slice_key_setting == "1"
    if host_id is None:
        from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR

        host_id = os.environ.get(RUNNER_SLICE_KEY_ENV_VAR)
    if host_id is None and host_routing:
        from omnigent.host.identity import load_host_identity_if_present

        identity = load_host_identity_if_present()
        if identity is not None:
            host_id = identity.host_id
    if host_id is None and host_routing and slice_key_setting != "0":
        from omnigent.routing_key import client_routing_key

        host_id = client_routing_key()
    # Workspace routing is on by default; OSS requires the explicit opt-in.
    # Setting "0" disables the routing header for either deployment.
    if host_id and host_routing and slice_key_setting != "0":
        headers[OMNIGENT_SLICE_KEY_HEADER] = host_id
    # Opaque dev/test extra headers (request-routing selectors); no-op in prod
    # (env unset).
    headers.update(_databricks_extra_headers())
    # The component UA wins over a configured User-Agent in any casing, as on the
    # WebSocket handshake, so exactly one identity is sent.
    headers["User-Agent"] = pop_client_user_agent(headers)
    return headers


# Sentinel for the ``timeout`` argument of :func:`open_server_client`. ``None``
# is a meaningful httpx value ("disable timeout"), so it can't stand in for
# "unset". When the caller passes nothing we omit ``timeout`` entirely and let
# httpx apply its own default, rather than silently changing it.
_TIMEOUT_UNSET: Any = object()


def open_server_client(
    server_url: str,
    *,
    auth: httpx.Auth | None = None,
    bearer_token: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: Any = _TIMEOUT_UNSET,
    follow_redirects: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    host_id: str | None = None,
    event_dispatcher: RunnerEventDispatcher | None = None,
) -> httpx.AsyncClient:
    """Open an :class:`httpx.AsyncClient` to an Omnigent server, keyed for routing.

    The one way to open a client to the server. It folds
    :func:`databricks_request_headers` in for you, so a request to a host-sharded
    mount automatically carries the org-id and slice-key routing headers (and any
    dev/test selectors) — and a request to an unsharded server carries none.
    Callers never reason about the deployment; a new server RPC opened through
    this factory is routed correctly by construction, which is why it exists
    rather than each site building headers by hand.

    :param server_url: The server base URL, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``. Both the client's
        ``base_url`` and the input to the routing-header builder.
    :param auth: An httpx ``Auth`` when the credential is minted per request
        (e.g. :class:`_RunnerDatabricksAuth`, which re-injects a fresh bearer and
        the routing headers on the OAuth-redirect retry). Mutually exclusive with
        *bearer_token* in practice: pass one or the other, not both.
    :param bearer_token: A static workspace bearer, folded in as
        ``Authorization``. Leave ``None`` when *auth* supplies the credential or
        there is none.
    :param headers: Extra request headers (e.g. the runner ``Origin`` sentinel).
        Merged *under* the routing headers, so routing always wins over a
        caller-supplied collision.
    :param timeout: An httpx timeout (``httpx.Timeout``, ``float``, or ``None``
        to disable). Omitted by default so httpx applies its own default rather
        than this factory silently overriding it.
    :param follow_redirects: Passed through to httpx. Defaults to ``False``
        (httpx's own default); callers relying on seeing a 3xx — e.g. an auth
        flow that re-mints on the Databricks Apps OAuth login redirect — keep it
        ``False``.
    :param transport: An httpx ``AsyncBaseTransport`` to substitute for the
        default network transport. Its one production-adjacent use is injecting a
        test transport (e.g. ``httpx.MockTransport``); ``None`` uses the default.
    :param host_id: The host a request is scoped to, forwarded to
        :func:`databricks_request_headers` (which emits it as the slice-key only
        on a host-sharded mount and otherwise falls back to the runner's own
        host_id). Pass it unconditionally when known.
    :returns: A configured :class:`httpx.AsyncClient`.
    """
    import httpx
    from omnigent_client._http import is_loopback_url

    # httpx.Headers is case-insensitive: a caller's "user-agent" is replaced, not duplicated.
    pinned = httpx.Headers(headers or {})
    pinned.update(
        databricks_request_headers(server_url, bearer_token=bearer_token, host_id=host_id)
    )
    from omnigent.session_host import SessionRoutingTransport, route_known_session_request

    trust_env = not is_loopback_url(server_url)
    kwargs: dict[str, Any] = {
        "event_hooks": {"request": [route_known_session_request]},
        "transport": SessionRoutingTransport(transport=transport, trust_env=trust_env),
    }
    if timeout is not _TIMEOUT_UNSET:
        kwargs["timeout"] = timeout
    if event_dispatcher is not None:
        from omnigent.runner.transports.ws_tunnel.event_delivery import TunnelEventClient

        return TunnelEventClient(
            event_dispatcher=event_dispatcher,
            base_url=server_url,
            headers=pinned,
            auth=auth,
            follow_redirects=follow_redirects,
            trust_env=trust_env,
            **kwargs,
        )
    return httpx.AsyncClient(
        base_url=server_url,
        headers=pinned,
        auth=auth,
        follow_redirects=follow_redirects,
        # A proxy cannot reach a loopback server, so local targets bypass it.
        trust_env=trust_env,
        **kwargs,
    )


def open_sdk_client(
    server_url: str,
    *,
    headers: dict[str, str] | None = None,
    auth: httpx.Auth | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> OmnigentClient:
    """Open the Python SDK client to an Omnigent server, routed like :func:`open_server_client`.

    Session requests go through :class:`~omnigent.session_host.SessionRoutingTransport`,
    so each reaches its session's host and recovers once from a ``wrong_replica``
    refusal. A rate-limited request is waited out and re-sent for up to a minute
    (:class:`~omnigent.sdk_rate_limit.RateLimitRetryTransport`). Every request carries
    :func:`databricks_request_headers`, so a client without *auth* still sends the
    default routing key and any configured selectors.

    :param server_url: The server base URL, e.g.
        ``"https://workspace.example.com/api/2.0/omnigent"``.
    :param headers: Headers sent on every request, e.g. the client ``User-Agent``.
        Merged under the routing headers, so routing wins a collision.
    :param auth: Optional per-request ``httpx.Auth``, e.g. the CLI's token refresher.
    :param transport: The network transport the routing wraps; ``None`` uses the
        default. Tests pass an ``httpx.MockTransport``.
    :returns: An :class:`omnigent_client.OmnigentClient`, to use as an async context manager.
    """
    import httpx
    from omnigent_client import OmnigentClient
    from omnigent_client._http import is_loopback_url

    from omnigent.sdk_rate_limit import RateLimitRetryTransport
    from omnigent.session_host import SessionRoutingTransport

    pinned = httpx.Headers(headers or {})
    pinned.update(databricks_request_headers(server_url))
    routing = SessionRoutingTransport(
        transport=transport, trust_env=not is_loopback_url(server_url)
    )
    return OmnigentClient(
        base_url=server_url,
        headers=dict(pinned),
        auth=auth,
        transport=RateLimitRetryTransport(routing),
    )


def clear_token(server_url: str) -> None:
    """Remove a stored token for a server.

    No-op if no token is stored or the file doesn't exist.

    :param server_url: The server URL, e.g.
        ``"http://localhost:6767"``.
    """
    path = _token_file_path()
    if not path.exists():
        return

    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return

    key = _normalize_server_url(server_url)
    if key in data:
        del data[key]
        _write_tokens_file(path, data)
