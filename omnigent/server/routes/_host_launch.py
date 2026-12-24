"""Ownership-checked resolution for host runner launches.

Two routes spawn a runner subprocess on a user's host machine and
bind it to a session: ``POST /v1/sessions`` (inline host launch) and
``POST /v1/hosts/{host_id}/runners``. A runner executes arbitrary
tools (shell, file I/O) on the host as that host's user, so a launch
must be authorized against BOTH the host and the session:

- the caller must own the target host (else they could run code on
  another user's machine — cross-user RCE), and
- the caller must own the target session (else they could bind their
  runner to another user's session, or another user's host to their
  session — cross-user hijack / data theft).

Centralizing the checks here keeps the two call sites from drifting
(the original bug was each site enforcing a different subset).
"""

from __future__ import annotations

import functools
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import HTTPException, Request

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.bundles import read_host_once
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.permissions import check_session_access
from omnigent.stores import ConversationStore
from omnigent.stores.host_store import Host, HostStore, host_is_live
from omnigent.stores.permission_store import PermissionStore

if TYPE_CHECKING:
    from omnigent.server.sandbox_profiles import SandboxProfileCatalog

_logger = logging.getLogger(__name__)

LAUNCH_TIMEOUT_ENV_VAR = "OMNIGENT_HOST_LAUNCH_TIMEOUT_S"

# How long a launch waits for the host's result frame before the session is
# failed. A healthy launch only spawns a runner subprocess and answers in
# seconds, so this budget is slack for a busy machine — but a launch that does
# real set-up first (creating a container sandbox, pulling an image, starting
# the app the agent will test) legitimately needs longer, and going over the
# budget fails a session that nothing was actually wrong with. Deployments with
# that kind of set-up raise the bound via LAUNCH_TIMEOUT_ENV_VAR.
_DEFAULT_LAUNCH_TIMEOUT_S = 30.0

# Floor for the override: under a second no launch can answer, so a typo
# ("0", "0.05") would fail every launch rather than widen the budget.
_MIN_LAUNCH_TIMEOUT_S = 1.0

# Ceiling for the override: a launch that never answers must still fail, or
# the create request and its pending launch hang for the process lifetime.
_MAX_LAUNCH_TIMEOUT_S = 3600.0


@functools.cache
def resolve_launch_timeout_s() -> float:
    """Seconds a launch waits for the host's result (env override or default).

    Read from :data:`LAUNCH_TIMEOUT_ENV_VAR`, which both launch routes share so
    the two can't drift. A value that isn't a finite number between
    :data:`_MIN_LAUNCH_TIMEOUT_S` and :data:`_MAX_LAUNCH_TIMEOUT_S` is ignored
    with a warning rather than raised: this runs on the session-create path,
    where rejecting a malformed operator setting would turn one typo into
    every session failing to start.

    Cached, so the warning is logged once and the budget is fixed for the
    process lifetime; a change needs a server restart (tests call
    ``resolve_launch_timeout_s.cache_clear()``).

    :returns: The launch-result timeout in seconds.
    """
    raw = os.environ.get(LAUNCH_TIMEOUT_ENV_VAR)
    if raw is None or not raw.strip():
        return _DEFAULT_LAUNCH_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        _logger.warning(
            "%s must be a number of seconds, got %r — using %gs",
            LAUNCH_TIMEOUT_ENV_VAR,
            raw,
            _DEFAULT_LAUNCH_TIMEOUT_S,
        )
        return _DEFAULT_LAUNCH_TIMEOUT_S
    # Also rejects the "nan" and "inf" that ``float()`` accepts.
    if not _MIN_LAUNCH_TIMEOUT_S <= value <= _MAX_LAUNCH_TIMEOUT_S:
        _logger.warning(
            "%s must be between %gs and %gs, got %r — using %gs",
            LAUNCH_TIMEOUT_ENV_VAR,
            _MIN_LAUNCH_TIMEOUT_S,
            _MAX_LAUNCH_TIMEOUT_S,
            raw,
            _DEFAULT_LAUNCH_TIMEOUT_S,
        )
        return _DEFAULT_LAUNCH_TIMEOUT_S
    return value


@dataclass
class HostLaunchTarget:
    """A host + session pair the caller is authorized to launch on.

    :param host: The persistent host record (owned by the caller).
    :param conn: The live host WebSocket connection on this replica,
        used to send the launch frame.
    :param conv: The session/conversation the runner will bind to.
    """

    host: Host
    conn: HostConnection
    conv: Conversation


