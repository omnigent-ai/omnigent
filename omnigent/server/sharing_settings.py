"""File-backed session-sharing settings for the OSS server.

Server-wide sharing policies default from env vars at boot but can be
overridden at runtime from the Settings → Sharing admin panel, each persisted to
a plaintext file in :func:`resolve_data_dir` (next to the ``admins`` roster) so
it survives restarts without a database migration and takes effect without a
redeploy:

- the sharing *mode* — ``OMNIGENT_SHARING_MODE`` → ``<data_dir>/sharing_mode``
  (``on`` / ``read_only`` / ``restricted_read_only`` / ``off``);
- whether *public* (anyone-with-the-link) read access may be granted —
  ``OMNIGENT_PUBLIC_SHARING`` → ``<data_dir>/public_sharing`` (``on`` / ``off``);
- the public permission ceiling: ``OMNIGENT_PUBLIC_SHARING_MAX_LEVEL`` →
  ``<data_dir>/public_sharing_max_level`` (``read`` / ``edit``, default read);
- which *new* sessions start public: ``OMNIGENT_DEFAULT_PUBLIC_SESSIONS`` →
  ``<data_dir>/default_public_sessions`` (``off`` / ``sandbox`` / ``all``).
- peer messaging: ``<data_dir>/peer_session_messaging`` (``on`` / ``off``,
  default on), limited by the deployment's orchestration and messaging flags.
- where **Add nested agent** may run → ``<data_dir>/sibling_session_destinations``
  (``current_host`` / ``current_host_or_new_sandbox`` / ``any_host``).

Missing sharing overrides fall back to the env-var default, as do empty,
unreadable, or unrecognized sharing values. Nested agent destinations use the
default only for an absent file; invalid or unreadable overrides restrict
creation to the current host. Sharing reads are mtime-cached; destination
restrictions are read fresh so cached permissions cannot outlive a read failure.
"""

from __future__ import annotations

import contextlib
import logging
import os
import tempfile
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from enum import Enum
from pathlib import Path
from typing import Any

from starlette.types import ASGIApp, Receive, Scope, Send

from omnigent.server.admin_list import resolve_data_dir
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_READ,
    SharingMode,
    level_rank,
    workspace_sharing_blocked,
)
from omnigent.server.feature_flags import Feature, FeatureFlags

logger = logging.getLogger(__name__)

_SHARING_MODE_FILE = "sharing_mode"
_PUBLIC_SHARING_FILE = "public_sharing"
_PUBLIC_SHARING_MAX_LEVEL_FILE = "public_sharing_max_level"
_DEFAULT_PUBLIC_SESSIONS_FILE = "default_public_sessions"
_PEER_SESSION_MESSAGING_FILE = "peer_session_messaging"
_SIBLING_SESSION_DESTINATIONS_FILE = "sibling_session_destinations"
# Public sharing is enabled unless a value explicitly says otherwise, so a typo
# or a stray value fails OPEN (never silently disables a working feature).
_PUBLIC_FALSY = ("0", "false", "no", "off")

# mtime cache keyed by absolute path → (mtime, stripped text). Keyed by path so a
# data-dir change (e.g. across tests) never reads through a stale entry.
# custom-lint: disable-next=workspace-scoped-cache -- keyed by filesystem path
_cache: dict[str, tuple[float, str]] = {}


def resolve_sharing_mode_path() -> Path:
    """Path of the file holding the admin sharing-mode override."""
    return resolve_data_dir() / _SHARING_MODE_FILE


def resolve_public_sharing_path() -> Path:
    """Path of the file holding the admin public-sharing override."""
    return resolve_data_dir() / _PUBLIC_SHARING_FILE


class PublicSharingMaxLevel(str, Enum):
    """Maximum effective public permission, independent of the sign-in provider."""

    READ = "read"
    EDIT = "edit"

    @property
    def level(self) -> int:
        return LEVEL_EDIT if self is PublicSharingMaxLevel.EDIT else LEVEL_READ

    @classmethod
    def coerce(cls, value: object) -> PublicSharingMaxLevel:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                pass
        return cls.READ


_public_sharing_max_level: ContextVar[Callable[[], PublicSharingMaxLevel]] = ContextVar(
    "public_sharing_max_level", default=lambda: PublicSharingMaxLevel.READ
)


def effective_public_level(level: int | None) -> int | None:
    """Apply the live ceiling outside the raw grant cache, including on open streams."""
    if level is None:
        return None
    # By rank: comment (5) sits below edit (2) despite its larger value.
    return min(level, _public_sharing_max_level.get()().level, key=level_rank)


@contextlib.contextmanager
def public_sharing_policy_scope(max_level: Callable[[], PublicSharingMaxLevel]) -> Iterator[None]:
    token = _public_sharing_max_level.set(max_level)
    try:
        yield
    finally:
        _public_sharing_max_level.reset(token)


class PublicSharingPolicyMiddleware:
    """Keep each application's live public policy in its request/task context."""

    def __init__(self, app: ASGIApp, max_level: Callable[[], PublicSharingMaxLevel]) -> None:
        self._app = app
        self._max_level = max_level

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with public_sharing_policy_scope(self._max_level):
            await self._app(scope, receive, send)


