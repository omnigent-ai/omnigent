"""Persistent background local Omnigent server lifecycle.

When ``run`` / ``claude`` / ``codex`` are invoked without a
``--server`` URL, the work happens against a server that lives on *this*
machine. Rather than a command-scoped server torn down on exit, that
server is detached, shared, and reused across invocations — tracked by a
pidfile like the connect daemon — so the Web UI stays reachable after the
command exits and a second invocation reuses the same server + state.

These helpers live under ``omnigent/host/`` (not ``cli.py``) so the
connect daemon can import and own the server's lifecycle: the daemon is
the only process that starts the local server, and the CLI discovers its
URL via the pidfile this module writes. The module deliberately avoids
importing ``cli.py`` to keep that dependency direction clean.
"""

from __future__ import annotations

import contextlib
import ipaddress
import json
import logging
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click
import psutil  # type: ignore[import-untyped]

from omnigent.config import global_config_path
from omnigent.inner import _proc
from omnigent.process_logging import (
    PROCESS_LOG_FILE_ENV_VAR,
    child_logging_popen_kwargs,
    open_process_log_file,
)
from omnigent.server_listener import spawn_server_process
from omnigent.telemetry.request_headers import client_identity_headers

_logger = logging.getLogger(__name__)

_LOCAL_SERVER_READY_TIMEOUT_SECONDS = 45.0

# Hard cap on waiting for a server that outlived the ready timeout with its
# process still alive. A first boot (cold imports + DB migrations) has taken
# ~40s in the wild; adopting a slow boot beats failing a server that is
# seconds from healthy — and then leaking it.
_LOCAL_SERVER_BOOT_CEILING_SECONDS = 120.0

# Max seconds to wait for a bind-race-doomed server child's natural
# EADDRINUSE exit before the terminate backstop. Matches the readiness
# budget, which a full child boot (cold imports + DB migrations + bind)
# is known to fit inside.
_DOOMED_CHILD_EXIT_GRACE_S = _LOCAL_SERVER_READY_TIMEOUT_SECONDS


class LocalServerStartupError(click.ClickException):
    """
    The background local Omnigent server failed to start or become ready.

    A dedicated :class:`click.ClickException` subclass so the top-level CLI
    can tell a server-startup failure apart from a stale-host tunnel
    rejection: the real cause (a missing dependency, a port conflict, a
    schema mismatch) lives in the server log, and ``omnigent stop`` cannot
    fix it. The class-level marker (read by
    :func:`omnigent.cli_diagnostics.suppresses_recovery_hint`) suppresses
    the otherwise-misleading stale-host recovery hint. Kept a
    ``ClickException`` so existing ``except click.ClickException`` handlers
    (e.g. in :func:`ensure_local_omnigent_server`) still catch it and its
    exit-code / ``show()`` behavior is unchanged.
    """

    #: Read duck-typed by ``cli_diagnostics.suppresses_recovery_hint`` — see
    #: ``cli_diagnostics.SUPPRESS_RECOVERY_HINT_ATTR``.
    omnigent_suppress_recovery_hint = True


def _local_data_dir() -> Path:
    """Return the local runtime data dir (db, artifacts, logs, pidfile).

    Honors ``OMNIGENT_DATA_DIR`` (the purpose-built data-isolation knob),
    else ``~/.omnigent``. This lets a checkout/worktree isolate its local
    runtime DB: two worktrees otherwise share ``~/.omnigent/chat.db``, and
    if their Alembic heads have diverged the shared DB can't migrate and the
    daemon-backed local server fails to boot ("schema is out of date").

    Must stay in lock-step with :func:`omnigent.chat._omnigent_persistent_dir`:
    the local server's DB lives here and ``omnigent run`` resolves the
    resume DB there, so the two MUST agree. ``OMNIGENT_CONFIG_HOME`` is
    deliberately NOT consulted — it isolates *config* (``config.yaml``) only;
    overloading it to move the DB breaks HOME-based data isolation (e.g. the
    resumption e2e tests, which set ``HOME`` to control the DB while
    inheriting a shared ``OMNIGENT_CONFIG_HOME``).

    :returns: The data directory path (callers create it lazily).
    """
    value = os.environ.get("OMNIGENT_DATA_DIR")
    if value:
        return Path(value).expanduser()
    return Path.home() / ".omnigent"


# Pidfile carrying the background local server's PID + port (two lines).
# Read back by the CLI to discover the daemon-started server's URL.
_LOCAL_SERVER_PID_PATH = _local_data_dir() / "local_server.pid"

# One ``<pid>.json`` (``{"pid": ..., "port": ...}``) per running dedicated
# loopback server (explicit --port, --database-uri or --artifact-location).
# Those stay out of the pidfile, so the daemon never reuses them, but the
# desktop shell reads these records to keep agent browser views off their ports.
_DEDICATED_SERVERS_DIR = _local_data_dir() / "dedicated_servers"

# Set on the server the daemon spawns: it passes explicit --port/--database-uri/
# --artifact-location but is tracked by the pidfile, so it writes no record.
DAEMON_SPAWNED_SERVER_ENV = "OMNIGENT_DAEMON_SPAWNED_SERVER"

# Sidecar carrying the config signature (resolved auth source) the
# running local server was spawned under. Reuse is gated on this so a
# config change (e.g. flipping OMNIGENT_AUTH_ENABLED) respawns the
# server instead of silently reusing one in the old auth mode.
_LOCAL_SERVER_SIG_PATH = _local_data_dir() / "local_server.sig"

# Sidecar carrying the absolute path of the background server's captured
# stdout/stderr log file (one line). Lets `server --background` / `server status`
# point at the exact ``logs/server/server-*.log`` even when reusing a
# server this invocation didn't spawn. Absent for a foreground
# ``omnigent server`` (its logs stream to the terminal, not a file).
_LOCAL_SERVER_LOG_REF_PATH = _local_data_dir() / "local_server.logpath"

# Sidecar carrying the normalized base path (one line, "" for root) the
# running local server was spawned under. Unlike the other signature inputs,
# this one is also read back on its own: `OMNIGENT_WEB_BASE_PATH` is set only
# by the specific invocation that chose it, so a later unrelated command
# (`omnigent run`, `connect`, ...) has no opinion on it and must fall back to
# this value rather than defaulting to root (see `_resolve_effective_base_path`).
_LOCAL_SERVER_BASE_PATH_PATH = _local_data_dir() / "local_server.base_path"


def _read_local_server_base_path() -> str:
    """Last resolved base path the running local server was spawned with.

    :returns: Normalized base path (``""`` or ``"/proxy/6767"``), or ``""``
        if the sidecar is absent (legacy server, root deployment, or no
        server) or unreadable.
    """
    try:
        return _LOCAL_SERVER_BASE_PATH_PATH.read_text().strip()
    except OSError:
        return ""


def _resolve_effective_base_path() -> str:
    """Resolve the base path this invocation implies, falling back to
    whatever the running server currently carries when unset.

    ``OMNIGENT_WEB_BASE_PATH`` is set only by the specific ``server
    --background --base-path`` (or foreground ``--base-path``) invocation
    that chose it. Every later, unrelated command has no opinion on it, so
    treating "unset" as "root" would make :func:`server_config_signature`
    see false drift on every such command and silently respawn a configured
    subpath server back to the origin root. Only an *explicit* different
    value should trigger a respawn.

    :returns: Normalized base path (``""`` or ``"/proxy/6767"``).
    """
    raw = os.environ.get("OMNIGENT_WEB_BASE_PATH")
    if raw is not None:
        return raw.strip().rstrip("/")
    return _read_local_server_base_path()


# Sidecar carrying the ``OMNIGENT_FRAME_ANCESTORS`` value the running local server was spawned
# with. Read back when a later invocation leaves the variable unset, so that invocation does not
# look like a change and respawn the server (see :func:`_resolve_effective_frame_ancestors`).
_LOCAL_SERVER_FRAME_ANCESTORS_PATH = _local_data_dir() / "local_server.frame_ancestors"


def _read_local_server_frame_ancestors() -> str:
    """Last resolved frame-ancestors value the running local server was spawned with.

    :returns: The stripped value, e.g. ``"https://*.github.dev"``, or ``""`` if the sidecar is
        absent (legacy server or no server), unreadable, or not valid UTF-8.
    """
    try:
        return _LOCAL_SERVER_FRAME_ANCESTORS_PATH.read_text().strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _resolve_effective_frame_ancestors() -> str:
    """Resolve the frame-ancestors value this invocation implies.

    An explicitly set ``OMNIGENT_FRAME_ANCESTORS``, including an empty one, is the invocation's
    choice. Unset means no opinion, so it falls back to what the running server carries, the same
    way :func:`_resolve_effective_base_path` treats the base path.

    :returns: The stripped frame-ancestors value, e.g. ``"https://*.github.dev"``.
    """
    raw = os.environ.get("OMNIGENT_FRAME_ANCESTORS")
    if raw is not None:
        # Stripped like the stored copy, so surrounding whitespace alone never reads as a change.
        return raw.strip()
    return _read_local_server_frame_ancestors()