def resolve_host_owner(
    *,
    user_id: str | None,
    host_id: str,
    host_store: HostStore,
    known_hosts: dict[str, Host | None] | None = None,
) -> Host:
    """
    Authorize that the caller owns a known host.

    Every route that reaches a host on the caller's behalf must pass
    this first so the owner check can't drift between them: the runner
    launch (via :func:`resolve_host_launch`) AND the session-create
    workspace probe, which sends a ``host.stat`` to the host. The
    original bug had that probe contacting another user's host before
    any ownership check. When ``user_id`` is ``None`` (auth disabled)
    the check is skipped, consistent with single-user/local behavior.

    :param user_id: Authenticated caller, e.g. ``"alice@example.com"``,
        or ``None`` when auth is disabled.
    :param host_id: Target host id, e.g. ``"host_a1b2c3d4..."``.
    :param host_store: Persistent host registrations.
    :param known_hosts: Request-scoped host rows already read, reused instead of a second read.
    :returns: The host record owned by the caller.
    :raises HTTPException: 404 if the host is unknown; 403 if it is
        owned by a different user.
    """
    return require_host_owner(read_host_once(host_store, host_id, known_hosts), user_id=user_id)


def require_host_owner(host: Host | None, *, user_id: str | None) -> Host:
    """Apply the same ownership check to single and batch-loaded hosts."""
    if host is None:
        raise HTTPException(status_code=404, detail="host not found")
    if user_id is not None and host.user_id != user_id:
        raise HTTPException(status_code=403, detail="not your host")
    return host


# Set by ``create_app(host_sharded=...)``. Process-wide because
# :func:`host_absent_error` runs deep in route helpers with no request to read
# ``app.state`` from.
_host_sharded = False


def configure_host_sharding(enabled: bool) -> None:
    """Record whether this deployment shards host traffic across replicas.

    :param enabled: ``True`` when replicas sit behind a router that keys host
        and runner tunnels by host_id, so a host absent from this replica's
        registry may be live on another one.
    """
    global _host_sharded
    _host_sharded = enabled


def _deployment_is_sharded() -> bool:
    """Return whether this deployment shards host traffic by host_id."""
    return _host_sharded


def routed_slice_key(request: Request) -> str | None:
    """Return the slice key that routed *request*, or ``None`` when unkeyed.

    Ingress reads the slice-key header and falls back to the ``omnigent_slice_key``
    query parameter when the header is empty.

    :param request: The inbound request.
    :returns: The key, e.g. ``"a1b2c3d4..."``, or ``None``.
    """
    return (
        request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        or request.query_params.get("omnigent_slice_key")
        or None
    )


# Freshness window the deployment configured for host liveness
# (``create_app(host_liveness_ttl_s=...)``). Registered process-wide because the
# classifier below runs deep in route helpers with no request to read app.state
# from; ``None`` means the module default.
_host_liveness_ttl_resolver: Callable[[], float] | None = None


def configure_host_liveness_ttl(resolver: Callable[[], float] | None) -> None:
    """Register the deployment's host-liveness window (``None`` resets it)."""
    global _host_liveness_ttl_resolver
    _host_liveness_ttl_resolver = resolver


def resolve_host_liveness_window_s(resolver: Callable[[], float] | None) -> int | None:
    """Read a host-liveness window hook, validated.

    Every reader of ``create_app(host_liveness_ttl_s=...)`` goes through here, so
    they agree on one window. A hook that raises, or returns a value that is not
    positive after ``int()`` or is too large for a float, logs a warning and counts
    as unset, so a bad hook can't fail a request or stop the ping loop. Set the
    window only through ``create_app``: it registers the hook on ``app.state`` and
    process-wide (:func:`configure_host_liveness_ttl`), so a hook assigned to
    ``app.state`` afterwards wouldn't reach the process-wide readers.

    :param resolver: The deployment's hook, e.g. ``app.state.host_liveness_ttl_s``,
        or ``None`` when unset.
    :returns: The window in seconds, e.g. ``180``, or ``None`` for the module
        default (:data:`~omnigent.stores.host_store.HOST_LIVENESS_TTL_S`).
    """
    if resolver is None:
        return None
    try:
        ttl_s = int(resolver())
    except Exception:  # A deployment hook must not fail a request or the ping loop.
        _logger.warning("host_liveness_ttl_s raised; using the default", exc_info=True)
        return None
    if ttl_s <= 0 or ttl_s > sys.float_info.max:  # The ping cadence halves it as a float.
        _logger.warning("host_liveness_ttl_s returned %r; using the default", ttl_s)
        return None
    return ttl_s


def host_liveness_ttl_s() -> int | None:
    """The configured host-liveness window in seconds, or ``None`` for the default."""
    return resolve_host_liveness_window_s(_host_liveness_ttl_resolver)