def resolve_default_public_sessions_path() -> Path:
    """Path of the file holding the admin default-public-sessions override."""
    return resolve_data_dir() / _DEFAULT_PUBLIC_SESSIONS_FILE


class DefaultPublicSessions(str, Enum):
    """Which newly created sessions get a public (anyone-with-the-link) read grant.

    - ``OFF``: every session starts private (the default).
    - ``SANDBOX``: sessions running in a server-managed cloud sandbox start
      public; sessions on a user's own machine stay private.
    - ``ALL``: every new session starts public.

    Only the creation default: owners can still revoke the public grant.
    """

    OFF = "off"
    SANDBOX = "sandbox"
    ALL = "all"

    @classmethod
    def coerce(cls, value: object) -> DefaultPublicSessions:
        """Map a value to a policy, failing closed to ``OFF`` (private) for
        anything unset or unrecognized so a typo never exposes sessions."""
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                pass
        return cls.OFF


class SiblingSessionDestinations(str, Enum):
    """Hosts a nested agent may target."""

    CURRENT_HOST = "current_host"
    CURRENT_HOST_OR_NEW_SANDBOX = "current_host_or_new_sandbox"
    ANY_HOST = "any_host"

    @classmethod
    def coerce(cls, value: object) -> SiblingSessionDestinations:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                pass
        return cls.CURRENT_HOST


def _read_override_text(
    path: Path, *, raise_errors: bool = False, use_cache: bool = True
) -> str | None:
    """mtime-cached read of an override file's stripped contents.

    Missing files return ``None``. Other storage errors also return ``None``
    unless ``raise_errors`` is set.
    """
    key = str(path)
    try:
        mtime = path.stat().st_mtime
        cached = _cache.get(key)
        if use_cache and cached is not None and cached[0] == mtime:
            return cached[1]
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except OSError:
        if raise_errors:
            raise
        return None
    _cache[key] = (mtime, raw)
    return raw


def _write_override_text(path: Path, value: str) -> None:
    """Persist an override atomically.

    Writes to a temp file in the data dir and ``os.replace``s it into place so a
    concurrent read never sees a half-written file. Invalidates the cache entry
    so the next read reflects the change.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value + "\n")
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    _cache.pop(str(path), None)


def read_sharing_mode_override() -> SharingMode | None:
    """Return the admin-set sharing-mode override, or ``None`` when unset.

    A missing/empty/unreadable file or an unrecognized value yields ``None`` —
    the caller then falls back to the env-var default rather than silently
    changing behavior.
    """
    raw = _read_override_text(resolve_sharing_mode_path())
    if not raw:
        return None
    try:
        return SharingMode(raw.lower())
    except ValueError:
        logger.warning("Ignoring unrecognized sharing_mode override %r", raw)
        return None


def write_sharing_mode_override(mode: SharingMode) -> None:
    """Persist the admin sharing-mode override atomically."""
    _write_override_text(resolve_sharing_mode_path(), mode.value)


def public_sharing_env_default() -> bool:
    """Boot default for public sharing from ``OMNIGENT_PUBLIC_SHARING``.

    Enabled unless the value is explicitly falsy (``0``/``false``/``no``/``off``,
    case-insensitive); unset or unrecognized fails open to enabled.
    """
    raw = os.environ.get("OMNIGENT_PUBLIC_SHARING")
    if not raw or not raw.strip():
        return True
    return raw.strip().lower() not in _PUBLIC_FALSY


def read_public_sharing_override() -> bool | None:
    """Return the admin-set public-sharing override, or ``None`` when unset.

    ``True``/``False`` reflect a recorded ``on``/``off``; a missing/empty file
    yields ``None`` so the caller falls back to the env-var default.
    """
    raw = _read_override_text(resolve_public_sharing_path())
    if raw is None or raw == "":
        return None
    return raw.lower() not in _PUBLIC_FALSY


def write_public_sharing_override(enabled: bool) -> None:
    """Persist the admin public-sharing override atomically."""
    _write_override_text(resolve_public_sharing_path(), "on" if enabled else "off")


def peer_session_messaging_available(flags: FeatureFlags) -> bool:
    """Whether the deployment permits admins to enable peer messaging."""
    return flags.enabled(Feature.SESSION_ORCHESTRATION) and flags.enabled(
        Feature.PEER_SESSION_MESSAGING
    )


def peer_session_messaging_enabled(flags: FeatureFlags) -> bool:
    """Apply the live admin setting within the deployment's limits."""
    if not peer_session_messaging_available(flags):
        return False
    try:
        raw = _read_override_text(
            resolve_data_dir() / _PEER_SESSION_MESSAGING_FILE, raise_errors=True
        )
    except OSError:
        logger.warning("Cannot read peer messaging setting; refusing messages", exc_info=True)
        return False
    # Invalid stored values must not restore messaging after an admin disabled it.
    return raw is None or raw.lower() == "on"


def write_peer_session_messaging_override(enabled: bool) -> None:
    """Persist the admin messaging setting atomically."""
    _write_override_text(
        resolve_data_dir() / _PEER_SESSION_MESSAGING_FILE, "on" if enabled else "off"
    )