def server_config_signature(
    *,
    include_features: bool = True,
    frame_ancestors: str | None = None,
    two_process: bool = False,
) -> str:
    """
    Compute a signature of the server-affecting config for one invocation.

    The daemon (in local mode) spawns the Omnigent server once and never
    re-reads its spawn config, so a reused server silently keeps the auth
    mode — and the *code* — it was born with. Stamping this signature lets
    reuse detect when a later invocation wants a *different* server (e.g.
    the user flips ``OMNIGENT_AUTH_ENABLED``, or upgrades the package) and
    respawn instead of serving the stale one.

    Covers the inputs that change server behavior at spawn time:

    * the resolved auth source — auth mode is baked at boot and cannot be
      reconfigured in place;
    * the enabled release-feature set — features are snapshotted at boot; and
    * custom session-title instructions — title metadata is configured at boot;
      and
    * the installed package version — a running server holds its code in
      memory, so after ``omni upgrade`` (or a manual ``uv tool upgrade``)
      the old process keeps serving pre-upgrade code until it is cycled.
      Folding the version in makes the next CLI command notice the drift
      and respawn the server on the new code through the existing
      config-drift path in :func:`ensure_local_omnigent_server` — no
      explicit restart required; and
    * the public base path (``OMNIGENT_WEB_BASE_PATH``): the mount prefix is
      baked into the served HTML and the strip middleware at boot, so a change
      (e.g. ``server --background --base-path``) must respawn to take effect.
      An invocation with no opinion on it (the env var unset) falls back to
      whatever the running server currently carries rather than root — see
      :func:`_resolve_effective_base_path` — so an unrelated command (a plain
      ``omnigent run``, ``connect``, ...) never looks like drift back to the
      origin root and silently drops a configured subpath; and
    * the web UI framing setting (``OMNIGENT_FRAME_ANCESTORS``): the server reads
      it at boot and sends it with every web UI HTML response, so a change must
      respawn to take effect. An invocation that leaves it unset falls back to
      the running server's sidecar, as the base path does.

    Deliberately narrow otherwise, so unrelated env churn does not force
    needless restarts.

    :param include_features: Include server release features. Remote host
        daemons connect to a separately managed server, so their signatures
        exclude local server features.
    :param frame_ancestors: Frame-ancestors value to sign instead of
        :func:`_resolve_effective_frame_ancestors`, for a server describing the value it
        booted with, e.g. ``"https://*.github.dev"``.
    :returns: A short hex digest, e.g. ``"3f9a1c2b4d5e6f70"``.
    """
    import hashlib
    import importlib.metadata

    from omnigent.server.auth import resolve_auth_source
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.server.server_config import session_title_instructions

    title_instructions = None
    if include_features:
        from omnigent.config import load_global_config

        title_instructions = session_title_instructions(load_global_config())

    try:
        version = importlib.metadata.version("omnigent")
    except importlib.metadata.PackageNotFoundError:
        # Running from a source tree with no registered distribution —
        # nothing to key version-drift on, so leave it out of the payload.
        version = ""

    base_path = _resolve_effective_base_path()
    if frame_ancestors is None:
        frame_ancestors = _resolve_effective_frame_ancestors()

    payload = json.dumps(
        {
            "auth": resolve_auth_source(),
            "base_path": base_path,
            "features": (resolve_feature_flags().enabled_names() if include_features else ()),
            "frame_ancestors": frame_ancestors,
            "session_title_instructions": title_instructions,
            "version": version,
        },
        sort_keys=True,
    )
    if include_features and two_process:
        payload += "\nserver-two-process"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _pid_alive(pid: int) -> bool:
    """Check whether a process with the given PID is running.

    A zombie (exited but not yet reaped) process still exists in the
    process table but has already terminated and can never be signalled,
    so it is reported as dead here. Otherwise a daemon whose parent never
    reaps it blocks ``host`` startup with "already running" and makes
    ``host stop --force`` fail forever.

    :param pid: Process ID to check.
    :returns: ``True`` if the process exists and is not a zombie.
    """
    try:
        return bool(psutil.Process(pid).status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        # Includes psutil.ZombieProcess (a NoSuchProcess subclass), raised
        # on platforms where a zombie's status cannot be queried at all.
        return False
    except psutil.AccessDenied:
        # The process exists but belongs to another user.
        return True


def _read_local_server_pid_file() -> tuple[int, int] | None:
    """Read the local server pidfile (two lines: PID and port).

    :returns: ``(pid, port)`` if well-formed, ``None`` otherwise.
    """
    if not _LOCAL_SERVER_PID_PATH.exists():
        return None
    try:
        lines = _LOCAL_SERVER_PID_PATH.read_text().strip().splitlines()
        if len(lines) < 2:
            return None
        return int(lines[0]), int(lines[1])
    except (ValueError, OSError):
        return None


def local_server_still_serves(server_url: str) -> bool:
    """Whether this data dir's recorded local server is alive on *server_url*'s port.

    Probe-free: a ``/health`` answer cannot tell our server from another data
    dir's server that took the port after ours exited. The daemon reconnects
    with the admin bearer token when this returns ``True``, so a live PID is
    not enough: the listener must be ours too
    (:func:`_reused_server_listener_is_ours`), since a dead server's PID can
    be reused while another local user takes the port.

    :param server_url: Loopback URL the daemon connected to, e.g.
        ``"http://127.0.0.1:6767"``.
    :returns: ``True`` while the pidfile names a live process on that port and
        the port's listener belongs to it.
    """
    from urllib.parse import urlsplit

    existing = _read_local_server_pid_file()
    if existing is None:
        return False
    pid, port = existing
    return (
        urlsplit(server_url).port == port
        and _pid_alive(pid)
        and _reused_server_listener_is_ours(port, pid)
    )


def local_url_has_foreign_listener(server_url: str) -> bool:
    """Whether a listener on *server_url*'s loopback port may belong to another user.

    Checked before the stored local token is sent to a URL a daemon recorded.
    An absent listener is not foreign: nothing receives the token, and the
    request just fails. A listener whose owner can't be read counts as foreign,
    since the token would otherwise go to an unidentified process.

    :param server_url: Loopback URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: ``True`` when a listener on the port is another uid's or unidentified.
    """
    from urllib.parse import urlsplit

    if os.environ.get(_REUSE_OWNER_CHECK_ENV_VAR, "1").strip() == "0":
        return False
    port = urlsplit(server_url).port
    if port is None:
        return False
    if sys.platform == "win32":
        pids = _windows_loopback_listener_pids(port)
        if pids is None:
            return True
        return bool(pids) and _windows_listener_ownership(port) is not True
    uids = _loopback_listener_uids(port)
    if uids is None:
        return True
    return bool(uids) and uids != {os.getuid()}


def local_url_is_recorded_server(server_url: str) -> bool:
    """Whether *server_url* addresses this data dir's pidfile-recorded local server.

    The recorded server listens on loopback at the pidfile's port, so a loopback host on that port
    matches. The recorded PID need not be alive: a dead server's port is the one another user can
    take.

    :param server_url: A server URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: ``True`` when the URL's host is loopback and its port is the pidfile's.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(server_url)
        host, port = parts.hostname, parts.port
    except ValueError:
        return False
    if host is None or port is None:
        return False
    if host != "localhost" and not host.endswith(".localhost"):
        try:
            if not ipaddress.ip_address(host).is_loopback:
                return False
        except ValueError:
            return False
    existing = _read_local_server_pid_file()
    return existing is not None and existing[1] == port


def local_server_url_if_healthy() -> str | None:
    """Return the URL of a live, reused local server, else ``None``.

    A pidfile alone is not trusted: the recorded PID must still be alive,
    the listener on the recorded port must be ours
    (:func:`_reused_server_listener_is_ours`), AND the server must answer
    ``/health`` there. A stale
    or half-dead entry returns ``None`` so the caller spawns a fresh one.

    This is config-agnostic on purpose — it answers "is a local server
    reachable?" for URL discovery. Config-signature gating lives in
    :func:`ensure_local_omnigent_server`, the one place that decides reuse.

    :returns: ``"http://127.0.0.1:<port>"`` when reusable, else ``None``.
    """
    import httpx

    existing = _read_local_server_pid_file()
    if existing is None:
        return None
    pid, port = existing
    if not _pid_alive(pid):
        return None
    # A live recorded PID does not mean the recorded port is still ours: if
    # the server died, its PID can be reused and any local user can take the
    # port, and callers send the admin bearer token to whatever answers here.
    # Check the listener's owner before anything is sent to it.
    if not _reused_server_listener_is_ours(port, pid):
        return None
    base_url = f"http://127.0.0.1:{port}"
    try:
        resp = httpx.get(
            f"{base_url}/health", headers=client_identity_headers(), timeout=2.0, trust_env=False
        )
    except httpx.HTTPError:
        return None
    if resp.status_code == 200:
        return base_url
    return None


# Set to "0" to trust a pidfile-recorded server on a live PID plus /health alone, as before the
# listener-owner check. The daemon reads it from its own environment, so set it before the daemon
# starts.
_REUSE_OWNER_CHECK_ENV_VAR = "OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK"

_PROC_NET_TCP_PATHS = ("/proc/net/tcp", "/proc/net/tcp6")

# ``st`` column value of a listening socket in /proc/net/tcp{,6}.
_PROC_NET_TCP_LISTEN = "0A"


def _reused_server_listener_is_ours(port: int, pid: int) -> bool:
    """Whether the listener on loopback *port* belongs to this user's recorded server.

    On Linux every socket that can accept a connection to ``127.0.0.1:port``
    must be owned by our uid, read from ``/proc/net/tcp{,6}`` (which, unlike
    ``lsof``, also lists other users' sockets). On Windows every such socket's
    process must run as the current user (:func:`_windows_listener_ownership`).
    Elsewhere the recorded *pid* must hold the listening socket (psutil). A
    mismatch is logged whatever the kill switch says.

    :param port: Loopback port from the pidfile, e.g. ``6767``.
    :param pid: Server PID from the pidfile.
    :returns: ``True`` when the listener is ours, or the check is switched off.
    """
    owned = _listener_ownership(port, pid)
    if owned:
        return True
    _logger.warning(
        "Not reusing the recorded local server on port %d (recorded pid %d): %s",
        port,
        pid,
        "the listener is not this user's"
        if owned is False
        else "the listener could not be verified",
    )
    return os.environ.get(_REUSE_OWNER_CHECK_ENV_VAR, "1").strip() == "0"


def _listener_ownership(port: int, pid: int) -> bool | None:
    """Whether the loopback listener on *port* is the recorded server *pid*'s.

    :param port: Loopback port from the pidfile, e.g. ``6767``.
    :param pid: Server PID from the pidfile.
    :returns: ``True`` when ours, ``False`` when another uid or process holds
        the port (or nothing listens), and ``None`` when the owner can't be
        read at all.
    """
    uids = _loopback_listener_uids(port)
    if uids is not None:
        return uids == {os.getuid()}
    if sys.platform == "win32":
        return _windows_listener_ownership(port)
    return _pid_listens_on_port(pid, port)


def _windows_loopback_listener_pids(port: int) -> set[int] | None:
    """Return the pids of the TCP sockets that can accept ``127.0.0.1:port``, via psutil.

    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: The pids (empty when nothing listens), or ``None`` when the table
        can't be read or a listener's pid isn't reported.
    """
    listeners = _windows_loopback_listeners(port)
    if listeners is None:
        return None
    ipv4_pids, ipv6_wildcard_pids = listeners
    return ipv4_pids | ipv6_wildcard_pids


def _windows_loopback_listeners(port: int) -> tuple[set[int], set[int]] | None:
    """Return the pids of the sockets that can accept ``127.0.0.1:port``, split by family.

    Windows has no ``/proc/net/tcp``, but its TCP table names the owning pid of
    every socket, including other users'. A ``::`` listener is kept apart because
    it may be IPv6-only, which the table doesn't show.

    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: ``(ipv4_pids, ipv6_wildcard_pids)``, or ``None`` when the table
        can't be read or a listener's pid isn't reported.
    """
    try:
        connections = psutil.net_connections(kind="tcp")
    except psutil.Error:
        return None
    ipv4_pids: set[int] = set()
    ipv6_wildcard_pids: set[int] = set()
    for conn in connections:
        if conn.status != psutil.CONN_LISTEN or not conn.laddr or conn.laddr.port != port:
            continue
        try:
            addr = ipaddress.ip_address(conn.laddr.ip.split("%", 1)[0])
        except ValueError:
            continue
        if not _accepts_ipv4_loopback(addr):
            continue
        if conn.pid is None:
            return None
        if isinstance(addr, ipaddress.IPv6Address) and addr.is_unspecified:
            ipv6_wildcard_pids.add(conn.pid)
        else:
            ipv4_pids.add(conn.pid)
    return ipv4_pids, ipv6_wildcard_pids


def _windows_listeners_beside_ours(
    listeners: tuple[set[int], set[int]], is_ours: Callable[[int], bool]
) -> set[int]:
    """Return the listener pids that could take ``127.0.0.1`` traffic from ours.

    As on Linux, an IPv6-only ``::`` listener can share the port with an IPv4 one
    and cannot take ``127.0.0.1`` traffic, so once one of our IPv4 listeners holds
    the port, ``::`` listeners are left out; a dual-stack one could not have bound
    beside it.

    :param listeners: ``(ipv4_pids, ipv6_wildcard_pids)`` from
        :func:`_windows_loopback_listeners`.
    :param is_ours: Whether a listener pid is ours.
    :returns: The pids to check.
    """
    ipv4_pids, ipv6_wildcard_pids = listeners
    if any(is_ours(pid) for pid in ipv4_pids):
        return ipv4_pids
    return ipv4_pids | ipv6_wildcard_pids


def _windows_listener_ownership(port: int) -> bool | None:
    """Whether every listener that can accept ``127.0.0.1:port`` runs as the current user.

    The Windows counterpart of the uid check on Linux. A process another user
    owns usually can't be opened without admin rights, so its owner is unknown
    rather than assumed ours.

    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: ``True`` when ours, ``False`` when another user's or nothing
        listens, and ``None`` when an owner can't be read.
    """
    listeners = _windows_loopback_listeners(port)
    if listeners is None:
        return None
    try:
        current_user = psutil.Process().username()

        def runs_as_current_user(pid: int) -> bool:
            with contextlib.suppress(psutil.Error):
                return psutil.Process(pid).username() == current_user
            return False

        pids = _windows_listeners_beside_ours(listeners, runs_as_current_user)
        owners = {psutil.Process(pid).username() for pid in pids}
    except psutil.Error:
        return None
    return owners == {current_user}


def windows_loopback_listener_is_ours(port: int) -> bool:
    """Whether the listener that answers on ``127.0.0.1:port`` runs as this Windows user.

    The port is picked and released before the child binds it, so a just-started server
    is used only once its listener is confirmed as ours.

    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: ``True`` when every listener on the port is ours, or the owner check is off
        (``OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK=0``); ``False`` when a listener is another
        user's, nothing listens, or an owner can't be read.
    """
    if os.environ.get(_REUSE_OWNER_CHECK_ENV_VAR, "1").strip() == "0":
        return True
    return _windows_listener_ownership(port) is True


def _pid_listens_on_port(pid: int, port: int) -> bool | None:
    """Whether *pid* holds a listening TCP socket on *port*, via psutil.

    Unlike ``lsof``, this runs no subprocess and cannot pick another process
    that shares the port.

    :param pid: Recorded server PID.
    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: ``None`` when the process's sockets can't be read (another
        user's process, or it exited).
    """
    try:
        connections = psutil.Process(pid).net_connections(kind="tcp")
    except (psutil.AccessDenied, psutil.NoSuchProcess):
        return None
    return any(
        conn.status == psutil.CONN_LISTEN and conn.laddr and conn.laddr.port == port
        for conn in connections
    )


def _raise_if_recorded_server_unverifiable() -> None:
    """Refuse to start a second server while the recorded one can't be verified.

    A second server on the same data dir overwrites the pidfile and leaves the
    first running untracked, and the daemon then refuses every connect to the
    new one. Only a server that is ours and alive on this data dir is protected;
    a foreign or dead recorded PID is replaced as before.

    :raises LocalServerStartupError: When the recorded server is running but its
        listener cannot be verified.
    """
    existing = _read_local_server_pid_file()
    if existing is None:
        return
    pid, port = existing
    if not _pid_alive(pid) or not _process_uses_local_data_dir(pid):
        return
    if _listener_ownership(port, pid) is not None:
        return
    raise LocalServerStartupError(
        f"The local Omnigent server (pid {pid}) on port {port} is running, but its listener "
        "could not be verified, so no second server was started on this data directory. "
        "Run `omnigent stop` and retry, or set OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK=0 to "
        "reuse it without the check."
    )


def _loopback_listener_uids(port: int) -> set[int] | None:
    """Return the owner uids of the TCP sockets that can accept ``127.0.0.1:port``.

    Counts listeners on ``127.0.0.1``, ``0.0.0.0``, ``::`` and their
    IPv4-mapped forms, since a connection to ``127.0.0.1`` can land on any
    of them.

    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: The set of uids (empty when nothing listens), or ``None`` when
        ``/proc/net/tcp`` can't be read (non-Linux).
    """
    v4_uids: set[int] = set()
    wildcard_v6_uids: set[int] = set()
    readable = False
    for path in _PROC_NET_TCP_PATHS:
        try:
            with open(path, encoding="ascii") as fh:
                rows = fh.read().splitlines()[1:]
        except OSError:
            continue
        readable = True
        for row in rows:
            fields = row.split()
            if len(fields) < 8 or fields[3] != _PROC_NET_TCP_LISTEN:
                continue
            addr_hex, _, port_hex = fields[1].partition(":")
            try:
                if int(port_hex, 16) != port:
                    continue
                addr = _decode_proc_net_address(addr_hex)
                uid = int(fields[7])
            except ValueError:
                continue
            if isinstance(addr, ipaddress.IPv6Address) and addr.is_unspecified:
                wildcard_v6_uids.add(uid)
            elif _accepts_ipv4_loopback(addr):
                v4_uids.add(uid)
    if not readable:
        return _darwin_listener_uids(port) if sys.platform == "darwin" else None
    # An IPv6-only "::" listener can share the port with an IPv4 one and cannot take
    # 127.0.0.1 traffic, so a co-tenant could force refusals with one. Once our own IPv4
    # listener exists, a dual-stack "::" listener cannot have bound beside it.
    if os.getuid() in v4_uids:
        return v4_uids
    return v4_uids | wildcard_v6_uids


def _darwin_listener_uids(port: int) -> set[int] | None:
    """Return the owner uids of the loopback listeners on *port* on macOS.

    ``lsof`` run without root omits other users' sockets, so an empty ``lsof``
    result doesn't prove nothing listens. ``netstat`` lists every socket, so it
    decides whether anything listens, and a listener ``lsof`` can't attribute
    is unverifiable rather than absent.

    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: The owner uids (empty when nothing listens), or ``None`` when the
        owner can't be determined.
    """
    try:
        netstat = subprocess.run(
            ["netstat", "-an", "-p", "tcp"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
        lsof = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpu"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if netstat.returncode != 0:
        return None
    if not any(_netstat_line_listens_on(line, port) for line in netstat.stdout.splitlines()):
        return set()
    uids = {
        int(line[1:])
        for line in lsof.stdout.splitlines()
        if line.startswith("u") and line[1:].isdigit()
    }
    return uids or None


def _netstat_line_listens_on(line: str, port: int) -> bool:
    """Whether one macOS ``netstat -an -p tcp`` row is a LISTEN socket on *port*.

    :param line: A row, e.g. ``"tcp4 0 0 127.0.0.1.6767 *.* LISTEN"``.
    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: ``True`` for a LISTEN row whose local address ends in ``.<port>``.
    """
    fields = line.split()
    return (
        len(fields) >= 6
        and fields[0].startswith("tcp")
        and fields[5] == "LISTEN"
        and fields[3].rsplit(".", 1)[-1] == str(port)
    )


def _decode_proc_net_address(hex_addr: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Decode a ``/proc/net/tcp{,6}`` address, printed as host-order 32-bit words.

    :param hex_addr: e.g. ``"0100007F"`` (``127.0.0.1`` on little-endian).
    :returns: The address.
    :raises ValueError: If *hex_addr* is not a 4- or 16-byte hex address.
    """
    raw = bytes.fromhex(hex_addr)
    if len(raw) not in (4, 16):
        raise ValueError(hex_addr)
    words = [raw[i : i + 4] for i in range(0, len(raw), 4)]
    if sys.byteorder == "little":
        words = [word[::-1] for word in words]
    return ipaddress.ip_address(b"".join(words))


def _accepts_ipv4_loopback(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether a socket listening on *addr* can accept a connection to ``127.0.0.1``.

    :param addr: A listening socket's local address.
    :returns: ``True`` for loopback ``127.0.0.1``, the wildcard, and their
        IPv6 forms (``::`` may be dual-stack).
    """
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.is_unspecified:
            return True
        mapped = addr.ipv4_mapped
        if mapped is None:
            return False
        addr = mapped
    return addr.is_unspecified or addr == ipaddress.IPv4Address("127.0.0.1")


def local_server_base_path(server_url: str) -> str:
    """Base path our local managed server serves under, or ``""``.

    Returns the configured prefix (e.g. ``"/proxy/6767"``) only when
    *server_url* is this machine's local managed server (loopback host on the
    port recorded in the pidfile); ``""`` for a remote ``--server`` (whose own
    prefix is unknown here and must not inherit this machine's sidecar value)
    or an unconfigured/root local server.

    Browser-facing URLs for the local server must carry this prefix: the SPA
    (and its BrowserRouter basename) is served under it, so opening the bare
    root loads a shell whose router matches nothing and renders blank.

    Probe-free by design (reads only the pidfile and the env/sidecar): safe to
    call on hot paths such as ``conversation_url`` per printed/opened link.

    :param server_url: The server the CLI is about to open, e.g.
        ``"http://127.0.0.1:6767"`` or a remote ``--server`` URL.
    :returns: The prefix to append to a browser URL, or ``""``.
    """
    from urllib.parse import urlsplit

    existing = _read_local_server_pid_file()
    if existing is None:
        return ""
    _pid, port = existing
    parsed = urlsplit(server_url)
    if parsed.hostname in ("127.0.0.1", "localhost", "::1") and parsed.port == port:
        return _resolve_effective_base_path()
    return ""


def _write_local_server_record(
    pid: int,
    port: int,
    sig: str,
    base_path: str,
    frame_ancestors: str = "",
    log_path: Path | None = None,
) -> None:
    """Write the pidfile + config-signature sidecars for the canonical server.

    The single writer for all four files so the daemon-spawn and foreground
    (``omnigent server``) registration paths stay symmetric: a server
    that advertises itself in the pidfile ALWAYS stamps a matching sig,
    so reuse-matching in :func:`ensure_local_omnigent_server` can't spuriously
    fail and respawn. Stamp the sig first; the pidfile is what reuse keys
    on, so it must never exist without its sig.

    :param pid: PID to record as the canonical local server.
    :param port: Loopback port the server bound, e.g. ``6767``.
    :param sig: Config signature from :func:`server_config_signature`.
    :param base_path: Normalized base path this spawn resolved to (from
        :func:`_resolve_effective_base_path`), persisted so a later
        invocation with no opinion of its own falls back to it instead of
        assuming root.
    :param frame_ancestors: Frame-ancestors value this spawn resolved to (from
        :func:`_resolve_effective_frame_ancestors`), persisted for the same reason as
        ``base_path``.
    :param log_path: Absolute path of the spawned server's captured log file,
        e.g. ``Path("/Users/alice/.omnigent/logs/server/server-ab12cd.log")``.
        ``None`` for a foreground server whose logs stream to the terminal —
        any stale log-ref sidecar is then removed so status never reports a
        log file that doesn't apply to the running server.
    """
    _LOCAL_SERVER_PID_PATH.parent.mkdir(parents=True, exist_ok=True)
    # Write each file atomically (temp + os.replace) so a concurrent
    # connect/run reader never observes a half-written record — a torn read
    # would parse as malformed and trigger a needless respawn. Sig first:
    # both replaces are individually atomic, so once the pidfile (what reuse
    # keys on) appears, its sig is already fully in place.
    _atomic_write(_LOCAL_SERVER_SIG_PATH, f"{sig}\n")
    _atomic_write(_LOCAL_SERVER_BASE_PATH_PATH, f"{base_path}\n")
    _atomic_write(_LOCAL_SERVER_FRAME_ANCESTORS_PATH, f"{frame_ancestors}\n")
    if log_path is not None:
        _atomic_write(_LOCAL_SERVER_LOG_REF_PATH, f"{log_path}\n")
    else:
        with contextlib.suppress(OSError):
            _LOCAL_SERVER_LOG_REF_PATH.unlink()
    _atomic_write(_LOCAL_SERVER_PID_PATH, f"{pid}\n{port}\n")


def _read_local_server_log_path() -> Path | None:
    """Read the running local server's captured-log path from its sidecar.

    :returns: The absolute log path the background server writes to, e.g.
        ``Path("/Users/alice/.omnigent/logs/server/server-ab12cd.log")``, or
        ``None`` when the sidecar is absent (foreground server, legacy
        record, or no server) or unreadable.
    """
    try:
        text = _LOCAL_SERVER_LOG_REF_PATH.read_text().strip()
    except OSError:
        return None
    return Path(text) if text else None


def _atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically via a same-dir temp + replace.

    :param path: Destination file, e.g. ``~/.omnigent/local_server.pid``.
    :param text: Full file contents to write.
    """
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        fh = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
        # fdopen didn't take ownership of the fd — close it ourselves. (Once
        # fdopen succeeds, the `with` below owns and closes it; closing here
        # too would risk a double-close of a reused fd in this multithreaded
        # process.)
        os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise
    try:
        with fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _read_local_server_sig() -> str | None:
    """Read the running local server's config signature sidecar.

    :returns: The stored signature, e.g. ``"3f9a1c2b4d5e6f70"``, or
        ``None`` if the sidecar is absent (legacy server) or unreadable.
    """
    try:
        sig = _LOCAL_SERVER_SIG_PATH.read_text().strip()
    except OSError:
        return None
    return sig or None


_STOP_GRACE_S = 10.0
"""Seconds to wait for the server process to exit after SIGTERM before
escalating to SIGKILL.  Must be long enough for the lifespan shutdown
(harness subprocess cleanup, MCP pool drain) to complete under normal
conditions."""

_STOP_POLL_INTERVAL_S = 0.1
"""Polling interval while waiting for the server process to exit."""


def _terminate_pid(pid: int) -> bool | None:
    """SIGTERM a pid, wait up to the grace period, then SIGKILL if needed.

    Shared by :func:`stop_local_omnigent_server` (the pidfile-tracked server) and
    :func:`stop_untracked_local_server` (an orphan whose pidfile was lost).
    Waits for the process to exit so the listening socket is released and the
    port becomes immediately re-bindable. Best-effort: a dead pid is a no-op.

    :param pid: Process id to terminate, e.g. ``93359``.
    :returns: ``True`` once the process is confirmed gone (or was already
        dead), ``False`` if it is still alive after the SIGKILL wait, and
        ``None`` without waiting when the SIGTERM is refused because another
        user owns the process.
    """
    import signal

    if not _pid_alive(pid):
        return True
    try:
        os.kill(pid, signal.SIGTERM)
    except PermissionError:
        return None
    except OSError:
        pass
    deadline = time.monotonic() + _STOP_GRACE_S
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(_STOP_POLL_INTERVAL_S)
    # Grace period expired — force-kill so the port is freed. Windows has no
    # SIGKILL; os.kill with SIGTERM there maps to TerminateProcess (forceful).
    with contextlib.suppress(ProcessLookupError, OSError):
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    # Brief wait for the kernel to reap after SIGKILL.
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(_STOP_POLL_INTERVAL_S)
    return False


def _pid_is_local_server(pid: int, port: int) -> bool:
    """Whether *pid* is alive and still looks like the recorded Omnigent server.

    The pidfile carries no start-time identity like the daemon registry, so a
    pid recycled after a reboot would otherwise be signalled as if it were the
    server. A readable command line must show a *server* launch: the
    ``omnigent.cli`` module of ``-m omnigent.cli`` or an ``omni``/``omnigent``
    console script (any extension), followed by the ``server`` subcommand, and
    any ``--port`` it names must be the recorded one. An unreadable command
    line falls back to alive-only.
    """
    if not _pid_alive(pid):
        return False
    try:
        cmdline = psutil.Process(pid).cmdline()
    except psutil.NoSuchProcess:
        return False
    except psutil.Error:  # unreadable command line: alive-only
        return True
    launcher = next(
        (
            i
            for i, part in enumerate(cmdline)
            if part == "omnigent.cli"
            or os.path.splitext(os.path.basename(part))[0] in ("omni", "omnigent")
        ),
        None,
    )
    if launcher is None:
        return False
    args = cmdline[launcher + 1 :]
    if "server" not in args:
        return False
    for i, part in enumerate(args):
        if part == "--port":
            return i + 1 < len(args) and args[i + 1] == str(port)
        if part.startswith("--port="):
            return part.partition("=")[2] == str(port)
    return True


def stop_local_omnigent_server() -> bool:
    """Stop the daemon-owned background local server and clear its files.

    Sends ``SIGTERM`` to the recorded server PID (if alive and still the
    server), waits up to :data:`_STOP_GRACE_S` for it to exit (so the
    listening socket is released and the port becomes immediately
    re-bindable), then escalates to ``SIGKILL`` if necessary. Removes the
    pidfile, config-signature sidecar, and log-path sidecar so a subsequent
    :func:`ensure_local_omnigent_server` spawns a fresh server rather than
    reusing the stopped one. Best-effort: a missing or dead server is a no-op.

    A matching two-process record supplies a longer shutdown window for the
    configured application drain and teardown. Stop also kills recorded
    children whose process identities still match after that window.

    This is pidfile-scoped by design. An orphan whose pidfile was lost is
    NOT visible here — :func:`stop_untracked_local_server` covers that, and
    the off-switch (``omnigent stop`` / ``server stop``) calls both.

    :returns: ``True`` when a live recorded server process (including a
        two-process supervisor stopped through its pair record) was terminated
        and is confirmed gone; ``False`` when the record was missing, dead,
        named a recycled pid (left alone, or refusing the signal as another
        user's process; record cleared), or a process outlived the SIGKILL
        wait. A single-process server that will not exit keeps its record so
        a later stop can find and retry it.
    """
    existing = _read_local_server_pid_file()
    stopped = False
    if existing is not None:
        pid, port = existing
        from omnigent.planes.supervisor import PairSurvivors, stop_recorded_pair

        recorded_server = _pid_is_local_server(pid, port)
        survivors = False
        try:
            pair_handled = stop_recorded_pair(
                _local_data_dir(), pid, managed_signature=_read_local_server_sig()
            )
        except PairSurvivors as exc:
            _logger.warning("%s", exc.format_message())
            pair_handled = exc.managed_pair
            survivors = True
        if pair_handled:
            # The pair stop does not confirm the supervisor's own exit.
            stopped = recorded_server and not survivors and not _pid_alive(pid)
        elif recorded_server:
            terminated = _terminate_pid(pid)
            # ``None``: another user owns the pid, so it was recycled and only the record goes.
            if terminated is False:
                return False
            stopped = bool(terminated) and not survivors
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_PID_PATH.unlink()
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_SIG_PATH.unlink()
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_BASE_PATH_PATH.unlink()
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_FRAME_ANCESTORS_PATH.unlink()
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_LOG_REF_PATH.unlink()
    return stopped


@dataclass(frozen=True)
class LocalServerInfo:
    """Status of the detached background local server.

    :param running: ``True`` only when the recorded PID is alive AND the
        server answers ``/health`` on the recorded port.
    :param pid: Recorded server PID, or ``None`` when no pidfile exists.
    :param port: Recorded server port, or ``None`` when no pidfile exists.
    :param url: Base URL when running, e.g. ``"http://127.0.0.1:8123"``;
        ``None`` when not running.
    :param log_path: Absolute path of the background server's captured log
        file, e.g. ``Path("/Users/alice/.omnigent/logs/server/server-ab12cd.log")``.
        ``None`` for a foreground server (logs stream to its terminal) or a
        legacy record without the log-path sidecar.
    """

    running: bool
    pid: int | None
    port: int | None
    url: str | None
    log_path: Path | None = None


def local_server_status() -> LocalServerInfo:
    """Report the detached background local server's status.

    Reads ``~/.omnigent/local_server.pid`` for the recorded pid/port and
    probes ``/health`` to decide ``running``. A stale pidfile (PID dead or
    health failing) reports ``running=False`` while still surfacing the
    recorded pid/port for diagnostics.

    :returns: A :class:`LocalServerInfo` describing the background server.
    """
    existing = _read_local_server_pid_file()
    url = local_server_url_if_healthy()
    log_path = _read_local_server_log_path()
    if existing is None:
        return LocalServerInfo(
            running=url is not None, pid=None, port=None, url=url, log_path=log_path
        )
    pid, port = existing
    return LocalServerInfo(running=url is not None, pid=pid, port=port, url=url, log_path=log_path)


@dataclass(frozen=True)
class LocalServerStartup:
    """Outcome of :func:`ensure_local_omnigent_server`.

    :param url: Base URL of the running server, e.g.
        ``"http://127.0.0.1:8123"``.
    :param spawned: ``True`` when this call started a NEW detached server
        process; ``False`` when it reused an already-running healthy server
        (one started earlier by ``omnigent server`` or by a prior
        ``connect`` / ``run`` daemon). Callers that own teardown — notably
        the connect Ctrl-C stop-server prompt — gate on this so they only
        offer to stop a server they actually brought up, never one the user
        started independently.
    :param log_path: Absolute path of the background server's captured log
        file, e.g. ``Path("/Users/alice/.omnigent/logs/server/server-ab12cd.log")``
        — surfaced so callers (``server --background``) can point the user at the
        exact log. For a spawned server this is the freshly created log; for
        a reused one it is read back from the log-path sidecar, and may be
        ``None`` when the running server is a foreground ``omnigent server``
        (logs stream to its terminal) or a legacy record without the sidecar.
    """

    url: str
    spawned: bool
    log_path: Path | None = None


def _local_server_endpoint(url: str) -> str:
    """Compare the supported IPv4 loopback hostname aliases as the same endpoint."""
    from urllib.parse import urlsplit

    from omnigent.util.server_url import format_host_port

    parsed = urlsplit(url)
    host = "127.0.0.1" if parsed.hostname == "localhost" else parsed.hostname
    authority = f"{host}:{parsed.port}"
    if host is not None and parsed.port is not None:
        authority = format_host_port(host, parsed.port)
    return parsed._replace(netloc=authority).geturl()


def ensure_local_omnigent_server(*, two_process: bool = False) -> LocalServerStartup:
    """Ensure a persistent background local Omnigent server is running.

    Reuses a healthy server recorded in the pidfile; otherwise spawns a
    detached ``omnigent server`` on a free loopback port, backed by the
    persistent ``~/.omnigent`` data store so conversations survive across
    invocations (designs/RUN_OMNIGENT_SESSION_RESUMPTION.md). The server runs
    accounts mode (the default) so the daemon and CLI
    both authenticate via built-in accounts and runner launches authorize.

    The server runs without a pre-bound tunnel token: runners are launched
    on demand by the connect daemon and authenticate as token-bound
    loopback runners, matching the deployed server posture.

    :returns: A :class:`LocalServerStartup` carrying the server URL and
        whether this call spawned it (``spawned=True``) or reused an
        already-running one (``spawned=False``). A config-drift respawn
        (stop stale + start fresh) counts as ``spawned=True`` — the fresh
        server is ours.
    :raises click.ClickException: If the server does not become healthy
        within the startup timeout, or if port contention persists after
        a free-port respawn.
    """
    desired_sig = server_config_signature(two_process=two_process)
    desired_base_path = _resolve_effective_base_path()
    desired_frame_ancestors = _resolve_effective_frame_ancestors()
    reused = local_server_url_if_healthy()
    if reused is not None:
        current_sig = _read_local_server_sig()
        reuse_pair = False
        pair_record = current_sig == server_config_signature(two_process=True)
        if not pair_record and current_sig != desired_sig:
            from omnigent.planes.supervisor import recorded_local_pair

            existing = _read_local_server_pid_file()
            pair_record = existing is not None and recorded_local_pair(
                _local_data_dir(), signature=current_sig, pid=existing[0]
            )
        if pair_record:
            from omnigent.planes.supervisor import adoptable

            if not (_local_data_dir() / "plane-pair.json").exists():
                raise click.ClickException(
                    "Cannot verify the running two-process server: its pair record is missing. "
                    "Restore the record or stop the server explicitly before starting another."
                )

            # Reusing a live pair does not select pair mode for a later fresh start.
            pair_url = adoptable(_local_data_dir())
            reuse_pair = pair_url is not None and _local_server_endpoint(
                pair_url
            ) == _local_server_endpoint(reused)
            if not reuse_pair:
                raise click.ClickException(
                    "A two-process server is already running with different settings or an "
                    "unverifiable record. Stop it with `omnigent server stop` "
                    "before starting another."
                )
        if (current_sig == desired_sig and not pair_record) or reuse_pair:
            return LocalServerStartup(
                url=reused, spawned=False, log_path=_read_local_server_log_path()
            )
        # Config drift: the running server was spawned under a different
        # auth source and cannot be reconfigured in place (auth
        # mode, cookie secret, etc. are baked at boot). Stop it and spawn
        # a fresh one below so the invocation's intent takes effect.
        stop_local_omnigent_server()

    _raise_if_recorded_server_unverifiable()

    # Prefer the stable :6767 so the daemon-spawned server lands on the
    # same URL as a manual `omnigent server` (and reuse via the pidfile
    # keeps them from ever both running); fall back to a free port if
    # taken.
    port = pick_local_port()
    retried = False
    while True:
        spawned = _spawn_local_server(
            port, desired_base_path, desired_frame_ancestors, two_process=two_process
        )
        port = spawned.port
        startup_error: click.ClickException | None = None
        try:
            if two_process:
                _wait_for_local_omnigent_server(
                    spawned.base_url, spawned.proc, spawned.log_path, pair_signature=desired_sig
                )
            else:
                _wait_for_local_omnigent_server(spawned.base_url, spawned.proc, spawned.log_path)
        except click.ClickException as exc:
            startup_error = exc
        foreign_owner, unverifiable = _spawned_port_check(
            port, spawned.proc.pid, two_process=two_process, answered=startup_error is None
        )
        if foreign_owner is None and unverifiable:
            _terminate_pid(spawned.proc.pid)
            _record_server_startup_failure(spawned.log_path)
            raise LocalServerStartupError(
                f"The listeners on port {port} could not be identified, so the new local "
                "server was stopped before anything was sent to it. Set "
                "OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK=0 to skip this check. "
                f"Server log: {spawned.log_path}"
            ) from startup_error
        if foreign_owner is None:
            if startup_error is not None:
                raise startup_error
            # Advertise the server ONLY now that it is healthy AND provably
            # ours. Writing the record any earlier publishes a port we may
            # abandon: concurrent discoverers (the CLI's daemon-wait loop
            # polls local_server_url_if_healthy every 0.2s) would adopt the
            # contended port while a foreign server answers its /health,
            # then lose it when that server's owner stops it.
            _write_local_server_record(
                spawned.proc.pid,
                port,
                desired_sig,
                desired_base_path,
                desired_frame_ancestors,
                log_path=spawned.log_path,
            )
            return LocalServerStartup(
                url=spawned.base_url, spawned=True, log_path=spawned.log_path
            )
        # A DIFFERENT process owns the port. The stable-port preference
        # means two concurrent spawners (another HOME on this box, a
        # parallel test worker) can both pick the preferred port between
        # the bind probe and the child's actual bind; the loser's child
        # dies EADDRINUSE while the winner's server answers our /health
        # probe, so without this check the CLI silently adopts a server
        # it does not own (wrong owner, wrong DB) that can vanish at the
        # owner's whim. Never adopt it: let our doomed child run to its
        # natural EADDRINUSE exit, then respawn once on an OS-assigned
        # free port, which concurrent spawners never prefer.
        _await_doomed_child_exit(spawned.proc)
        if retried:
            _record_server_startup_failure(spawned.log_path)
            raise LocalServerStartupError(
                f"Local server port contention persists: port {port} is owned by "
                f"pid {foreign_owner} even after a free-port respawn. "
                f"Server log: {spawned.log_path}"
            )
        retried = True
        port = _find_free_local_port()


@dataclass(frozen=True)
class _SpawnedLocalServer:
    """A just-spawned detached server subprocess, before readiness.

    :param proc: The ``omnigent server`` subprocess handle.
    :param log_path: File capturing the child's stdout/stderr, e.g.
        ``Path("~/.omnigent/logs/server/server-ab12cd.log")``.
    :param base_url: Loopback URL the child serves, e.g.
        ``"http://127.0.0.1:6767"``.
    :param port: The port in *base_url*. It can differ from the requested
        port when the requested one was taken and the parent bound a free one.
    """

    proc: subprocess.Popen[bytes]
    log_path: Path
    base_url: str
    port: int


def _await_doomed_child_exit(proc: subprocess.Popen[bytes]) -> None:
    """Wait for a bind-race-doomed server child to exit on its own.

    The loser of a port bind race reaches its EADDRINUSE death only AFTER
    boot-time DB migrations complete (uvicorn binds last). SIGTERMing it
    mid-migration leaves a half-migrated sqlite DB (DDL committed, alembic
    version not yet stamped) that breaks the free-port respawn's own
    migration with "table agents already exists". Letting the child run to
    its natural exit leaves a fully-migrated DB the respawn reuses cleanly.
    A terminate backstop (after :data:`_DOOMED_CHILD_EXIT_GRACE_S`) covers
    a child that somehow never exits.

    :param proc: The doomed server subprocess.
    """
    deadline = time.monotonic() + _DOOMED_CHILD_EXIT_GRACE_S
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(_STOP_POLL_INTERVAL_S)
    _terminate_pid(proc.pid)


_UNREAD = object()


def _spawned_port_check(
    port: int, own_pid: int, *, two_process: bool = False, answered: bool = False
) -> tuple[int | None, bool]:
    """Classify a just-spawned server's port from one read of its listeners.

    Both answers come from the same Windows TCP table read, so a table that
    can't be read is never followed by a second read that hides a foreign
    listener.

    :param port: Loopback TCP port the child was asked to bind, e.g. ``6767``.
    :param own_pid: Our spawned child's pid.
    :param answered: Whether the child answered ``/health``, so a listener must be in the table.
    :returns: ``(foreign_owner, unverifiable)`` as :func:`_foreign_port_owner`
        and :func:`_spawned_listener_unverifiable` would return them.
    """
    listener_pids = (
        _windows_spawned_listener_pids(port, own_pid) if sys.platform == "win32" else None
    )
    return (
        _foreign_port_owner(
            port, own_pid, two_process=two_process, windows_listener_pids=listener_pids
        ),
        _spawned_listener_unverifiable(
            port, windows_listener_pids=listener_pids, answered=answered
        ),
    )


def _windows_spawned_listener_pids(port: int, own_pid: int) -> set[int] | None:
    """Return the Windows listener pids to check on a just-spawned server's port.

    :param port: Loopback TCP port the child was asked to bind, e.g. ``6767``.
    :param own_pid: Our spawned child's pid.
    :returns: As :func:`_windows_loopback_listener_pids`, leaving out ``::``
        listeners once our child (or a process it started) holds the port over IPv4.
    """
    listeners = _windows_loopback_listeners(port)
    if listeners is None:
        return None
    return _windows_listeners_beside_ours(
        listeners, lambda pid: pid == own_pid or _started_by(pid, own_pid)
    )


def _foreign_port_owner(
    port: int,
    own_pid: int,
    *,
    two_process: bool = False,
    windows_listener_pids: Any = _UNREAD,
) -> int | None:
    """Return the pid of a foreign process listening on *port*, if any.

    Best-effort via ``lsof`` (:func:`_pid_listening_on_port`): when ``lsof``
    is missing or reports nothing, ownership cannot be disproven and the
    caller proceeds, matching the pre-existing degraded behavior of
    :func:`stop_untracked_local_server`.

    Windows has no ``lsof`` and its child binds the port itself, so there every
    listener comes from psutil's TCP table instead, and
    :func:`_spawned_listener_unverifiable` covers a table that can't be read.

    :param port: Loopback TCP port the child was asked to bind, e.g. ``6767``.
    :param own_pid: Our spawned child's pid.
    :param windows_listener_pids: A Windows table read already made for this
        check, so the caller and :func:`_spawned_listener_unverifiable` judge
        the same read. Read here when not given.
    :returns: The listening pid when it is neither *own_pid* nor, on Windows,
        started by it; else ``None``. On Windows with
        ``OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK=0``, always ``None``, as before
        the owner check.
    """
    if sys.platform == "win32":
        if os.environ.get(_REUSE_OWNER_CHECK_ENV_VAR, "1").strip() == "0":
            return None
        if windows_listener_pids is _UNREAD:
            windows_listener_pids = _windows_spawned_listener_pids(port, own_pid)
        candidates = sorted(windows_listener_pids or ())
    else:
        lsof_owner = _pid_listening_on_port(port)
        candidates = [] if lsof_owner is None else [lsof_owner]
    for owner in candidates:
        if owner == own_pid:
            continue
        if sys.platform == "win32":
            # A venv's python.exe is a launcher that runs the base interpreter as its child, and
            # that child (or, with two_process, its child) holds the listener.
            if _started_by(owner, own_pid):
                continue
        elif two_process:
            with contextlib.suppress(psutil.Error):
                if psutil.Process(owner).ppid() == own_pid:
                    continue
        return owner
    return None


def _started_by(pid: int, ancestor: int, *, max_depth: int = 3) -> bool:
    """Whether *ancestor* started *pid*, directly or through intermediate processes.

    Windows reuses pids and keeps a process's parent pid after the parent exits,
    so a hop counts only when the child started no earlier than the process
    now holding its parent pid.

    :param pid: The listener's pid.
    :param ancestor: Our spawned child's pid.
    :param max_depth: Parent links followed, e.g. 3 for a launcher, its
        interpreter and a two-process server.
    :returns: ``True`` when *ancestor* is on *pid*'s parent chain.
    """
    with contextlib.suppress(psutil.Error):
        child = psutil.Process(pid)
        for _ in range(max_depth):
            parent_pid = child.ppid()
            if parent_pid <= 0:
                return False
            parent = psutil.Process(parent_pid)
            if child.create_time() < parent.create_time():
                return False
            if parent_pid == ancestor:
                return True
            child = parent
    return False


def _spawned_listener_unverifiable(
    port: int, *, windows_listener_pids: Any = _UNREAD, answered: bool = False
) -> bool:
    """Whether a just-spawned Windows server's port has listeners we can't identify.

    On POSIX the parent hands the child a socket it already bound. Windows
    children bind the port themselves, so their listeners are identified from
    the TCP table, and a table that can't be read leaves them unidentified.
    ``OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK=0`` skips this.

    :param port: Loopback TCP port the child was asked to bind, e.g. ``6767``.
    :param windows_listener_pids: A Windows table read already made for this
        check; read here when not given.
    :param answered: Whether the child answered ``/health``. Something then
        listens on *port*, so a table that shows no listener there doesn't
        identify the one that answered.
    :returns: ``True`` only on Windows, with the check on, when the listeners
        on *port* can't be read, or none is shown after the child answered.
    """
    if sys.platform != "win32":
        return False
    if os.environ.get(_REUSE_OWNER_CHECK_ENV_VAR, "1").strip() == "0":
        return False
    if windows_listener_pids is _UNREAD:
        windows_listener_pids = _windows_loopback_listener_pids(port)
    if windows_listener_pids is None:
        return True
    return answered and not windows_listener_pids


def listen_fd_handoff_enabled() -> bool:
    """Whether a spawned local server is handed a listening socket by its parent.

    On by default on POSIX, so the server listens on the exact port the parent
    picked and probes; when the child binds it, the port can be taken in between.
    Set ``OMNIGENT_SERVER_LISTEN_FD_HANDOFF=0`` to restore child-side binding.
    Windows can't pass sockets through :class:`subprocess.Popen`, so it keeps
    child-side binding.

    :returns: ``True`` when spawners should pass a listening socket to the child.
    """
    if os.name != "posix":
        return False
    return os.environ.get("OMNIGENT_SERVER_LISTEN_FD_HANDOFF", "1").strip() != "0"


def bind_loopback_listener(port: int) -> socket.socket:
    """Bind and listen on ``127.0.0.1:port`` in this process.

    A listening socket can't be bound again by another socket, so a child that
    serves from this one (``omnigent server --listen-fd``) leaves no window for
    another process to take the port first.

    :param port: Port to bind, e.g. ``6767``; ``0`` picks a free one.
    :returns: The listening socket; the caller closes its copy after spawning.
    :raises OSError: If the port can't be bound.
    """
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # SO_REUSEADDR mirrors uvicorn's own bind, so TIME_WAIT connections
        # from a just-stopped server don't block the stable port.
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(socket.SOMAXCONN)
    except BaseException:
        listener.close()
        raise
    return listener


def reserve_local_server_port() -> tuple[int, socket.socket | None]:
    """Pick a loopback port for a spawned local server and hold it until the child takes it.

    :returns: The port, plus the listening socket to pass to
        :func:`~omnigent.server_listener.spawn_server_process` (``None`` when
        handoff is off, in which case the child binds the port itself).
    """
    if not listen_fd_handoff_enabled():
        return _find_free_local_port(), None
    listener = bind_loopback_listener(0)
    return int(listener.getsockname()[1]), listener


def _spawn_local_server(
    port: int, base_path: str, frame_ancestors: str = "", *, two_process: bool = False
) -> _SpawnedLocalServer:
    """Spawn the detached background server subprocess on *port*.

    Deliberately does NOT write the pidfile record: the caller
    (:func:`ensure_local_omnigent_server`) records the server only after it
    is healthy and provably owns its port, so concurrent discoverers never
    observe a record for a port this spawn may abandon.

    :param port: Loopback TCP port for the child to bind, e.g. ``6767``.
    :param base_path: Resolved base path from :func:`_resolve_effective_base_path`
        — explicitly injected rather than left to the child's inherited
        environment, since the invocation triggering this spawn (a crash
        recovery, a version-drift respawn, ...) may have no
        ``OMNIGENT_WEB_BASE_PATH`` opinion of its own; without this, the
        child would boot at root while the sidecar record (stamped from the
        same resolution) claims the configured prefix.
    :param frame_ancestors: Resolved frame-ancestors value from
        :func:`_resolve_effective_frame_ancestors`, injected into the child for the same
        reason as ``base_path``; empty leaves the child's inherited environment alone.
    :returns: The spawned subprocess plus its log path and base URL; the
        caller awaits readiness via :func:`_wait_for_local_omnigent_server`.
    """
    data_dir = _local_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "artifacts").mkdir(exist_ok=True)
    db_path = data_dir / "chat.db"
    artifact_path = data_dir / "artifacts"
    # An explicit OMNIGENT_DATABASE_URI wins over the per-data-dir sqlite
    # file (e.g. to point a worktree at its own Postgres). Defaults to the
    # isolated sqlite db under the runtime data dir.
    db_uri = os.environ.get("OMNIGENT_DATABASE_URI") or f"sqlite:///{db_path}"
    if db_uri.startswith(("postgres://", "postgresql://")):
        # Canonicalize to the psycopg 3 dialect like the Docker entrypoint
        # does; an explicit +psycopg2 dialect is respected as user intent.
        # Imported lazily: db.utils pulls SQLAlchemy onto the CLI path.
        from omnigent.db.utils import normalize_database_url

        db_uri = normalize_database_url(db_uri)

    listener: socket.socket | None = None
    if listen_fd_handoff_enabled():
        try:
            listener = bind_loopback_listener(port)
        except OSError:
            # The preferred port was taken after pick_local_port probed it.
            listener = bind_loopback_listener(0)
        port = int(listener.getsockname()[1])

    log_path, log_fh = open_process_log_file("server", root=data_dir / "logs")

    # Pass the full parent env: this server IS the local runtime —
    # loopback-only, same single user, and it needs the LLM creds to
    # function.
    #
    # Accounts mode: when the parent env selects accounts mode
    # (OMNIGENT_AUTH_ENABLED=1 without OIDC config, or an explicit
    # OMNIGENT_AUTH_PROVIDER=accounts), inject the per-spawn
    # cookie secret + base URL. Persisted via
    # load_or_generate_cookie_secret so daemon restarts don't
    # invalidate every existing browser session. From the user's
    # POV, `omnigent run` (no --server) in accounts mode gets
    # "browser auto-opens signed in + TUI auto-signed in" once
    # the spawned server's bootstrap fires.
    child_env = {
        **os.environ,
        PROCESS_LOG_FILE_ENV_VAR: str(log_path),
        "OMNIGENT_WEB_BASE_PATH": base_path,
    }
    if frame_ancestors:
        # Injected like the base path: an invocation that spawns may have no framing opinion of its
        # own, so an unset parent env must not boot the server with the default policy.
        child_env["OMNIGENT_FRAME_ANCESTORS"] = frame_ancestors
    if two_process:
        child_env["OMNIGENT_PLANE_LOCAL_PAIR"] = "1"
    # Mirror create_auth_provider's resolution via the shared helper so the
    # daemon-owned server agrees with the server's own auth wiring: header is
    # the env-unset default; OMNIGENT_AUTH_ENABLED=1 opts into accounts (or
    # oidc when OMNIGENT_OIDC_* is set). In header/oidc mode we must NOT mint
    # an accounts cookie secret (those modes never read it, and writing the
    # secret file is pointless churn for a local-dev session).
    from omnigent.server.auth import resolve_auth_source

    # This server is the user's single-user loopback runtime. Mark it so the
    # host tunnel may re-own this machine's host_id across an auth-mode flip
    # (header↔accounts changes the owner). Deployed multi-user servers never
    # set this, preserving the W2-class host-hijack boundary.
    child_env["OMNIGENT_LOCAL_SINGLE_USER"] = "1"
    child_env[DAEMON_SPAWNED_SERVER_ENV] = "1"
    _accounts_mode = resolve_auth_source() == "accounts"
    if _accounts_mode:
        if "OMNIGENT_ACCOUNTS_COOKIE_SECRET" not in os.environ:
            from omnigent.server.accounts_secret import (
                load_or_generate_cookie_secret,
            )

            child_env["OMNIGENT_ACCOUNTS_COOKIE_SECRET"] = load_or_generate_cookie_secret(data_dir)
        # Always override BASE_URL — the parent's value (if any)
        # almost certainly points at a different port than the
        # freshly picked one.
        child_env["OMNIGENT_ACCOUNTS_BASE_URL"] = f"http://127.0.0.1:{port}"

    startup_config = global_config_path()

    try:
        with child_logging_popen_kwargs(child_env) as logging_kwargs:
            proc: subprocess.Popen[bytes] = spawn_server_process(
                [
                    sys.executable,
                    # Keep the selected installation, including editable installs,
                    # without adding the workspace to the startup import path.
                    "-P",
                    "-m",
                    "omnigent.cli",
                    "server",
                    *(["--two-process"] if two_process else []),
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--database-uri",
                    db_uri,
                    "--artifact-location",
                    str(artifact_path),
                    *(["--config", str(startup_config)] if startup_config.exists() else []),
                ],
                listener=listener,
                env=child_env,
                stdout=log_fh,
                stderr=log_fh,
                **_proc.spawn_kwargs(),
                **logging_kwargs,
            )
    finally:
        log_fh.close()
        # The child holds its own copy of the listening socket.
        if listener is not None:
            listener.close()

    return _SpawnedLocalServer(
        proc=proc, log_path=log_path, base_url=f"http://127.0.0.1:{port}", port=port
    )


def _find_free_local_port() -> int:
    """Find a free loopback TCP port for the background local server.

    :returns: An available port number on ``127.0.0.1``.
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# Deliberately uncommon: 8000 is the default for FastAPI/uvicorn (and many
# other dev servers), so it was frequently already taken and the local server
# kept landing on a random fallback port — breaking bookmarked URLs.
# Deployments (Databricks Apps, Docker) pin their own port (typically 8000,
# the platform convention) and do NOT read this constant.
_DEFAULT_LOCAL_PORT = 6767


def pick_local_port(preferred: int = _DEFAULT_LOCAL_PORT) -> int:
    """Return ``preferred`` if it's bindable on loopback, else a free port.

    The local server prefers a stable, predictable port (6767) so the
    URL is the same across ``omnigent server`` and daemon spawns —
    but falls back to a free port when 6767 is already taken (another
    app, a second OS user on a shared box). Reuse of an existing
    omnigent server happens via the pidfile (:func:`register_local_server`
    / :func:`local_server_url_if_healthy`), NOT by assuming the port, so
    the fallback never breaks discovery.

    :param preferred: The port to try first, e.g. ``6767``.
    :returns: ``preferred`` if free, otherwise an OS-assigned free port.
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        # SO_REUSEADDR mirrors what uvicorn sets when it binds.  Without
        # it, a fast server restart sees EADDRINUSE on macOS/BSD because
        # recently closed connections are still in TIME_WAIT even though
        # the listening socket is gone and uvicorn could successfully bind.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", preferred))
        except OSError:
            return _find_free_local_port()
        return preferred


def _pid_listening_on_port(port: int) -> int | None:
    """Return the PID listening on loopback *port*, via ``lsof``.

    Used to find an untracked local server (one whose pidfile was lost) so
    the off-switch can stop it. Cross-platform across macOS + Linux where
    ``lsof`` is present; returns ``None`` when ``lsof`` is missing, errors,
    or nothing is listening — the caller then degrades to a manual hint.

    :param port: Loopback TCP port, e.g. ``6767``.
    :returns: The first listening PID, or ``None``.
    """
    try:
        out = subprocess.run(
            ["lsof", f"-tiTCP:{port}", "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        ).stdout
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    for line in out.split():
        with contextlib.suppress(ValueError):
            return int(line)
    return None


def _local_server_health_ok(base_url: str) -> bool:
    """Return ``True`` if *base_url* answers ``/health`` as an Omnigent server.

    Confirms a listener is actually an Omnigent server (``GET /health`` →
    200 with ``{"status": "ok"}``) before the off-switch stops it, so we
    never kill an unrelated process that happens to hold the port.

    :param base_url: Loopback URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: ``True`` only on a 200 ``{"status": "ok"}`` response.
    """
    import httpx

    try:
        resp = httpx.get(
            f"{base_url}/health", headers=client_identity_headers(), timeout=2.0, trust_env=False
        )
    except httpx.HTTPError:
        return False
    if resp.status_code != 200:
        return False
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("status") == "ok"


def _process_uses_local_data_dir(pid: int) -> bool:
    """Require the listener's runtime directory to match before orphan cleanup."""
    try:
        process = psutil.Process(pid)
        environment = process.environ()
        home = environment.get("USERPROFILE" if os.name == "nt" else "HOME")
        data_dir = environment.get("OMNIGENT_DATA_DIR")
        if not data_dir:
            if not home:
                return False
            data_dir = str(Path(home) / ".omnigent")
        runtime_path = Path(data_dir)
        if runtime_path.parts[:1] == ("~",):
            if not home:
                return False
            runtime_path = Path(home).joinpath(*runtime_path.parts[1:])
        elif data_dir.startswith("~"):
            return False
        if not runtime_path.is_absolute():
            runtime_path = Path(process.cwd()) / runtime_path
        return runtime_path.resolve() == _local_data_dir().resolve()
    except (psutil.Error, OSError, RuntimeError, ValueError):
        return False


def stop_untracked_local_server(port: int = _DEFAULT_LOCAL_PORT) -> int | None:
    """Stop an orphaned local server on *port* that the pidfile doesn't track.

    The pidfile can be lost while the server process lives (a torn/cleared
    record, a respawn that landed on a different port, a crash). Such a
    server then escapes :func:`stop_local_omnigent_server`, which only knows the
    pidfile PID — so ``omnigent stop`` / ``server stop`` would leave it
    running. This sweep covers that hole: if a live Omnigent server answers
    ``/health`` on the canonical loopback *port*, find its PID and terminate
    it only if its runtime data directory matches this caller's. Call it AFTER
    :func:`stop_local_omnigent_server` so a normally-tracked
    server is already gone and ``/health`` no longer answers (this is a
    no-op). Best-effort: returns ``None`` when nothing untracked is found or
    ``lsof`` is unavailable.

    :param port: Canonical loopback port to sweep, e.g. ``6767``.
    :returns: The PID stopped, or ``None`` if there was nothing to stop or the
        process did not exit.
    """
    base_url = f"http://127.0.0.1:{port}"
    if not _local_server_health_ok(base_url):
        return None
    pid = _pid_listening_on_port(port)
    if pid is None or not _pid_alive(pid) or not _process_uses_local_data_dir(pid):
        return None
    return pid if _terminate_pid(pid) else None


def register_local_server(port: int, *, two_process: bool = False) -> None:
    """Record THIS process as the canonical local server in the pidfile.

    Lets a foreground ``omnigent server`` advertise itself in the same
    ``local_server.pid`` the daemon reads, so ``omnigent run`` /
    ``connect`` reuse it instead of spawning a competitor.

    Stamps the config-signature sidecar alongside the pidfile (same writer
    as the daemon-spawn path). Without it, a foreground server presents no
    sig and reuse-matching in :func:`ensure_local_omnigent_server` always sees
    ``None != desired`` — silently stopping and respawning a perfectly good
    foreground server on the next ``connect`` / ``run``.

    :param port: The port this server bound, e.g. ``6767``.
    """
    # This server serves its own environment's value, so record that rather than falling back to
    # a sidecar a crashed server may have left behind.
    frame_ancestors = os.environ.get("OMNIGENT_FRAME_ANCESTORS", "").strip()
    _write_local_server_record(
        os.getpid(),
        port,
        server_config_signature(frame_ancestors=frame_ancestors, two_process=two_process),
        _resolve_effective_base_path(),
        frame_ancestors,
    )


def register_dedicated_server(port: int) -> None:
    """Record THIS process as a dedicated loopback server listening on ``port``.

    Skipped for the daemon-spawned server, which the pidfile tracks. Records of
    servers that died without clearing theirs (SIGKILL, Windows termination) are
    removed first, and a SIGTERM handler clears this one: uvicorn re-raises
    SIGTERM after shutdown, which would end the process before any ``finally``.

    Best-effort: a failed write only means the desktop shell doesn't learn of
    this server.

    :param port: The port this server bound, e.g. ``8123``.
    """
    if os.environ.get(DAEMON_SPAWNED_SERVER_ENV) == "1":
        return
    path = _DEDICATED_SERVERS_DIR / f"{os.getpid()}.json"
    with contextlib.suppress(OSError):
        _DEDICATED_SERVERS_DIR.mkdir(parents=True, exist_ok=True)
        _remove_dead_dedicated_server_records()
        tmp = path.with_name(f"{path.name}.tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(), "port": port}))
        os.replace(tmp, path)
    _clear_dedicated_server_record_on_sigterm()


def _remove_dead_dedicated_server_records() -> None:
    for record in _DEDICATED_SERVERS_DIR.glob("*.json"):
        try:
            pid = int(record.stem)
        except ValueError:
            continue
        if pid != os.getpid() and not _pid_alive(pid):
            with contextlib.suppress(OSError):
                record.unlink()


def _clear_dedicated_server_record_on_sigterm() -> None:
    if threading.current_thread() is not threading.main_thread():
        return
    if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
        return

    def _clear_then_terminate(signum: int, _frame: object) -> None:
        clear_dedicated_server_record()
        signal.signal(signum, signal.SIG_DFL)
        signal.raise_signal(signum)

    signal.signal(signal.SIGTERM, _clear_then_terminate)


def clear_dedicated_server_record() -> None:
    """Remove THIS process's dedicated-server record, if any."""
    with contextlib.suppress(OSError):
        (_DEDICATED_SERVERS_DIR / f"{os.getpid()}.json").unlink()


def clear_local_server_record() -> None:
    """Remove the pidfile + sidecars if they still point at THIS process.

    Called on ``omnigent server`` shutdown so a clean exit doesn't
    leave a stale record. Guarded on the recorded pid matching ours so
    we never delete a daemon-spawned server's record. The pidfile, sig,
    base-path, and log-path sidecars are written together by
    :func:`_write_local_server_record` (frame-ancestors included), so they must be cleared together
    too — leaving one behind would contradict its meaning ("state of the
    running server").
    """
    existing = _read_local_server_pid_file()
    if existing is not None and existing[0] == os.getpid():
        with contextlib.suppress(OSError):
            _LOCAL_SERVER_PID_PATH.unlink()
        with contextlib.suppress(OSError):
            _LOCAL_SERVER_SIG_PATH.unlink()
        with contextlib.suppress(OSError):
            _LOCAL_SERVER_BASE_PATH_PATH.unlink()
        with contextlib.suppress(OSError):
            _LOCAL_SERVER_FRAME_ANCESTORS_PATH.unlink()
        with contextlib.suppress(OSError):
            _LOCAL_SERVER_LOG_REF_PATH.unlink()


def _wait_for_local_omnigent_server(
    base_url: str,
    proc: subprocess.Popen[bytes],
    log_path: Path,
    timeout: float = _LOCAL_SERVER_READY_TIMEOUT_SECONDS,
    boot_ceiling: float = _LOCAL_SERVER_BOOT_CEILING_SECONDS,
    *,
    pair_signature: str | None = None,
) -> None:
    """Poll the background local server's ``/health`` until ready.

    A server that outlives *timeout* with its process still alive is treated
    as a slow boot and adopted by waiting up to *boot_ceiling* total, instead
    of failing a server that is seconds from healthy. On final failure the
    spawned child is stopped before raising — a raise here must never leave a
    running server behind that nothing tracks anymore (the failure path
    clears the pidfile record).

    :param base_url: Loopback server URL, e.g. ``"http://127.0.0.1:8123"``.
    :param proc: The server subprocess; early exit is detected via
        ``proc.poll()`` so we fail fast instead of waiting the full timeout.
    :param log_path: Captured stdout/stderr log surfaced on failure so the
        underlying traceback (spec parse error, port clash, import failure)
        is visible.
    :param timeout: Seconds to wait before considering the boot slow.
    :param boot_ceiling: Cap on the total wait for a slow-but-alive boot.
    :param pair_signature: Captured launch settings for a pair, requiring adoption readiness too.
    :raises click.ClickException: If the server exits or never answers.
    """
    import time

    import httpx

    deadline = time.monotonic() + timeout
    ceiling = time.monotonic() + max(timeout, boot_ceiling)
    slow_boot_logged = False
    while time.monotonic() < ceiling:
        if proc.poll() is not None:
            _raise_local_server_failed(base_url, log_path)
        if not slow_boot_logged and time.monotonic() >= deadline:
            slow_boot_logged = True
            _logger.info(
                "Local server (pid %d) not ready after %.0fs but still "
                "running — likely a slow boot; waiting up to %.0fs total",
                proc.pid,
                timeout,
                max(timeout, boot_ceiling),
            )
        try:
            resp = httpx.get(
                f"{base_url}/health",
                headers=client_identity_headers(),
                timeout=2.0,
                trust_env=False,
            )
            if resp.status_code == 200:
                if pair_signature is None:
                    return
                from omnigent.planes.supervisor import adoptable

                # Public health can precede the ready record; publish only an adoptable pair.
                pair_url = adoptable(
                    _local_data_dir(), expected_pid=proc.pid, expected_signature=pair_signature
                )
                if pair_url is not None and _local_server_endpoint(
                    pair_url
                ) == _local_server_endpoint(base_url):
                    return
        except httpx.TransportError:
            # Catch the whole transport family, not just ConnectError: a
            # slow-starting server also surfaces ConnectTimeout / ReadTimeout
            # (both TransportError, not ConnectError), which are transient
            # "not ready yet" conditions we want to keep polling through
            # rather than crash on.
            pass
        time.sleep(0.2)
    # The child never became healthy: stop it before reporting failure so the
    # raise does not strand a running, untracked server. Popen-reap it too —
    # this process spawned it, so an unreaped kill would leave a zombie.
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=_STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5.0)
    _raise_local_server_failed(base_url, log_path)


def _raise_local_server_failed(base_url: str, log_path: Path) -> None:
    """Raise a descriptive error for a failed background-server startup.

    Also records the failing log's path in a sidecar (see
    :func:`consume_failed_server_log_tail`): this function usually runs inside
    the *daemon*, whose exception never reaches the user's terminal — the
    sidecar is how the foreground CLI later finds the exact log of the spawn
    that just failed, rather than guessing by mtime.

    :param base_url: The loopback URL the server was meant to bind.
    :param log_path: Captured stdout/stderr log file.
    :raises LocalServerStartupError: Always.
    """
    tail = _read_log_tail(log_path)
    _record_server_startup_failure(log_path)
    # A failed spawn leaves a misleading pidfile; clear it (and its sidecars)
    # so the next invocation does not try to reuse a dead entry.
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_PID_PATH.unlink()
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_SIG_PATH.unlink()
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_BASE_PATH_PATH.unlink()
    with contextlib.suppress(OSError):
        _LOCAL_SERVER_FRAME_ANCESTORS_PATH.unlink()
    raise LocalServerStartupError(
        f"Background local server failed to start ({base_url}).\n"
        f"  Server log: {log_path}\n"
        f"\n  Last 50 lines:\n{tail}"
    )


# ANSI escapes (CSI + lone ESC-<final>) and C0 controls except newline/tab:
# stripped before terminal display so logs cannot inject terminal control.
_ANSI_OR_CONTROL = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b[@-_]|[\x00-\x08\x0b-\x1f\x7f]")

# Max age (seconds) for a failure record's log: the failing spawn happened
# within this CLI invocation's discovery window, so older ones are stale.
_SERVER_LOG_FRESHNESS_S = 300.0

# Tail reads take the last block only — server logs can be hundreds of MB.
_TAIL_MAX_BYTES = 65536


def _server_failure_record_path() -> Path:
    """Return the sidecar path recording the last failed server spawn's log.

    Counterpart to ``_LOCAL_SERVER_LOG_REF_PATH`` (which records a *running*
    server's log): that sidecar is only written once a spawn is healthy, so a
    failed spawn's log path would otherwise be known solely to the daemon
    that just died.
    """
    return _local_data_dir() / "local_server_failed.logpath"


def _record_server_startup_failure(log_path: Path) -> None:
    """Best-effort: persist which server log the failing spawn wrote.

    Two lines: the log path and this process's PID. The PID is what lets
    :func:`consume_failed_server_log_tail` attribute the record to the exact
    daemon attempt the reading CLI was waiting on — the writer is the daemon
    (or a foreground ``ensure_local_omnigent_server`` caller), so a record
    from any other attempt fails the match and is dropped, never displayed.

    :param log_path: The failed spawn's captured stdout/stderr log.
    """
    with contextlib.suppress(OSError):
        _atomic_write(_server_failure_record_path(), f"{log_path}\n{os.getpid()}\n")


def _read_log_tail(log_path: Path, max_lines: int = 50) -> str:
    """Return the sanitized last *max_lines* lines of *log_path*.

    Reads at most :data:`_TAIL_MAX_BYTES` from the end of the file (never the
    whole log), strips terminal escape/control sequences, and redacts
    secret-shaped substrings — including URL userinfo such as
    ``postgresql+psycopg://user:password@host`` from a migration error's
    copy-pasteable command — because this text is displayed on terminals and
    routinely ends up pasted into bug reports.

    When the byte window starts mid-file, the chopped first line is discarded
    rather than surfaced: a fragment whose ``scheme://`` prefix fell outside
    the window would evade the URL-userinfo redaction and could leak
    ``user:password@host``.

    :param log_path: Log file to tail.
    :param max_lines: How many trailing lines to keep, e.g. ``50``.
    :returns: The sanitized tail, or a short placeholder when the file is
        empty/unreadable (never raises).
    """
    from omnigent.cli_diagnostics import redact_secrets

    try:
        with log_path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            offset = max(0, size - _TAIL_MAX_BYTES)
            fh.seek(offset)
            raw = fh.read(_TAIL_MAX_BYTES).decode(errors="replace")
    except OSError as exc:
        return f"(could not read log file: {exc})"
    lines = raw.splitlines()
    if not lines:
        return "(empty log file)"
    if offset:
        # The window starts mid-file, so the first decoded line is (almost
        # always) the chopped remainder of a longer line. A fragment whose
        # ``scheme://`` prefix fell outside the window would defeat the
        # URL-userinfo redaction below and leak ``user:password@host`` —
        # exactly what this tail promises to scrub — so drop the partial
        # line entirely: better a missing line than a credential-bearing one.
        del lines[0]
        if not lines:
            return "(log tail suppressed: last line exceeds the tail read window)"
    tail = "\n".join(lines[-max_lines:])
    return redact_secrets(_ANSI_OR_CONTROL.sub("", tail))


def consume_failed_server_log_tail(
    daemon_pid: int | None, max_lines: int = 50
) -> tuple[Path, str] | None:
    """Return (and clear) the failed server spawn's log tail, if attributable.

    In the daemon-owned startup path the server crashes in a subprocess of
    the daemon, so the CLI process never held the failing log's path — but
    the daemon recorded it (with its own PID) via
    :func:`_record_server_startup_failure` just before dying. The record is
    surfaced only when it is *attributable to the attempt the caller was
    waiting on*: the recorded PID must equal *daemon_pid*, and the log's own
    mtime must fall within :data:`_SERVER_LOG_FRESHNESS_S`. Freshness alone
    is not correlation — a record from an earlier failure or a concurrent
    foreground ``omnigent server`` must never be presented as this attempt's
    cause. The record is consumed on read regardless of match, so it can
    never resurface later.

    :param daemon_pid: PID of the daemon this CLI attempt was waiting on,
        or ``None`` when unknown — then nothing can be attributed and the
        result is always ``None``.
    :param max_lines: How many trailing lines to return, e.g. ``50``.
    :returns: ``(log_path, sanitized_tail)``, or ``None`` when there is no
        attributable fresh record (never raises).
    """
    record_path = _server_failure_record_path()
    try:
        lines = record_path.read_text().splitlines()
    except OSError:
        return None
    with contextlib.suppress(OSError):
        record_path.unlink()
    if daemon_pid is None or len(lines) < 2:
        return None
    try:
        recorded_pid = int(lines[1].strip())
    except ValueError:
        return None
    if recorded_pid != daemon_pid or not lines[0].strip():
        return None
    log_path = Path(lines[0].strip())
    try:
        mtime = log_path.stat().st_mtime
    except OSError:
        return None
    if time.time() - mtime > _SERVER_LOG_FRESHNESS_S:
        return None
    return log_path, _read_log_tail(log_path, max_lines)