def host_absent_error(
    host: Host, *, sharded: bool | None = None, ttl_s: int | None = None
) -> OmnigentError:
    """Classify a "host not on this replica" miss for a host-scoped route.

    Every route that reaches a host over its live tunnel looks it up in the
    local (this-replica) ``HostRegistry``. When replicas are sharded by host, a
    request keyed to ``host_id`` can land on a replica that doesn't hold the
    tunnel — the same wrong-replica case ``RunnerRouter`` handles for runner
    dispatch. Tell the two apart from the host record the caller already loaded:

    - **sharded** deployment and still **live** (online + fresh heartbeat) → up
      on some replica, just not here → :class:`WrongReplicaError` (400) so the
      client re-addresses with the slice key the response names.
    - otherwise → genuinely unreachable here → ``CONFLICT`` (409).

    On a single-replica deployment the local registry is authoritative: an
    absent host is unreachable, full stop. Claiming ``WRONG_REPLICA`` there is a
    lie the client can't satisfy — there is no other replica to re-address to,
    so a stale-but-``online`` DB row (a host that went away without a clean
    ``set_offline`` — version swap, crash) would drive an endless 400 poll loop.
    So ``WRONG_REPLICA`` is emitted only when the deployment is actually sharded.

    :param host: The host's persistent record (owner-checked by the caller).
    :param sharded: Whether this deployment shards by host_id. Defaults to the
        deployment's setting (:func:`configure_host_sharding`); overridable for
        tests.
    :param ttl_s: Liveness window; defaults to the deployment's configured one
        (:func:`host_liveness_ttl_s`) so this agrees with the host list, which
        uses the same window.
    :returns: The ``OmnigentError`` to raise; the global handler maps its code
        to the HTTP status and the ``{"error": {"code": ...}}`` body the
        client's re-address matches on.
    """
    if sharded is None:
        sharded = _deployment_is_sharded()
    if ttl_s is None:
        ttl_s = host_liveness_ttl_s()
    if sharded and host_is_live(host, ttl_s=ttl_s):
        return WrongReplicaError("host is on another replica", host_id=host.host_id)
    return OmnigentError("host is offline", code=ErrorCode.CONFLICT)


def resolve_host_launch(
    *,
    user_id: str | None,
    host_id: str,
    session_id: str,
    host_store: HostStore,
    host_registry: HostRegistry,
    conversation_store: ConversationStore,
    permission_store: PermissionStore | None,
    conversation: Conversation | None = None,
    sandbox_profiles: SandboxProfileCatalog | None = None,
) -> HostLaunchTarget:
    """
    Resolve and authorize a host runner launch.

    Verifies the host exists, is owned by the caller, and is online,
    and that the caller owns the target session, before any runner is
    spawned. When ``user_id`` is ``None`` (auth disabled) the host-owner
    check is skipped; when ``permission_store`` is ``None`` (auth
    disabled) the session-owner check is skipped — both consistent with
    the single-user/local deployment behavior elsewhere.

    :param user_id: Authenticated caller, e.g. ``"alice@example.com"``,
        or ``None`` when auth is disabled.
    :param host_id: Target host id, e.g. ``"host_a1b2c3d4..."``.
    :param session_id: Session to bind the runner to, e.g.
        ``"conv_abc123"``.
    :param host_store: Persistent host registrations.
    :param host_registry: In-memory live host connections (this replica).
    :param conversation_store: Conversation lookups (also used by the
        session-access check for sub-agent parent delegation).
    :param permission_store: Session permission store, or ``None`` to
        skip the session-owner check (auth disabled).
    :param conversation: Optional authoritative row already loaded for the
        target session. Its id must match ``session_id``.
    :returns: A :class:`HostLaunchTarget` with the validated host,
        connection, and conversation.
    :raises HTTPException: 404 if the host or session is missing (or the
        session is not owned by the caller — 404, not 403, so other
        users' sessions aren't enumerable); 403 if the host is owned by
        a different user.
    :raises OmnigentError: 409 (CONFLICT) if the host is genuinely offline,
        or 400 (WRONG_REPLICA) if it is live but its tunnel is on another
        replica (a wrong-replica landing — the caller re-addresses keyless).
    """
    host = resolve_host_owner(
        user_id=user_id,
        host_id=host_id,
        host_store=host_store,
    )

    conn = host_registry.get(host_id)
    if conn is None:
        raise host_absent_error(host)

    if conversation is not None and conversation.id != session_id:
        raise HTTPException(status_code=404, detail="session not found")
    conv = conversation or conversation_store.get_conversation(session_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="session not found")

    # A runner executes tools as the session's driver, so only the
    # session owner may bind one. A non-owner has no owner-level grant
    # and is rejected. 404 (not 403) avoids leaking the existence of
    # other users' sessions.
    if permission_store is not None:
        allowed = check_session_access(
            user_id,
            session_id,
            LEVEL_OWNER,
            permission_store,
            conversation_store,
            conversation=conv,
        )
        if not allowed:
            raise HTTPException(status_code=404, detail="session not found")

    if sandbox_profiles is not None:
        sandbox_profiles.require_session_host(
            session_id,
            host_id,
            bind=False,
            sandbox_provider=host.sandbox_provider,
            user_id=host.user_id,
            host=host,
        )

    return HostLaunchTarget(host=host, conn=conn, conv=conv)