def public_sharing_max_level_env_default() -> PublicSharingMaxLevel:
    return PublicSharingMaxLevel.coerce(os.environ.get("OMNIGENT_PUBLIC_SHARING_MAX_LEVEL"))


def read_public_sharing_max_level_override() -> PublicSharingMaxLevel | None:
    raw = _read_override_text(resolve_data_dir() / _PUBLIC_SHARING_MAX_LEVEL_FILE)
    # Invalid overrides must not restore a more permissive boot default.
    return PublicSharingMaxLevel.coerce(raw) if raw is not None else None


def write_public_sharing_max_level_override(level: PublicSharingMaxLevel) -> None:
    _write_override_text(resolve_data_dir() / _PUBLIC_SHARING_MAX_LEVEL_FILE, level.value)


def default_public_sessions_env_default() -> DefaultPublicSessions:
    """Boot default from ``OMNIGENT_DEFAULT_PUBLIC_SESSIONS`` (``off`` if unset)."""
    return DefaultPublicSessions.coerce(os.environ.get("OMNIGENT_DEFAULT_PUBLIC_SESSIONS"))


def read_default_public_sessions_override() -> DefaultPublicSessions | None:
    """Return the admin-set default-public-sessions override, or ``None`` when unset.

    Unlike the other overrides, an unrecognized value resolves to ``OFF`` rather
    than falling back to the env-var default: a corrupted or hand-edited file
    must never restore a more permissive boot default.
    """
    raw = _read_override_text(resolve_default_public_sessions_path())
    if not raw:
        return None
    try:
        return DefaultPublicSessions(raw.lower())
    except ValueError:
        logger.warning("Unrecognized default_public_sessions override %r; using off", raw)
        return DefaultPublicSessions.OFF


def write_default_public_sessions_override(policy: DefaultPublicSessions) -> None:
    """Persist the admin default-public-sessions override atomically."""
    _write_override_text(resolve_default_public_sessions_path(), policy.value)


def read_sibling_session_destinations_override() -> SiblingSessionDestinations | None:
    try:
        raw = _read_override_text(
            resolve_data_dir() / _SIBLING_SESSION_DESTINATIONS_FILE,
            raise_errors=True,
            use_cache=False,
        )
    except (OSError, UnicodeError):
        logger.warning(
            "Could not read nested agent destinations; using current_host", exc_info=True
        )
        return SiblingSessionDestinations.CURRENT_HOST
    if raw is None:
        return None
    try:
        return SiblingSessionDestinations(raw.lower())
    except ValueError:
        logger.warning(
            "Unrecognized sibling_session_destinations override %r; using current_host", raw
        )
        return SiblingSessionDestinations.CURRENT_HOST


def write_sibling_session_destinations_override(policy: SiblingSessionDestinations) -> None:
    _write_override_text(resolve_data_dir() / _SIBLING_SESSION_DESTINATIONS_FILE, policy.value)


def default_public_policy(state: Any) -> DefaultPublicSessions:
    """The live default-public policy off ``app.state`` (``OFF`` when unwired)."""
    return DefaultPublicSessions.coerce(
        getattr(state, "default_public_sessions", lambda: DefaultPublicSessions.OFF)()
    )


def host_is_managed_sandbox(host_registry: Any, host_id: str | None) -> bool:
    """Whether ``host_id`` is currently connected as a server-provisioned sandbox.

    Keys on the live connection's launch-token provenance, not a persisted
    ``sandbox_provider`` marker: an owner can reconnect their own machine on a
    managed host's id under ordinary login, which keeps the marker but is not a
    sandbox. A genuine sandbox proves itself with its launch token on every
    connect. Lets a session started on an already-running sandbox count as a
    sandbox session, not just one that requested a fresh sandbox.
    """
    if host_registry is None or host_id is None:
        return False
    conn = host_registry.get(host_id)
    return conn is not None and bool(getattr(conn, "registered_with_managed_token", False))


def new_session_starts_public(state: Any, *, managed: bool, workspace: str | None) -> bool:
    """Whether a just-created session should get the default ``__public__`` grant.

    Combines the default-public policy with the grant gates a manual share would
    hit (sharing mode, public-access switch, restricted workspaces), so the
    default never creates a grant an owner could not create by hand. ``state``
    is ``app.state``; ``getattr`` defaults cover hand-built test apps.
    """
    policy = default_public_policy(state)
    if policy is DefaultPublicSessions.OFF:
        return False
    if policy is DefaultPublicSessions.SANDBOX and not managed:
        return False
    mode = getattr(state, "sharing_mode", lambda: SharingMode.ON)()
    if mode == SharingMode.OFF or not getattr(state, "public_sharing", lambda: True)():
        return False
    if mode != SharingMode.RESTRICTED_READ_ONLY:
        return True
    if workspace:
        return not workspace_sharing_blocked(workspace)
    # Unknown cwd (a fork, or a create that binds later): nothing re-checks the
    # grant at bind time, so fail closed. Server-provisioned sandboxes are exempt;
    # the server picks their cwd inside a disposable container.
    return managed
