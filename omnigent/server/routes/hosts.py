"""REST API routes for hosts (``/v1/hosts``).

Provides endpoints for listing connected hosts and launching
runners on them. The Web UI uses these to let users pick a host
for a new session and trigger runner spawning.

Per ``designs/DAEMON_API.md``, host registration is persisted in
the ``hosts`` DB table, which is the cross-replica source of
truth for ``status``. The in-memory ``HostRegistry`` is
per-replica and is used here only when a route needs the live
``HostConnection`` on the current replica (e.g. proxying a
``host.list_dir`` frame). The list/get endpoints answer purely
from the DB so a host connected to replica B reads back as
``"online"`` from replica A.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
import weakref
from collections.abc import Callable
from dataclasses import replace
from itertools import islice
from typing import Any, Literal, cast
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from packaging.version import InvalidVersion, Version
from pydantic import BaseModel, ConfigDict, Field

from omnigent.db.utils import now_epoch
from omnigent.debug_logging import (
    add_audit_attrs,
    debug_event,
    set_current_runner_id,
    set_current_session_id,
)
from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness, harness_account_key
from omnigent.host.disk_status import DISK_STATUS_INTERVAL_S, disk_level
from omnigent.host.frames import (
    CAP_CLONE_REPOSITORY,
    CAP_HARNESS_ACCOUNTS,
    CAP_HARNESS_LOGIN,
    CAP_HARNESS_REPORT,
    CAP_LONG_SESSION_MESSAGES,
    CAP_REFRESH_HARNESSES,
    HARNESS_NOT_CONFIGURED_ERROR_CODE,
    WORKSPACE_MISSING_ERROR_CODE,
    HostCloneRepositoryFrame,
    HostCreateDirFrame,
    HostDetectCredentialsFrame,
    HostHarnessLoginCancelFrame,
    HostHarnessLoginFrame,
    HostHarnessLogoutFrame,
    HostHarnessReportFrame,
    HostInstallHarnessFrame,
    HostLaunchRunnerFrame,
    HostListDirFrame,
    HostRefreshHarnessesFrame,
    HostStoreSecretFrame,
    HostUpdateHarnessFrame,
    classify_launch_refusal,
    encode_host_frame,
    optional_str_bool_map,
    workspace_missing_message,
)
from omnigent.onboarding.harness_install import (
    ui_credential_configurable_harnesses,
    ui_install_key,
    ui_installable_harnesses,
)
from omnigent.runner.identity import token_bound_runner_id
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.agent_session_scope import require_session_scope
from omnigent.server.auth import AuthProvider
from omnigent.server.feature_flags import (
    Feature,
    FeatureFlags,
    HarnessInstallGate,
    harness_install_enabled,
    resolve_feature_flags,
)
from omnigent.server.host_registry import (
    HarnessLoginState,
    HostConnection,
    HostLaunchResult,
    HostRegistry,
    update_harness_accounts,
)
from omnigent.server.managed_hosts import parse_project_repository
from omnigent.server.project_session_cleanup import runner_binding_options
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._host_access import (
    HOST_LIST_SCOPE_MAX_IDS,
    HOST_LIST_SCOPE_MAX_INPUT_IDS,
    HostAccessCheck,
)
from omnigent.server.routes._host_launch import (
    LAUNCH_TIMEOUT_ENV_VAR,
    host_absent_error,
    resolve_host_launch,
    resolve_host_liveness_window_s,
    resolve_launch_timeout_s,
)
from omnigent.server.routes._workspace_validation import (
    _is_windows_absolute_path,
    restore_host_filesystem_url_path,
)
from omnigent.server.schemas import SessionGitOptions
from omnigent.stores import AgentStore, ConversationStore
from omnigent.stores.host_store import Host, HostStore, host_is_live
from omnigent.stores.permission_store import PermissionStore
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

_HARNESS_LOGIN_TERMINAL_GRACE_S = 5 * 60

# Managed `/hosts/{host_id}` requests are slice-keyed to the host-owning replica;
# self-hosted servers are single-replica. The database CAS remains the fallback.
# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_runner_launch_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _track_runner_launch_cleanup(task: asyncio.Task[None]) -> None:
    """Keep detached launch cleanup alive and report failures."""
    from omnigent.inner.async_utils import track_background_task

    track_background_task(
        task, logger=_logger, failure_message="Detached runner launch cleanup failed"
    )


# Per-call timeout for host.list_dir round-trips. Listing is a single
# scandir + sort on the host side; 5s is generous for transient
# network slowness without making the picker feel hung.
_LIST_DIR_TIMEOUT_S = 5.0
_LIST_DIR_DEFAULT_LIMIT = 20
_LIST_DIR_MAX_LIMIT = 1000
# Per-call timeout for host.create_dir round-trips. mkdir is a single
# fast syscall on the host side; 5s matches list_dir and is generous
# for transient network slowness without making the picker feel hung.
_CREATE_DIR_TIMEOUT_S = 5.0
# A clone runs git for up to the host's CLONE_TIMEOUT_S; wait a margin longer.
_CLONE_REPOSITORY_TIMEOUT_S = 420.0
_MODEL_OPTIONS_TIMEOUT_S = 15.0
# Per-call timeout for host.install_harness round-trips. The host runs
# `npm install -g <pkg>` — install_harness_cli caps that subprocess at 300s —
# then recomputes readiness and sends the result back over the tunnel. The
# server must wait comfortably longer than the 300s subprocess ceiling, not
# just a hair over it: a cold npm install can run near the full cap, and the
# readiness recompute + tunnel round-trip add more on top. 420s (300s + 2min
# headroom) keeps a genuine slow install from timing out at the server while
# the host is still succeeding — a "504 but actually installed" outcome.
_INSTALL_HARNESS_TIMEOUT_S = 420.0
# The report reads local versions and cached latest versions; a stalled host
# should fail the request well before a full install would.
_HARNESS_REPORT_TIMEOUT_S = 60.0
# Task-name prefix marking an in-flight harness update in ``inflight_installs``,
# so the install route can tell an update apart from an install.
_HARNESS_UPDATE_TASK_PREFIX = "harness-update:"


class UpdateHarnessRequest(BaseModel):
    """Request body for ``POST /v1/hosts/{id}/harnesses/{harness}/update``.

    :param force: Update even while sessions are running on the host.
    """

    force: bool = False


# A refresh only probes local CLI state; keep the UI responsive if a host stalls.
_REFRESH_HARNESSES_TIMEOUT_S = 30.0
_HARNESS_ACCOUNTS_REFRESH_TIMEOUT_S = 30.0
_HARNESS_ACCOUNTS_CACHE_S = 60.0
_HARNESS_LOGIN_START_TIMEOUT_S = 30.0
_HARNESS_LOGIN_CANCEL_TIMEOUT_S = 10.0
_HARNESS_LOGOUT_TIMEOUT_S = 30.0


# ``/v1/hosts/{id}/*`` routes share the wrong-replica-vs-offline classification
# with the runner-launch and import paths; the one implementation lives in
# ``_host_launch`` so the sites can't drift.
_host_absent_error = host_absent_error


# The harness-setup frames (install_harness, store_secret, detect_credentials,
# model_options) first shipped in the 0.7.0 host daemon; older daemons drop them
# without replying. ``_require_harness_setup_support`` explains the version floor.
_HARNESS_SETUP_MIN_HOST_VERSION = (0, 7, 0)


def _release_tuple(version: str) -> tuple[int, int, int] | None:
    """Parse the release component of a reported version, PEP 440 style.

    Handles every shape omnigent has shipped — ``"0.6.0"``, ``"0.6.0rc1"``,
    ``"0.13.0.dev0"`` — so a prerelease of an old daemon is still judged
    against the floor rather than falling through as unparseable.

    :param version: Hello-reported version.
    :returns: The release tuple padded to ``(major, minor, patch)``, or
        ``None`` when the version isn't PEP 440 at all.
    """
    try:
        release = Version(version).release
    except InvalidVersion:
        return None
    padded = (*release, 0, 0, 0)[:3]
    return (padded[0], padded[1], padded[2])


def _require_harness_setup_support(host_conn: HostConnection, action: str) -> None:
    """Reject fast when the daemon predates the harness-setup frames.

    Pre-0.7.0 daemons have no handler for these frames and drop them without
    replying, so forwarding one can only end in a timeout misread as an
    unresponsive host. The floor is a version check, not a capability token:
    the frames predate ``HostHelloFrame.capabilities``, and released
    0.15.x/0.16.x daemons advertise tokens without a harness-setup entry while
    serving them. Unparseable versions stay permissive.

    :param host_conn: Live host connection (carries the hello).
    :param action: Human phrase for the rejected action, e.g.
        ``"storing harness credentials"``; lands in the error detail.
    :raises HTTPException: 409 with an update-the-host hint when too old.
    """
    hello = host_conn.hello
    release = _release_tuple(hello.version)
    if release is None or release >= _HARNESS_SETUP_MIN_HOST_VERSION:
        return
    raise HTTPException(
        status_code=409,
        detail=(
            f"host '{hello.name}' runs omnigent {hello.version}, which does not "
            f"support {action} — update omnigent on the host and retry"
        ),
    )


async def _connected_owned_host(
    *,
    request: Request,
    host_id: str,
    auth_provider: AuthProvider | None,
    host_registry: HostRegistry,
    host_store: HostStore,
) -> tuple[Host, HostConnection]:
    """Resolve an owner-authorized host and require its live local tunnel."""
    user_id = require_user(request, auth_provider)
    host = await asyncio.to_thread(host_store.get_host, host_id)
    if host is None:
        raise HTTPException(status_code=404, detail="host not found")
    if user_id is not None and host.user_id != user_id:
        raise HTTPException(status_code=403, detail="not your host")
    conn = host_registry.get(host.host_id)
    if conn is None:
        raise _host_absent_error(host)
    return host, conn


async def _proxy_model_options(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    harness: str,
) -> dict[str, Any]:
    """Ask a host for the model catalog it would use for a new session."""
    from omnigent.server.routes._host_model_options import request_host_model_options

    try:
        return await request_host_model_options(
            host_registry=host_registry,
            host_conn=host_conn,
            harness=harness,
            timeout_s=_MODEL_OPTIONS_TIMEOUT_S,
        )
    except ConnectionError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"host '{host_conn.host_id}' connection lost",
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail=(
                f"host '{host_conn.host_id}' did not resolve model options within "
                f"{_MODEL_OPTIONS_TIMEOUT_S:.0f}s"
            ),
        ) from exc


async def _proxy_list_dir(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    path: str,
    limit: int,
    after: str | None,
    before: str | None,
) -> dict[str, Any]:
    """
    Send a ``host.list_dir`` frame and await the result.

    Mirrors the structure of the workspace validator's
    ``_ask_host_stat``: enqueue the frame, register a future on
    the host connection's ``pending_list_dirs`` map, await with a
    timeout, and clean up in a finally block. The host's WS
    receive loop in ``host_tunnel.py`` resolves the future when
    the result frame arrives.

    :param host_registry: Server-side registry; used to enqueue
        the outbound frame on the host's send queue.
    :param host_conn: Live host connection.
    :param path: Absolute or tilde-prefixed path. The host
        expands ``~`` itself.
    :param limit: Max entries per page; clamped by the route.
    :param after: Optional forward-pagination cursor (entry path).
    :param before: Optional backward-pagination cursor.
    :returns: Dict with the result fields:
        ``status`` (``"ok"`` or ``"failed"``), ``entries`` (list
        of dicts), ``has_more`` (bool), ``error`` (string or
        ``None``).
    :raises HTTPException: 504 on timeout, 502 on connection drop
        or unexpected I/O failure on the host.
    """
    request_id = secrets.token_hex(8)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    host_conn.pending_list_dirs[request_id] = future

    frame = encode_host_frame(
        HostListDirFrame(
            request_id=request_id,
            path=path,
            limit=limit,
            after=after,
            before=before,
        )
    )
    try:
        try:
            host_registry.send_text(host_conn, frame)
        except ConnectionError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"host '{host_conn.host_id}' connection lost",
            ) from exc
        try:
            return await asyncio.wait_for(future, timeout=_LIST_DIR_TIMEOUT_S)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=(
                    f"host '{host_conn.host_id}' did not respond to list_dir "
                    f"within {_LIST_DIR_TIMEOUT_S:.0f}s"
                ),
            ) from exc
    finally:
        # Cleanup runs on every path so a cancelled caller doesn't
        # leave an orphan in the pending dict.
        host_conn.pending_list_dirs.pop(request_id, None)


def _require_host_directory_path(path: str) -> None:
    """Reject paths the host cannot resolve on its own.

    :param path: Caller-supplied directory path.
    :raises HTTPException: 400 when empty, containing NUL, or not absolute or
        tilde-prefixed. A relative path has no stable meaning on the host.
    """
    if not path.strip():
        raise HTTPException(status_code=400, detail="path must not be empty")
    if "\x00" in path:
        raise HTTPException(
            status_code=400,
            detail="path must not contain NUL bytes",
        )
    if not (path.startswith(("/", "~", "\\\\")) or _is_windows_absolute_path(path)):
        raise HTTPException(
            status_code=400,
            detail="path must be absolute or tilde-prefixed",
        )


async def _proxy_create_dir(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    path: str,
) -> dict[str, Any]:
    """
    Send a ``host.create_dir`` frame and await the result.

    Mirrors :func:`_proxy_list_dir`: enqueue the frame, register a
    future on the host connection's ``pending_create_dirs`` map, await
    with a timeout, and clean up in a finally block. The host's WS
    receive loop in ``host_tunnel.py`` resolves the future when the
    result frame arrives.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection.
    :param path: Absolute or tilde-prefixed directory to create. The
        host expands ``~`` itself.
    :returns: Dict with the result fields: ``status`` (``"ok"`` or
        ``"failed"``), ``path`` (created absolute path or ``None``),
        ``error`` (string or ``None``).
    :raises HTTPException: 504 on timeout, 502 on connection drop.
    """
    request_id = secrets.token_hex(8)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    host_conn.pending_create_dirs[request_id] = future

    frame = encode_host_frame(
        HostCreateDirFrame(
            request_id=request_id,
            path=path,
        )
    )
    try:
        try:
            host_registry.send_text(host_conn, frame)
        except ConnectionError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"host '{host_conn.host_id}' connection lost",
            ) from exc
        try:
            return await asyncio.wait_for(future, timeout=_CREATE_DIR_TIMEOUT_S)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=(
                    f"host '{host_conn.host_id}' did not respond to create_dir "
                    f"within {_CREATE_DIR_TIMEOUT_S:.0f}s"
                ),
            ) from exc
    finally:
        # Cleanup runs on every path so a cancelled caller doesn't
        # leave an orphan in the pending dict.
        host_conn.pending_create_dirs.pop(request_id, None)


async def _proxy_clone_repository(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    url: str,
    branch: str | None,
    path: str,
) -> dict[str, Any]:
    """Send a ``host.clone_repository`` frame and await the result.

    Mirrors :func:`_proxy_create_dir`, with the future kept on
    ``pending_clones``. A dropped tunnel fails the future with ``ConnectionError``.

    :param host_registry: Server-side registry used to enqueue the frame.
    :param host_conn: Live host connection.
    :param url: Validated clone URL, without a ``#`` fragment.
    :param branch: Validated branch, or ``None`` for the remote default.
    :param path: Destination directory, expanded by the host.
    :returns: Dict with ``status``, ``path``, ``error`` and ``error_code``.
    :raises HTTPException: 502 when the tunnel drops, 504 on timeout.
    """
    request_id = secrets.token_hex(8)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    host_conn.pending_clones[request_id] = future

    frame = encode_host_frame(
        HostCloneRepositoryFrame(
            request_id=request_id,
            url=url,
            path=path,
            branch=branch,
        )
    )
    lost_contact = (
        f"host '{host_conn.host_id}' lost contact while cloning; the clone may still "
        "finish, so check the destination before retrying"
    )
    try:
        try:
            host_registry.send_text(host_conn, frame)
            return await asyncio.wait_for(future, timeout=_CLONE_REPOSITORY_TIMEOUT_S)
        except ConnectionError as exc:
            raise HTTPException(status_code=502, detail=lost_contact) from exc
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=(
                    f"host '{host_conn.host_id}' did not finish cloning within "
                    f"{_CLONE_REPOSITORY_TIMEOUT_S:.0f}s; the clone may still finish, "
                    "so check the destination before retrying"
                ),
            ) from exc
    finally:
        host_conn.pending_clones.pop(request_id, None)


async def _proxy_install_harness(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    harness: str,
) -> dict[str, Any]:
    """
    Send a ``host.install_harness`` frame and await the result.

    Mirrors :func:`_proxy_create_dir`: register a future on the host
    connection's ``pending_installs`` map, enqueue the frame, await with a
    timeout, and clean up in a finally block. ``host_tunnel.py``'s receive
    loop resolves the future when the result frame arrives.

    :param host_registry: Server-side registry; used to enqueue the outbound
        frame on the host's send queue.
    :param host_conn: Live host connection.
    :param harness: The UI harness identifier to install, e.g. ``"claude"``.
    :returns: Dict with the result fields: ``status`` (``"ok"`` /
        ``"failed"``), ``configured_harnesses`` (the refreshed readiness map or
        ``None``), ``version`` (the installed CLI version or ``None``),
        ``gateway_inference`` (the refreshed per-harness
        AI-Gateway-backed inference map or ``None``), ``error`` (string or
        ``None``).
    :raises HTTPException: 504 on timeout, 502 on connection drop.
    """
    request_id = secrets.token_hex(8)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    host_conn.pending_installs[request_id] = future

    frame = encode_host_frame(
        HostInstallHarnessFrame(
            request_id=request_id,
            harness=harness,
        )
    )
    try:
        try:
            host_registry.send_text(host_conn, frame)
        except ConnectionError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"host '{host_conn.host_id}' connection lost",
            ) from exc
        try:
            return await asyncio.wait_for(future, timeout=_INSTALL_HARNESS_TIMEOUT_S)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=(
                    f"host '{host_conn.host_id}' did not respond to install_harness "
                    f"within {_INSTALL_HARNESS_TIMEOUT_S:.0f}s"
                ),
            ) from exc
    finally:
        # Cleanup runs on every path so a cancelled caller doesn't
        # leave an orphan in the pending dict.
        host_conn.pending_installs.pop(request_id, None)


async def _send_host_request_and_wait(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    pending: dict[str, asyncio.Future[dict[str, Any]]],
    build_frame: Callable[[str], Any],
    timeout_s: float,
    action: str,
) -> dict[str, Any]:
    """Send one host request frame and await the reply future it resolves.

    The host's tunnel loop resolves ``pending[request_id]`` when the matching
    result frame arrives; the entry is removed on every exit path.

    :param build_frame: Builds the outbound frame from the generated request id.
    :param action: Human phrase for timeout messages, e.g. ``"harness report"``.
    :raises HTTPException: 502 when the connection drops, 504 on timeout.
    """
    request_id = secrets.token_hex(8)
    future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    pending[request_id] = future
    try:
        try:
            host_registry.send_text(host_conn, encode_host_frame(build_frame(request_id)))
        except ConnectionError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"host '{host_conn.host_id}' connection lost",
            ) from exc
        try:
            return await asyncio.wait_for(future, timeout=timeout_s)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=(
                    f"host '{host_conn.host_id}' did not respond to {action} "
                    f"within {timeout_s:.0f}s"
                ),
            ) from exc
    finally:
        pending.pop(request_id, None)


async def _proxy_harness_report(
    *, host_registry: HostRegistry, host_conn: HostConnection, check_latest: bool
) -> dict[str, Any]:
    """Ask a host for its per-harness version report (see ``host.harness_report``)."""
    return await _send_host_request_and_wait(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_harness_reports,
        build_frame=lambda request_id: HostHarnessReportFrame(
            request_id=request_id, check_latest=check_latest
        ),
        timeout_s=_HARNESS_REPORT_TIMEOUT_S,
        action="harness report",
    )


async def _proxy_update_harness(
    *, host_registry: HostRegistry, host_conn: HostConnection, harness: str, force: bool
) -> dict[str, Any]:
    """Ask a host to upgrade one harness CLI and verify it (``host.update_harness``)."""
    return await _send_host_request_and_wait(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_harness_updates,
        build_frame=lambda request_id: HostUpdateHarnessFrame(
            request_id=request_id, harness=harness, force=force
        ),
        timeout_s=_INSTALL_HARNESS_TIMEOUT_S,
        action="update_harness",
    )


async def _proxy_refresh_harnesses(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
) -> dict[str, Any]:
    """Forward a forced harness-readiness probe and await its result."""
    request_id = secrets.token_hex(8)
    return await proxy_host_rpc(
        host_registry=host_registry,
        host_conn=host_conn,
        request_id=request_id,
        pending=host_conn.pending_harness_refreshes,
        frame=HostRefreshHarnessesFrame(request_id=request_id),
        timeout_s=_REFRESH_HARNESSES_TIMEOUT_S,
        action="refresh harnesses",
    )


async def proxy_host_rpc(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    request_id: str,
    pending: dict[str, asyncio.Future[dict[str, Any]]],
    frame: Any,
    timeout_s: float,
    action: str,
) -> dict[str, Any]:
    """Send one host frame and settle its correlated future on every path."""
    future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    pending[request_id] = future
    try:
        host_registry.send_text(host_conn, encode_host_frame(frame))
        return await asyncio.wait_for(future, timeout=timeout_s)
    except ConnectionError as exc:
        raise HTTPException(
            status_code=502, detail=f"host '{host_conn.host_id}' connection lost"
        ) from exc
    except TimeoutError as exc:
        raise HTTPException(
            status_code=504,
            detail=f"host did not {action} within {timeout_s:.0f}s",
        ) from exc
    finally:
        pending.pop(request_id, None)


async def _proxy_harness_login_start(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    harness: str,
    login_id: str,
) -> dict[str, Any]:
    """Start a host-owned device login and await its public device fields."""
    request_id = secrets.token_hex(8)
    try:
        return await proxy_host_rpc(
            host_registry=host_registry,
            host_conn=host_conn,
            request_id=request_id,
            pending=host_conn.pending_harness_login_starts,
            frame=HostHarnessLoginFrame(
                request_id=request_id,
                harness=harness,
                login_id=login_id,
            ),
            timeout_s=_HARNESS_LOGIN_START_TIMEOUT_S,
            action="start harness login",
        )
    except HTTPException as exc:
        if exc.status_code == 504:
            with contextlib.suppress(HTTPException):
                await _proxy_harness_login_cancel(
                    host_registry=host_registry,
                    host_conn=host_conn,
                    login_id=login_id,
                )
        raise


async def _proxy_harness_login_cancel(
    *, host_registry: HostRegistry, host_conn: HostConnection, login_id: str
) -> dict[str, Any]:
    """Cancel a host-owned device login."""
    request_id = secrets.token_hex(8)
    return await proxy_host_rpc(
        host_registry=host_registry,
        host_conn=host_conn,
        request_id=request_id,
        pending=host_conn.pending_harness_login_cancels,
        frame=HostHarnessLoginCancelFrame(request_id=request_id, login_id=login_id),
        timeout_s=_HARNESS_LOGIN_CANCEL_TIMEOUT_S,
        action="cancel harness login",
    )


async def _proxy_harness_logout(
    *, host_registry: HostRegistry, host_conn: HostConnection, harness: str
) -> dict[str, Any]:
    """Log a harness out on the host and await refreshed account state."""
    request_id = secrets.token_hex(8)
    return await proxy_host_rpc(
        host_registry=host_registry,
        host_conn=host_conn,
        request_id=request_id,
        pending=host_conn.pending_harness_logouts,
        frame=HostHarnessLogoutFrame(request_id=request_id, harness=harness),
        timeout_s=_HARNESS_LOGOUT_TIMEOUT_S,
        action="log the harness out",
    )


# The credential write is local keychain/file I/O on the host — fast, unlike the
# npm install — so a short timeout is plenty and surfaces a hung host quickly.
_STORE_SECRET_TIMEOUT_S = 30.0


async def _proxy_store_secret(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    frame: HostStoreSecretFrame,
) -> dict[str, Any]:
    """Forward a ``host.store_secret`` frame and await the result.

    Mirrors :func:`_proxy_install_harness`: register a future on the host
    connection's ``pending_secret_writes`` map, enqueue the frame, await with a
    timeout, and clean up in a finally block. The server never inspects,
    persists, or logs the secret in *frame* — it is a pass-through to the host
    daemon, which does the write on the runner.

    :param host_registry: Server-side registry; used to enqueue the frame.
    :param host_conn: Live host connection.
    :param frame: The store-secret frame to forward (carries the secret).
    :returns: Dict with ``status`` / ``configured_harnesses`` /
        ``gateway_inference`` / ``error``.
    :raises HTTPException: 504 on timeout, 502 on connection drop.
    """
    request_id = frame.request_id
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    host_conn.pending_secret_writes[request_id] = future
    try:
        try:
            host_registry.send_text(host_conn, encode_host_frame(frame))
        except ConnectionError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"host '{host_conn.host_id}' connection lost",
            ) from exc
        try:
            return await asyncio.wait_for(future, timeout=_STORE_SECRET_TIMEOUT_S)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=(
                    f"host '{host_conn.host_id}' did not respond to store_secret "
                    f"within {_STORE_SECRET_TIMEOUT_S:.0f}s"
                ),
            ) from exc
    finally:
        host_conn.pending_secret_writes.pop(request_id, None)


async def _proxy_detect_credentials(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
) -> dict[str, Any]:
    """Forward a ``host.detect_credentials`` frame and await the result.

    Mirrors :func:`_proxy_store_secret`. The result carries only non-secret
    descriptors (family + source label + env var name).

    :param host_registry: Server-side registry; used to enqueue the frame.
    :param host_conn: Live host connection.
    :returns: Dict with a ``credentials`` list of non-secret descriptors.
    :raises HTTPException: 504 on timeout, 502 on connection drop.
    """
    request_id = secrets.token_hex(8)
    loop = asyncio.get_running_loop()
    future: asyncio.Future[dict[str, Any]] = loop.create_future()
    host_conn.pending_credential_detects[request_id] = future
    frame = encode_host_frame(HostDetectCredentialsFrame(request_id=request_id))
    try:
        try:
            host_registry.send_text(host_conn, frame)
        except ConnectionError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"host '{host_conn.host_id}' connection lost",
            ) from exc
        try:
            return await asyncio.wait_for(future, timeout=_STORE_SECRET_TIMEOUT_S)
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail=(
                    f"host '{host_conn.host_id}' did not respond to detect_credentials "
                    f"within {_STORE_SECRET_TIMEOUT_S:.0f}s"
                ),
            ) from exc
    finally:
        host_conn.pending_credential_detects.pop(request_id, None)


class CreateDirectoryRequest(BaseModel):
    """Request body for ``POST /v1/hosts/{host_id}/directories``.

    :param path: Absolute path of the directory to create on the host
        machine, e.g. ``"/Users/corey/projects/new-app"``, or a
        tilde-prefixed path (``"~/scratch"``) the host expands against
        its own process owner. Missing parents are created.
    """

    path: str


class CloneRepositoryRequest(BaseModel):
    """Request body for ``POST /v1/hosts/{host_id}/repositories/clone``.

    :param url: Clone URL, e.g. ``"https://git.example.com/team/app.git"``. Must not
        embed credentials.
    :param branch: Optional branch to check out, e.g. ``"main"``; ``None`` clones
        the remote default.
    :param path: Absolute or tilde-prefixed destination that must not exist yet,
        e.g. ``"~/code/app"``. Its parent folder must already exist.
    """

    url: str
    branch: str | None = None
    path: str


class StoreHarnessCredentialRequest(BaseModel):
    """Request body for ``POST /v1/hosts/{id}/harnesses/{harness}/credential``.

    Carries the credential in the body (never the URL). The secret field is
    optional so the ``adopt`` kind — which references an existing host env var
    by name rather than sending a value — can omit it.

    :param kind: ``"key"`` (a vendor API key), ``"gateway"`` (a compatible
        proxy at ``base_url``), or ``"adopt"`` (reference host env ``env_var``).
    :param secret: The API key / gateway token for ``key`` / ``gateway``;
        ``None`` for ``adopt``.
    :param base_url: The gateway base URL, required for ``kind="gateway"``.
    :param default_model: Optional family default model id to pin.
    :param wire_api: Optional OpenAI wire protocol (``"chat"`` / ``"responses"``).
    :param env_var: For ``kind="adopt"``, the host env var to reference.
    """

    kind: str
    secret: str | None = None
    base_url: str | None = None
    default_model: str | None = None
    wire_api: str | None = None
    env_var: str | None = None


DiskLevel = Literal["normal", "low", "critical"]
_DISK_LEVEL_NAMES: tuple[DiskLevel, ...] = ("normal", "low", "critical")


class DiskVolumeStatus(BaseModel):
    path: str
    free_bytes: int
    total_bytes: int
    level: DiskLevel


class DiskStatus(BaseModel):
    level: DiskLevel
    checked_at: float
    volumes: list[DiskVolumeStatus]


class HostDiskStatusResponse(BaseModel):
    """Host details with an optional, advisory disk report."""

    model_config = ConfigDict(extra="allow")
    disk_status: DiskStatus | None = None


class HostListDiskStatusResponse(BaseModel):
    hosts: list[HostDiskStatusResponse] = Field(default_factory=list)


def _disk_status(host_registry: HostRegistry, host_id: str) -> dict[str, Any] | None:
    conn = host_registry.get(host_id)
    if (
        conn is None
        or conn.disk_status is None
        or conn.disk_checked_at is None
        or time.time() - conn.disk_checked_at > 2 * DISK_STATUS_INTERVAL_S
    ):
        return None
    volumes = conn.disk_status.volumes
    levels = [disk_level(v.free_bytes, v.total_bytes) for v in volumes]
    return {
        "level": _DISK_LEVEL_NAMES[max(levels, default=0)],
        "checked_at": conn.disk_checked_at,
        "volumes": [
            {
                "path": v.path,
                "free_bytes": v.free_bytes,
                "total_bytes": v.total_bytes,
                "level": _DISK_LEVEL_NAMES[level],
            }
            for v, level in zip(volumes, levels, strict=True)
        ],
    }


class HostModelOptionsResponse(BaseModel):
    """Pre-launch model choices resolved by a host harness.

    ``error`` carries the host's reason for an empty catalog — a probe that
    failed on the host is not a transport failure, so the request still
    succeeds and the picker can say WHY it is empty instead of a generic
    "Models unavailable".
    """

    models: list[dict[str, Any]]
    routable_models: list[str]
    error: str | None = None


class LaunchRunnerRequest(BaseModel):
    """Request body for ``POST /v1/hosts/{host_id}/runners``.

    :param session_id: Session to bind the new runner to, e.g.
        ``"conv_abc123"``.
    :param workspace: Absolute path on the host machine to use
        as the runner's working directory, e.g.
        ``"/Users/corey/projects/frontend"``. When ``git`` is set,
        this is interpreted as the source repository directory and
        the runner starts in the created worktree instead.
    :param git: Optional git worktree options. In create mode the
        server creates a worktree for a new branch off ``workspace`` on
        the host and binds the runner to it (the fork-resume path;
        mirrors ``POST /v1/sessions``). In bind mode
        (``existing_worktree=True``) ``workspace`` already IS a
        worktree — no worktree is created; ``branch_name`` is recorded
        as the session's ``git_branch`` for display and opt-in cleanup.
        ``None`` binds ``workspace`` directly. ``host_id`` is always
        present (it is in the path), so no host check is needed here.
    :param session_env_handoff_id: Opaque, non-secret ID of the launching
        CLI's local forwarded-environment file, relayed to the host so only
        this launch's runner consumes it. ``None`` when nothing is forwarded.
    """

    session_id: str
    workspace: str
    git: SessionGitOptions | None = None
    session_env_handoff_id: str | None = Field(
        default=None, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"
    )


async def _resolve_agent_spec_cwd(
    conv: Conversation,
    agent_store: AgentStore,
    agent_cache: AgentCache,
) -> str | None:
    """
    Read the bound agent's ``os_env.cwd`` for workspace-boundary checks.

    :param conv: The session/conversation a runner is launching for.
    :param agent_store: Store to resolve ``conv.agent_id`` to an agent.
    :param agent_cache: Cache to load the agent's parsed spec.
    :returns: The agent's ``os_env.cwd`` (absolute or relative), or
        ``None`` when the session has no agent, no bundle, or no
        ``os_env`` block (headless / unconstrained boundary).
    """
    if conv.agent_id is None:
        return None
    agent = await asyncio.to_thread(agent_store.get, conv.agent_id)
    if agent is None or agent.bundle_location is None:
        return None
    loaded = await asyncio.to_thread(
        agent_cache.load, agent.id, agent.bundle_location, expand_env=agent.operator_authored
    )
    os_env = getattr(loaded.spec, "os_env", None)
    return getattr(os_env, "cwd", None) if os_env is not None else None


async def _resolve_agent_harness(
    conv: Conversation,
    agent_store: AgentStore,
    agent_cache: AgentCache,
) -> str | None:
    """
    Read the bound agent's canonical harness for the launch frame.

    Mirrors :func:`_resolve_agent_spec_cwd` — same resolution chain,
    different spec field. The harness rides on the
    ``host.launch_runner`` frame so the host can refuse an
    unconfigured harness before spawning.

    :param conv: The session/conversation a runner is launching for.
    :param agent_store: Store to resolve ``conv.agent_id`` to an agent.
    :param agent_cache: Cache to load the agent's parsed spec.
    :returns: The canonical harness id, e.g. ``"claude-sdk"``, or
        ``None`` when the session has no agent or no bundle (the host
        then skips the configuration check — fail open).
    """
    if conv.agent_id is None:
        return None
    agent = await asyncio.to_thread(agent_store.get, conv.agent_id)
    if agent is None or agent.bundle_location is None:
        return None
    loaded = await asyncio.to_thread(
        agent_cache.load, agent.id, agent.bundle_location, expand_env=agent.operator_authored
    )
    return canonicalize_harness(loaded.spec.executor.harness_kind)


def create_hosts_router(
    host_registry: HostRegistry,
    host_store: HostStore,
    conversation_store: ConversationStore,
    *,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
    feature_flags: FeatureFlags | None = None,
    harness_install: HarnessInstallGate | None = None,
) -> APIRouter:
    """Build the router for host REST endpoints.

    Mounted with ``prefix="/v1"`` so paths are ``/v1/hosts/...``.

    :param host_registry: In-memory registry of live host
        connections on this replica.
    :param host_store: Persistent store for host registrations.
    :param conversation_store: Conversation store for reading and
        updating session rows (runner_id, host_id).
    :param auth_provider: Optional auth provider for user identity.
    :param permission_store: Session permission store, used to verify
        the caller owns the session a runner is launched for. ``None``
        disables the session-owner check (single-user/local).
    :param agent_store: Agent store used to resolve a session's agent
        for workspace-boundary validation on runner launch (W6). When
        ``None`` (non-production wiring), the boundary check is skipped;
        :func:`omnigent.server.app.create_app` always supplies it.
    :param agent_cache: Agent-spec cache used to read the agent's
        ``os_env.cwd`` boundary. Paired with ``agent_store``.
    :param feature_flags: Immutable deployment release-feature snapshot.
        When omitted, resolves ``OMNIGENT_FEATURES`` at router construction.
    :param harness_install: Optional static or per-request harness-install gate.
        When omitted, the feature snapshot decides.
    :returns: A FastAPI router with host endpoints.
    """
    flags = feature_flags or resolve_feature_flags()
    harness_install_gate: HarnessInstallGate = (
        flags.enabled(Feature.HARNESS_INSTALL) if harness_install is None else harness_install
    )
    router = APIRouter(dependencies=[Depends(HostAccessCheck(auth_provider))])

    def require_harness_install() -> None:
        if not harness_install_enabled(harness_install_gate):
            raise HTTPException(status_code=404, detail="not found")

    def prune_terminal_harness_logins(conn: HostConnection) -> None:
        cutoff = now_epoch() - _HARNESS_LOGIN_TERMINAL_GRACE_S
        for login_id, state in list(conn.harness_logins.items()):
            if state.terminal_at is not None and state.terminal_at <= cutoff:
                conn.harness_logins.pop(login_id, None)

    async def apply_harness_snapshot(
        host_id: str,
        conn: HostConnection,
        result: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        result_configured = result.get("configured_harnesses")
        result_accounts = result.get("harness_accounts")
        if isinstance(result_configured, dict):
            await asyncio.to_thread(
                host_store.update_harness_readiness,
                host_id,
                result_configured,
            )
            conn.hello.configured_harnesses = dict(result_configured)
        if isinstance(result_accounts, dict):
            update_harness_accounts(conn, result_accounts)
        return conn.hello.configured_harnesses, conn.hello.harness_accounts

    @router.get("/hosts", responses={200: {"model": HostListDiskStatusResponse}})
    async def list_hosts(request: Request) -> dict[str, list[dict[str, Any]]]:
        """List all hosts owned by the authenticated user.

        Returns both online and offline hosts, with live runner
        information for online hosts.

        :param request: The incoming request (for auth).
        :returns: ``{"hosts": [...]}`` with host details — ``host_id``,
            ``name``, ``owner``, ``status``, ``sandbox_provider``,
            ``configured_harnesses``, and ``gateway_inference`` (``None`` when
            no connected host has reported it to this replica).
        """
        # require_user: unauthenticated callers 401. user_id is None
        # only when auth is disabled entirely — there the single-user
        # server's hosts are owned by the reserved "local" user.
        user_id = require_user(request, auth_provider)
        scope = getattr(request.app.state, "host_list_scope", None)
        host_ids = (
            await scope(request, user_id) if scope is not None and user_id is not None else None
        )
        if host_ids is not None:
            if isinstance(host_ids, (str, bytes)):
                raise HTTPException(
                    status_code=500,
                    detail="host list scope must return an iterable of host id strings",
                )
            host_ids = list(islice(host_ids, HOST_LIST_SCOPE_MAX_INPUT_IDS + 1))
            if len(host_ids) > HOST_LIST_SCOPE_MAX_INPUT_IDS:
                raise HTTPException(
                    status_code=500,
                    detail=(
                        f"host list scope exceeds {HOST_LIST_SCOPE_MAX_INPUT_IDS} input host ids"
                    ),
                )
            host_ids = list(
                dict.fromkeys(normalize_uuid(host_id) or host_id for host_id in host_ids)
            )
            if len(host_ids) > HOST_LIST_SCOPE_MAX_IDS:
                raise HTTPException(
                    status_code=500,
                    detail=f"host list scope exceeds {HOST_LIST_SCOPE_MAX_IDS} distinct host ids",
                )
            scoped_hosts = await asyncio.to_thread(host_store.get_hosts, set(host_ids))
            hosts = []
            for host_id in host_ids:
                host = scoped_hosts.get(host_id)
                if host is not None and host.user_id == user_id:
                    hosts.append(host)
        elif user_id is None:
            hosts = await asyncio.to_thread(host_store.list_hosts, "local")
        else:
            hosts = await asyncio.to_thread(host_store.list_hosts, user_id)

        # One clock for the whole batch so every host is classified
        # against a consistent "now" (host_is_live's documented idiom).
        now = now_epoch()
        # Liveness freshness window: a deployment can configure it
        # (create_app(host_liveness_ttl_s=...)); falls back to the module
        # default when unset or invalid.
        ttl_s = resolve_host_liveness_window_s(
            getattr(request.app.state, "host_liveness_ttl_s", None)
        )
        harness_setup_enabled = harness_install_enabled(harness_install_gate)
        result: list[dict[str, Any]] = []
        for host in hosts:
            # Status comes from the DB, not host_registry. The registry
            # is per-replica; if a host is connected to replica B and
            # this request lands on replica A, A's registry won't know
            # about it. The hosts table is the cross-replica source of
            # truth — written by the tunnel endpoint on the replica
            # that owns the connection (upsert_on_connect / set_offline).
            # A stored "online" is only trusted if the host was seen
            # recently: a crashed host never runs set_offline and would
            # otherwise show as online forever in the picker.
            conn = host_registry.get(host.host_id)
            item: dict[str, Any] = {
                "disk_status": _disk_status(host_registry, host.host_id),
                "host_id": host.host_id,
                "name": host.name,
                "owner": host.user_id,
                "status": "online" if host_is_live(host, now=now, ttl_s=ttl_s) else "offline",
                # Non-None marks a server-managed sandbox host (e.g.
                # "modal"). Clients use it to hide sandbox-backed
                # hosts from manual host pickers — they are launch
                # targets the server creates on demand, not
                # user-connectable machines.
                "sandbox_provider": host.sandbox_provider,
                "configured_harnesses": host.configured_harnesses,
                # Held in memory from the host's connect handshake, not the
                # hosts row. ``None`` means this replica has no report yet —
                # emitted as-is so a client can tell "unknown" from "not
                # gateway-backed".
                "gateway_inference": host_registry.gateway_inference(host.host_id),
                "interactive_shells": host_registry.interactive_shells(host.host_id),
                "workspace_file_mentions": conn.hello.workspace_file_mentions if conn else None,
                # False also when another replica holds the tunnel: unverified.
                "long_session_messages_supported": bool(
                    conn is not None and CAP_LONG_SESSION_MESSAGES in conn.hello.capabilities
                ),
            }
            if (
                harness_setup_enabled
                and conn is not None
                and CAP_HARNESS_ACCOUNTS in conn.hello.capabilities
                and conn.hello.harness_accounts is not None
            ):
                item["harness_accounts"] = conn.hello.harness_accounts
            if harness_setup_enabled:
                item["harness_accounts_supported"] = bool(
                    conn is not None and CAP_HARNESS_ACCOUNTS in conn.hello.capabilities
                )
                item["harness_login_supported"] = bool(
                    conn is not None and CAP_HARNESS_LOGIN in conn.hello.capabilities
                )
            result.append(item)
        return {"hosts": result}

    @router.get("/hosts/{host_id}", responses={200: {"model": HostDiskStatusResponse}})
    async def get_host(
        request: Request, host_id: str, include: str | None = Query(default=None)
    ) -> dict[str, Any]:
        """Get details for a single host.

        :param request: The incoming request (for auth).
        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :returns: Host details dict — the ``list_hosts`` fields (including
            ``gateway_inference``, ``None`` when unreported) plus ``runners``.
        :raises HTTPException: 404 if the host does not exist.
        """
        # require_user: with an auth provider configured, an
        # unauthenticated caller must get 401 here — get_user_id would
        # return None and the ownership check below would be skipped,
        # exposing another user's host. user_id is None only when auth
        # is disabled entirely (single-user server).
        user_id = require_user(request, auth_provider)
        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")

        # Status comes from the DB so the answer is consistent across
        # replicas, gated on the liveness freshness window — see
        # list_hosts above for the full rationale (incl. the deployment-
        # configurable window).
        ttl_s = resolve_host_liveness_window_s(
            getattr(request.app.state, "host_liveness_ttl_s", None)
        )
        conn = host_registry.get(host.host_id)
        harness_setup_enabled = harness_install_enabled(harness_install_gate)
        result: dict[str, Any] = {
            "disk_status": _disk_status(host_registry, host.host_id),
            "host_id": host.host_id,
            "name": host.name,
            "owner": host.user_id,
            "status": "online" if host_is_live(host, ttl_s=ttl_s) else "offline",
            # Same semantics as list_hosts: non-None marks a
            # server-managed sandbox host (e.g. "modal").
            "sandbox_provider": host.sandbox_provider,
            "configured_harnesses": host.configured_harnesses,
            # Same semantics as list_hosts: reported on connect and held in
            # memory, so ``None`` is "no report on this replica yet".
            "gateway_inference": host_registry.gateway_inference(host.host_id),
            "interactive_shells": host_registry.interactive_shells(host.host_id),
            "workspace_file_mentions": conn.hello.workspace_file_mentions if conn else None,
            "long_session_messages_supported": bool(
                conn is not None and CAP_LONG_SESSION_MESSAGES in conn.hello.capabilities
            ),
            "runners": [],
        }
        if (
            harness_setup_enabled
            and conn is not None
            and CAP_HARNESS_ACCOUNTS in conn.hello.capabilities
            and conn.hello.harness_accounts is not None
        ):
            result["harness_accounts"] = conn.hello.harness_accounts
        if harness_setup_enabled:
            result["harness_accounts_supported"] = bool(
                conn is not None and CAP_HARNESS_ACCOUNTS in conn.hello.capabilities
            )
            result["harness_login_supported"] = bool(
                conn is not None and CAP_HARNESS_LOGIN in conn.hello.capabilities
            )
        catalog = getattr(request.app.state, "sandbox_profiles", None)
        if include == "sandbox_profile" and catalog is not None:
            try:
                snapshot = await asyncio.to_thread(catalog.get_host_snapshot, host_id)
                result["sandbox_profile"] = (
                    {
                        key: value
                        for key, value in snapshot.items()
                        if key not in ("user_id", "workspace_id")
                    }
                    if snapshot
                    else None
                )
            except HTTPException as exc:
                result["sandbox_profile"] = None
                result["sandbox_profile_error"] = exc.detail
        return result

    @router.get("/hosts/{host_id}/harnesses/{harness}/model-options")
    async def get_host_model_options(
        request: Request,
        host_id: str,
        harness: str,
    ) -> HostModelOptionsResponse:
        """Return pre-launch model choices resolved by the selected host.

        A preview of the host's ambient default catalog, not a binding
        snapshot: launch re-resolves with the session's agent spec, and the
        in-session picker reflects that launch snapshot once the runner is up.

        :raises HTTPException: 404 when the host is unknown, 403 when not the
            owner, 409 when offline or the host daemon is too old to list model
            options, 502 on host-side failure, 504 on timeout.
        """
        user_id = require_user(request, auth_provider)
        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")
        conn = host_registry.get(host.host_id)
        if conn is None:
            raise _host_absent_error(host)
        _require_harness_setup_support(conn, "pre-launch model listing")

        result = await _proxy_model_options(
            host_registry=host_registry,
            host_conn=conn,
            harness=canonicalize_harness(harness) or harness,
        )
        if result.get("status") != "ok":
            raise HTTPException(
                status_code=502,
                detail=str(result.get("error") or "host model-options lookup failed"),
            )
        models = result.get("models")
        routable = result.get("routable_models")
        error = result.get("error")
        return HostModelOptionsResponse(
            models=(
                [model for model in models if isinstance(model, dict)]
                if isinstance(models, list)
                else []
            ),
            # Every id the harness's endpoint routes: the picker names one
            # row per model, while a launch takes an exact id.
            routable_models=(
                [m for m in routable if isinstance(m, str)] if isinstance(routable, list) else []
            ),
            error=error if isinstance(error, str) and error else None,
        )

    @router.post("/hosts/{host_id}/runners")
    async def launch_runner(
        request: Request,
        host_id: str,
        body: LaunchRunnerRequest,
    ) -> dict[str, Any]:
        """Launch a runner on a host for a session.

        Generates a binding token, writes the expected runner_id
        to the session row, sends the launch command to the host,
        and waits for the host's acknowledgement.

        :param request: The incoming request (for auth).
        :param host_id: Target host, e.g. ``"host_a1b2c3d4..."``.
        :param body: Launch request with ``session_id`` and
            ``workspace``.
        :returns: ``{"runner_id": ..., "status": "launching"}``.
        :raises HTTPException: 404 if host not found, 409 if host
            offline, 403 if caller doesn't own the host, 400 if
            session already has a runner.
        """
        # require_user: resolve_host_launch skips its ownership checks
        # for user_id=None (the auth-disabled single-user case), so an
        # unauthenticated caller slipping through as None could launch
        # a runner on another user's host. 401 instead.
        user_id = require_user(request, auth_provider)

        await require_session_scope(request, body.session_id)
        # Authorize against BOTH the host and the session before
        # spawning anything (see _host_launch for the threat model).
        target = await asyncio.to_thread(
            resolve_host_launch,
            user_id=user_id,
            host_id=host_id,
            session_id=body.session_id,
            host_store=host_store,
            host_registry=host_registry,
            conversation_store=conversation_store,
            permission_store=permission_store,
            sandbox_profiles=getattr(request.app.state, "sandbox_profiles", None),
        )
        conn = target.conn
        if target.conv.family_id is not None and flags.enabled(Feature.SIBLING_SESSIONS):
            from omnigent.server.session_families import require_sibling_destination

            await asyncio.to_thread(
                require_sibling_destination,
                request,
                target.conv.host_id,
                host_id=host_id,
                host_type="external",
            )
        if agent_store is not None and agent_cache is not None:
            from omnigent.server.runtime_compatibility import require_session_runtime_support

            await asyncio.to_thread(
                require_session_runtime_support,
                target.conv,
                conn.hello.capabilities,
                component="host",
                agent_store=agent_store,
                agent_cache=agent_cache,
            )
        set_current_session_id(body.session_id)
        add_audit_attrs(session_id=body.session_id, host_id=host_id)

        # W6: validate the requested workspace against the agent's
        # os_env.cwd sandbox boundary BEFORE binding — the same check
        # POST /v1/sessions enforces. Without it, an owner could bind a
        # workspace outside the agent's declared boundary via this
        # shortcut and escape the sandbox. validate_workspace also
        # canonicalizes the path (realpath) for storage. Skipped only
        # when the router was wired without an agent cache (non-prod
        # test wiring); create_app always supplies one.
        workspace = body.workspace
        if agent_store is not None and agent_cache is not None:
            from omnigent.server.routes._workspace_validation import (
                WorkspaceValidationError,
                validate_workspace,
            )

            spec_cwd = await _resolve_agent_spec_cwd(target.conv, agent_store, agent_cache)
            try:
                workspace = await validate_workspace(
                    host_registry=host_registry,
                    host_id=host_id,
                    workspace=body.workspace,
                    spec_cwd=spec_cwd,
                    host_name_for_errors=target.host.name,
                )
            except WorkspaceValidationError as exc:
                raise HTTPException(status_code=400, detail=exc.message) from exc
        else:
            _logger.warning(
                "launch_runner: workspace boundary validation skipped for "
                "session %s (router built without an agent cache)",
                body.session_id,
            )

        if body.git is not None:
            from omnigent.host.git_worktree import WorktreeError, validate_branch_name

            try:
                validate_branch_name(body.git.branch_name)
            except WorktreeError as exc:
                raise HTTPException(status_code=400, detail=exc.message) from exc

        # Resolve the harness before creating host-side state.
        harness: str | None = None
        if agent_store is not None and agent_cache is not None:
            harness = await _resolve_agent_harness(target.conv, agent_store, agent_cache)

        git_branch: str | None = None
        worktree = None

        async def _rollback_worktree() -> None:
            """Remove a worktree created by this request."""
            if worktree is None:
                return
            from omnigent.server.routes._host_worktree import (
                WorktreeProxyError,
                remove_worktree_on_host,
            )

            try:
                await remove_worktree_on_host(
                    host_registry=host_registry,
                    host_conn=conn,
                    worktree_path=worktree.worktree_path,
                    branch=worktree.branch,
                    delete_branch=body.git is None or not body.git.existing_branch,
                )
            except WorktreeProxyError:
                _logger.warning(
                    "Best-effort worktree rollback failed for session %s (%s)",
                    body.session_id,
                    worktree.worktree_path,
                    exc_info=True,
                )

        from omnigent.stores.conversation_store import (
            CleanupArchivedLaunchError,
            ProfileHostBinding,
        )

        profile_binding: ProfileHostBinding | None = None
        profile_catalog = getattr(request.app.state, "sandbox_profiles", None)
        host_profile = (
            await asyncio.to_thread(profile_catalog.get_host_snapshot, host_id)
            if profile_catalog is not None
            else None
        )

        async def _rollback_failed_launch() -> None:
            """Clear state created by a failed runner launch."""
            _logger.error(
                "Runner launch failed; clearing binding",
                extra=debug_event(
                    "runner_launch_failed",
                    session_id=body.session_id,
                    runner_id=runner_id,
                    stage="runner_launch",
                ),
            )
            if profile_binding is not None:
                restored = await asyncio.to_thread(
                    conversation_store.rollback_profiled_host,
                    profile_binding,
                    expected_host_id=host_id,
                    expected_runner_id=runner_id,
                )
                if not restored and host_profile is None:
                    # The runner can bind before the host write fails. Clear only
                    # this attempt while retaining the current host and workspace.
                    current = await asyncio.to_thread(
                        conversation_store.get_conversation, body.session_id
                    )
                    if current is not None and current.runner_id == runner_id:
                        with contextlib.suppress(ValueError):
                            await asyncio.to_thread(
                                conversation_store.clear_runner_id,
                                body.session_id,
                                expected_binding=current,
                            )
                            restored = True
                if not restored:
                    await _rollback_worktree()
                    return
            elif host_profile is None:
                await asyncio.to_thread(conversation_store.clear_host_binding, body.session_id)
            try:
                if worktree is not None or (body.git is not None and body.git.existing_worktree):
                    from omnigent.server.routes._host_worktree import WORKTREE_ROOT_LABEL_KEY

                    previous_root = target.conv.labels.get(WORKTREE_ROOT_LABEL_KEY)
                    if previous_root is None:
                        await asyncio.to_thread(
                            conversation_store.delete_label,
                            body.session_id,
                            WORKTREE_ROOT_LABEL_KEY,
                        )
                    else:
                        await asyncio.to_thread(
                            conversation_store.set_labels,
                            body.session_id,
                            {WORKTREE_ROOT_LABEL_KEY: previous_root},
                        )
            finally:
                await _rollback_worktree()

        binding_token = secrets.token_urlsafe(32)
        runner_id = token_bound_runner_id(binding_token)

        launch_lock = _runner_launch_locks.setdefault(body.session_id, asyncio.Lock())
        waited_for_launch = launch_lock.locked()
        async with launch_lock:
            if waited_for_launch:
                current = await asyncio.to_thread(
                    conversation_store.get_conversation,
                    body.session_id,
                )
                if current is None:
                    raise HTTPException(status_code=404, detail="session not found")
                if current.runner_id is not None:
                    raise HTTPException(
                        status_code=400,
                        detail="session already has a runner bound",
                    )
                target = replace(target, conv=current)
                if current.family_id is not None and flags.enabled(Feature.SIBLING_SESSIONS):
                    from omnigent.server.session_families import require_sibling_destination

                    await asyncio.to_thread(
                        require_sibling_destination,
                        request,
                        current.host_id,
                        host_id=host_id,
                        host_type="external",
                    )

            legacy_continuation = (
                profile_catalog is not None
                and target.conv.host_id == target.host.host_id
                and target.host.sandbox_provider is not None
                and target.host.sandbox_provider
                in profile_catalog.managed_providers(target.host.sandbox_provider)
            )
            if host_profile is None and (
                legacy_continuation
                or (target.conv.family_id is not None and flags.enabled(Feature.SIBLING_SESSIONS))
            ):
                # Capture the binding after any preceding launch has finished.
                profile_binding = await asyncio.to_thread(
                    conversation_store.get_profile_host_binding,
                    body.session_id,
                )

            if body.git is not None:
                if body.git.existing_worktree:
                    git_branch = body.git.branch_name
                else:
                    from omnigent.server.routes._host_worktree import (
                        WorktreeHostUnavailableError,
                        WorktreeProxyError,
                        create_worktree_on_host,
                    )

                    try:
                        worktree = await create_worktree_on_host(
                            host_registry=host_registry,
                            host_conn=conn,
                            repo_path=workspace,
                            branch_name=body.git.branch_name,
                            base_branch=body.git.base_branch,
                            existing_branch=body.git.existing_branch,
                        )
                    except WorktreeHostUnavailableError as exc:
                        raise HTTPException(status_code=409, detail=exc.message) from exc
                    except WorktreeProxyError as exc:
                        raise HTTPException(status_code=400, detail=exc.message) from exc
                    workspace = worktree.workspace or worktree.worktree_path
                    git_branch = worktree.branch

            binding_options = await runner_binding_options(
                getattr(request.app.state, "factory", None), target.conv
            )
            try:
                await host_registry.admit_launch(
                    conn,
                    body.session_id,
                    allow_unbound=True,
                    transfer_from_host_id=target.conv.host_id,
                )
            except BaseException:
                await _rollback_worktree()
                raise

            refusal = "session already has a runner bound"
            try:
                bound = host_profile is not None or await asyncio.to_thread(
                    conversation_store.set_runner_id,
                    body.session_id,
                    runner_id,
                    **binding_options,
                )
            except CleanupArchivedLaunchError as error:
                bound, refusal = False, error.message
            if not bound:
                await _rollback_worktree()
                raise HTTPException(status_code=400, detail=refusal)

            async def persist_binding() -> None:
                """Record cleanup identity before making the new binding visible."""
                nonlocal profile_binding
                if worktree is not None:
                    from omnigent.server.routes._host_worktree import (
                        WORKTREE_ROOT_LABEL_KEY,
                        worktree_root_fingerprint,
                    )

                    root = worktree.worktree_path
                    await asyncio.to_thread(
                        conversation_store.set_labels,
                        body.session_id,
                        {WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint(root)},
                    )
                elif body.git is not None and body.git.existing_worktree:
                    from omnigent.server.routes._host_worktree import (
                        WORKTREE_ROOT_LABEL_KEY,
                        recorded_worktree_root,
                    )

                    fingerprint = target.conv.labels.get(WORKTREE_ROOT_LABEL_KEY)
                    if (
                        fingerprint is not None
                        and recorded_worktree_root(workspace, fingerprint) is None
                    ):
                        await asyncio.to_thread(
                            conversation_store.delete_label,
                            body.session_id,
                            WORKTREE_ROOT_LABEL_KEY,
                        )
                if host_profile is not None:
                    try:
                        profile_binding = await asyncio.to_thread(
                            conversation_store.get_profile_host_binding, body.session_id
                        )
                        tunnels = getattr(request.app.state, "tunnel_registry", None)
                        if (
                            profile_binding.runner_id is not None
                            and tunnels is not None
                            and tunnels.get(profile_binding.runner_id) is not None
                        ):
                            raise HTTPException(
                                status_code=409, detail="The previous runner is still connected"
                            )
                        await asyncio.to_thread(
                            conversation_store.bind_profiled_host,
                            body.session_id,
                            host_id,
                            workspace,
                            host_profile,
                            runner_id=runner_id,
                            git_branch=git_branch,
                            expected_binding=profile_binding,
                            replace_stale_runner=True,
                            **binding_options,
                        )
                    except ValueError as exc:
                        raise HTTPException(status_code=409, detail=str(exc)) from exc
                else:
                    await asyncio.to_thread(
                        conversation_store.set_host_id,
                        body.session_id,
                        host_id,
                        workspace,
                        git_branch,
                    )
                from omnigent.server.routes._sessions.helpers import (
                    _drop_claude_launch_args_from_another_host,
                )

                bound = await asyncio.to_thread(
                    conversation_store.get_conversation, body.session_id
                )
                if bound is not None:
                    await asyncio.to_thread(
                        _drop_claude_launch_args_from_another_host, conversation_store, bound
                    )

            persist_task = asyncio.create_task(persist_binding())
            try:
                await asyncio.shield(persist_task)
            except BaseException as exc:

                async def _settle_and_rollback() -> None:
                    with contextlib.suppress(BaseException):
                        _ = await persist_task
                    await _rollback_failed_launch()

                if isinstance(exc, asyncio.CancelledError):
                    cleanup_task = asyncio.create_task(_settle_and_rollback())
                    _track_runner_launch_cleanup(cleanup_task)
                else:
                    await _settle_and_rollback()
                raise

        set_current_runner_id(runner_id)
        add_audit_attrs(runner_id=runner_id)
        _logger.info(
            "Session bound to runner",
            extra=debug_event(
                "session_runner_bound",
                session_id=body.session_id,
                runner_id=runner_id,
                operation="launch",
                stage="runner_launch",
            ),
        )
        request_id = secrets.token_hex(8)
        future: asyncio.Future[HostLaunchResult] = asyncio.get_running_loop().create_future()
        conn.pending_launches[request_id] = future

        launch_frame = encode_host_frame(
            HostLaunchRunnerFrame(
                request_id=request_id,
                binding_token=binding_token,
                workspace=workspace,
                session_id=body.session_id,
                harness=harness,
                mcp_disabled_servers_active_harnesses=host_registry.mcp_disabled_servers_active_harnesses(),
                inference_config=(
                    target.conv.inference_snapshot["runtime_config"]
                    if target.conv.inference_snapshot
                    else None
                ),
                superseded_runner_ids=(
                    (profile_binding.runner_id,)
                    if profile_binding is not None and profile_binding.runner_id is not None
                    else ()
                ),
                session_env_handoff_id=body.session_env_handoff_id,
            )
        )
        try:
            host_registry.send_text(conn, launch_frame)
        except ConnectionError:
            conn.pending_launches.pop(request_id, None)
            await _rollback_failed_launch()
            raise HTTPException(
                status_code=409,
                detail="host connection was replaced",
            ) from None

        launch_timeout_s = resolve_launch_timeout_s()
        launch_sent_at = time.monotonic()
        try:
            result = await asyncio.wait_for(
                future,
                timeout=launch_timeout_s,
            )
            add_audit_attrs(host_launch_ack_ms=round((time.monotonic() - launch_sent_at) * 1000))
        except TimeoutError:
            conn.pending_launches.pop(request_id, None)
            await _rollback_failed_launch()
            raise HTTPException(
                status_code=504,
                detail=(
                    f"host did not respond to launch request within "
                    f"{launch_timeout_s:g}s (raise {LAUNCH_TIMEOUT_ENV_VAR} "
                    f"if this launch needs longer)"
                ),
            ) from None

        if result.get("status") == "failed":
            await _rollback_failed_launch()
            refusal_code = classify_launch_refusal(
                result.get("error_code"),
                result.get("error"),
                workspace,
            )
            if refusal_code == HARNESS_NOT_CONFIGURED_ERROR_CODE:
                # Categorical refusal: the harness isn't configured on
                # the host, so a retry can't succeed without user action
                # (`omnigent setup` on the host machine). Surface the
                # specific code (412) instead of the generic 502.
                raise OmnigentError(
                    f"host failed to launch runner: {result.get('error')}",
                    code=ErrorCode.HARNESS_NOT_CONFIGURED,
                )
            if refusal_code == WORKSPACE_MISSING_ERROR_CODE:
                # Rebuild the message from the authorized, canonical
                # workspace rather than reflecting arbitrary host output.
                raise OmnigentError(
                    f"host failed to launch runner: {workspace_missing_message(workspace)}",
                    code=ErrorCode.WORKSPACE_MISSING,
                )
            raise HTTPException(
                status_code=502,
                detail=f"host failed to launch runner: {result.get('error')}",
            )

        # The runner is bound to a session carried in the body (not the request
        # path); the middleware promotes a bag session_id to the audit row's
        # session_id column. Host is an attribute.
        add_audit_attrs(session_id=body.session_id, host_id=host_id, runner_id=runner_id)
        return {
            "runner_id": runner_id,
            "status": "launching",
        }

    @router.get("/hosts/{host_id}/filesystem")
    async def list_host_filesystem_root(
        request: Request,
        host_id: str,
        limit: int = Query(default=_LIST_DIR_DEFAULT_LIMIT, ge=1, le=_LIST_DIR_MAX_LIMIT),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """
        List the contents of the host daemon's home directory.

        Empty trailing path → forward ``~`` to the host (the host
        expands against its own process owner). Used by the
        Web UI's directory picker to show the "root" view.

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param limit: Max entries per page.
        :param after: Optional forward pagination cursor (entry
            path), e.g. ``"/Users/corey/projects/m"``.
        :param before: Optional backward pagination cursor.
        :returns: ``{"object": "list", "data": [...], "has_more": bool}``
            mirroring the existing session-scoped filesystem
            endpoint shape.
        :raises HTTPException: 404 if host not found, 403 if not
            owned by caller, 409 if host is offline, 504 on host
            timeout, 502 on host I/O failure.
        """
        return await _list_host_filesystem(
            request=request,
            host_id=host_id,
            path="~",
            limit=limit,
            after=after,
            before=before,
        )

    @router.get("/hosts/{host_id}/filesystem/{path:path}")
    async def list_host_filesystem(
        request: Request,
        host_id: str,
        path: str,
        limit: int = Query(default=_LIST_DIR_DEFAULT_LIMIT, ge=1, le=_LIST_DIR_MAX_LIMIT),
        after: str | None = Query(default=None),
        before: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """
        List the contents of a directory on a host.

        Used by the Web UI's directory picker (and stat-style
        existence checks) to render the host's filesystem before
        any runner exists. Owner-scoped: only the host owner can
        browse. NOT scoped to a session — this endpoint exposes
        the entire host filesystem to the authenticated host owner
        per ``designs/SESSION_WORKSPACE_SELECTION.md`` "Security
        surface".

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier.
        :param path: Absolute path on the host (e.g.
            ``"/Users/corey/universe"``) OR a tilde-prefixed
            path (``"~/foo"``). The host expands ``~`` itself.
            FastAPI's ``:path`` converter strips the leading
            ``/`` from the URL, so we re-add it for absolute paths.
        :param limit: Max entries per page.
        :param after: Optional forward pagination cursor.
        :param before: Optional backward pagination cursor.
        :returns: ``{"object": "list", "data": [...], "has_more": bool}``.
        :raises HTTPException: 404 (host or path missing), 403
            (not owner), 409 (offline), 400 (path validation),
            504 (timeout), 502 (host I/O).
        """
        # FastAPI's :path converter strips the leading slash from
        # the URL match. Re-add it for POSIX paths; leave tilde,
        # Windows drive-letter, and UNC paths alone (prefixing /
        # would turn C:/Users/me into /C:/Users/me).
        path = restore_host_filesystem_url_path(path)
        return await _list_host_filesystem(
            request=request,
            host_id=host_id,
            path=path,
            limit=limit,
            after=after,
            before=before,
        )

    async def _list_host_filesystem(
        *,
        request: Request,
        host_id: str,
        path: str,
        limit: int,
        after: str | None,
        before: str | None,
    ) -> dict[str, Any]:
        """
        Shared implementation for the filesystem endpoints.

        Authorizes (owner check), looks up the live host, validates
        the path shape, sends ``host.list_dir``, and returns the
        result in the runner-compatible response shape.

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier.
        :param path: Already-normalized path (absolute or tilde).
        :param limit: Max entries.
        :param after: Forward cursor.
        :param before: Backward cursor.
        :returns: Listing dict with ``object``, ``data``, ``has_more``.
        :raises HTTPException: See per-route docstrings for codes.
        """
        # require_user: unauthenticated callers 401 instead of slipping
        # past the owner check below as None (see get_host above).
        user_id = require_user(request, auth_provider)

        # Owner check: load the host record, fail with 404 if it
        # doesn't exist (don't leak existence to non-owners), fail
        # with 403 only when an authenticated caller doesn't own it.
        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")

        if "\x00" in path:
            raise HTTPException(
                status_code=400,
                detail="path must not contain NUL bytes",
            )

        conn = host_registry.get(host.host_id)
        if conn is None:
            raise _host_absent_error(host)

        result = await _proxy_list_dir(
            host_registry=host_registry,
            host_conn=conn,
            path=path,
            limit=limit,
            after=after,
            before=before,
        )

        if result.get("status") == "failed":
            # Unexpected I/O failure on the host.
            raise HTTPException(
                status_code=502,
                detail=f"host list_dir failed: {result.get('error') or 'unknown error'}",
            )

        # Missing path (host returned ok with an error message) maps
        # to 404 so the Web UI can distinguish "browse a path that
        # doesn't exist" from "host is broken".
        if result.get("error") and not result.get("entries"):
            raise HTTPException(
                status_code=404,
                detail=str(result.get("error")),
            )

        # Shape mirrors GET /v1/sessions/{id}/resources/environments/default/filesystem
        # so the Web UI can reuse fetchWorkspaceDirectory etc.
        return {
            "object": "list",
            "data": result.get("entries", []),
            "has_more": bool(result.get("has_more", False)),
        }

    @router.post("/hosts/{host_id}/directories")
    async def create_host_directory(
        request: Request,
        host_id: str,
        body: CreateDirectoryRequest,
    ) -> dict[str, Any]:
        """
        Create a new directory on a host.

        Backs the Web UI workspace picker's "New folder" action so a
        user can make a fresh directory to start a session in without
        dropping to a terminal. Owner-scoped exactly like the
        filesystem browse endpoints (``GET /v1/hosts/{id}/filesystem``):
        only the host owner can create directories, and — like browse —
        this is NOT scoped to a session. The workspace-boundary check
        still runs at session-create time, so creating a directory here
        does not by itself grant an agent access to it.

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param body: Request body carrying the absolute (or
            tilde-prefixed) ``path`` to create.
        :returns: ``{"object": "directory", "path": "<created abs path>"}``.
        :raises HTTPException: 404 if host not found, 403 if not owned
            by caller, 409 if host is offline or the directory could not
            be created (already exists / permission denied), 400 on path
            validation, 504 on host timeout, 502 on host I/O failure.
        """
        # require_user: unauthenticated callers 401 instead of slipping
        # past the owner check below as None.
        user_id = require_user(request, auth_provider)

        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")

        path = body.path
        _require_host_directory_path(path)

        conn = host_registry.get(host.host_id)
        if conn is None:
            raise _host_absent_error(host)

        result = await _proxy_create_dir(
            host_registry=host_registry,
            host_conn=conn,
            path=path,
        )

        if result.get("status") == "failed":
            # Unexpected I/O failure on the host.
            raise HTTPException(
                status_code=502,
                detail=f"host create_dir failed: {result.get('error') or 'unknown error'}",
            )
        # Expected filesystem error (already exists / permission denied /
        # parent is a file) → 409 Conflict with the host's message, so
        # the picker can show "directory already exists" inline.
        if result.get("error"):
            raise HTTPException(
                status_code=409,
                detail=str(result.get("error")),
            )

        return {
            "object": "directory",
            "path": result.get("path"),
        }

    @router.post("/hosts/{host_id}/repositories/clone")
    async def clone_host_repository(
        request: Request,
        host_id: str,
        body: CloneRepositoryRequest,
    ) -> dict[str, Any]:
        """
        Clone a git repository into a new directory on a host.

        Used by the New project dialog to check out the project's repository
        before the project is saved. Owner-scoped like the directory routes.
        The host refuses to clone into an existing path.

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param body: The clone URL, optional branch, and destination path.
        :returns: ``{"object": "repository", "path": "<checkout abs path>"}``.
        :raises HTTPException: 404 if host not found, 403 if not owned by the
            caller, 400 on invalid input, 409 when the destination exists or the
            host predates clone support, 504 on clone timeout, 502 on clone failure
            or lost contact.
        """
        user_id = require_user(request, auth_provider)

        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")

        try:
            repository = parse_project_repository({"url": body.url, "branch": body.branch})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _require_host_directory_path(body.path)

        conn = host_registry.get(host.host_id)
        if conn is None:
            raise _host_absent_error(host)
        if CAP_CLONE_REPOSITORY not in conn.hello.capabilities:
            raise HTTPException(
                status_code=409,
                detail="Update this host to clone repositories",
            )

        result = await _proxy_clone_repository(
            host_registry=host_registry,
            host_conn=conn,
            url=repository.url,
            branch=repository.branch,
            path=body.path,
        )
        if result.get("status") != "ok":
            error = result.get("error") or "unknown error"
            status_by_code = {
                "invalid_input": 400,
                "clone_destination_conflict": 409,
                "clone_timeout": 504,
            }
            raise HTTPException(
                status_code=status_by_code.get(result.get("error_code") or "", 502),
                detail=f"host clone failed: {error}",
            )
        return {
            "object": "repository",
            "path": result.get("path"),
        }

    @router.post("/hosts/{host_id}/harnesses/refresh")
    async def refresh_host_harnesses(
        request: Request,
        host_id: str,
    ) -> dict[str, Any]:
        """Force an immediate full harness-readiness probe on a host."""
        require_harness_install()

        host, conn = await _connected_owned_host(
            request=request,
            host_id=host_id,
            auth_provider=auth_provider,
            host_registry=host_registry,
            host_store=host_store,
        )
        _require_harness_setup_support(conn, "refreshing harness readiness")
        if CAP_REFRESH_HARNESSES not in conn.hello.capabilities:
            raise OmnigentError(
                (
                    f"host '{conn.hello.name}' does not support immediate harness refresh; "
                    "use the latest readiness reported by the host"
                ),
                code=ErrorCode.REFRESH_UNSUPPORTED,
            )

        result = await _proxy_refresh_harnesses(
            host_registry=host_registry,
            host_conn=conn,
        )
        if result.get("status") == "failed":
            raise HTTPException(
                status_code=502,
                detail=f"host readiness refresh failed: {result.get('error') or 'unknown error'}",
            )

        refreshed_gateway = optional_str_bool_map(result, "gateway_inference")
        if refreshed_gateway is not None:
            host_registry.record_gateway_inference(host.host_id, refreshed_gateway)
        refreshed_configured, refreshed_accounts = await apply_harness_snapshot(
            host.host_id, conn, result
        )
        return {
            "configured_harnesses": refreshed_configured,
            "harness_accounts": refreshed_accounts,
            "gateway_inference": refreshed_gateway,
        }

    @router.post("/hosts/{host_id}/harnesses/accounts/refresh")
    async def refresh_host_harness_accounts(
        request: Request,
        host_id: str,
    ) -> dict[str, Any]:
        """Probe non-secret harness accounts, using a recent connection result."""
        require_harness_install()
        _host, conn = await _connected_owned_host(
            request=request,
            host_id=host_id,
            auth_provider=auth_provider,
            host_registry=host_registry,
            host_store=host_store,
        )
        if CAP_HARNESS_ACCOUNTS not in conn.hello.capabilities:
            raise OmnigentError(
                "this host does not support harness account probes",
                code=ErrorCode.LOGIN_UNSUPPORTED,
            )
        try:
            result = await host_registry.request_harness_accounts(
                conn,
                refresh_codex=False,
                timeout_s=_HARNESS_ACCOUNTS_REFRESH_TIMEOUT_S,
                max_age_s=_HARNESS_ACCOUNTS_CACHE_S,
            )
        except ConnectionError as exc:
            raise HTTPException(
                status_code=502,
                detail=f"host '{conn.host_id}' connection lost",
            ) from exc
        except TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail="host did not probe harness accounts within 30s",
            ) from exc
        if result.get("status") != "ok":
            raise HTTPException(
                status_code=502,
                detail=result.get("error") or "host account probe failed",
            )
        return {"harness_accounts": conn.hello.harness_accounts}

    @router.post("/hosts/{host_id}/harnesses/{harness}/login")
    async def start_host_harness_login(
        request: Request, host_id: str, harness: str
    ) -> dict[str, Any]:
        """Start a Codex device-code login on a connected host."""
        require_harness_install()
        harness_key = harness_account_key(harness)
        if harness_key != "codex":
            raise HTTPException(status_code=400, detail="device login is supported only for codex")
        harness = harness_key
        _host, conn = await _connected_owned_host(
            request=request,
            host_id=host_id,
            auth_provider=auth_provider,
            host_registry=host_registry,
            host_store=host_store,
        )
        if CAP_HARNESS_LOGIN not in conn.hello.capabilities:
            raise OmnigentError(
                "this host does not support harness login",
                code=ErrorCode.LOGIN_UNSUPPORTED,
            )
        prune_terminal_harness_logins(conn)
        if harness in conn.active_harness_logins:
            return cast(
                dict[str, Any],
                JSONResponse(
                    status_code=409,
                    content={
                        "code": "login_busy",
                        "login_id": conn.active_harness_logins[harness],
                    },
                ),
            )
        login_id = secrets.token_hex(16)
        conn.active_harness_logins[harness] = login_id
        state = HarnessLoginState(
            harness=harness,
            status="pending",
            error=None,
            expires_at=now_epoch() + 15 * 60,
        )
        conn.harness_logins[login_id] = state
        accepted = False
        host_login_started = False
        try:
            result = await _proxy_harness_login_start(
                host_registry=host_registry,
                host_conn=conn,
                harness=harness,
                login_id=login_id,
            )
            if result.get("status") == "busy":
                busy_id = result.get("login_id")
                if not isinstance(busy_id, str) or not busy_id:
                    raise HTTPException(status_code=502, detail="host returned invalid busy login")
                conn.harness_logins.pop(login_id, None)
                conn.harness_logins.setdefault(
                    busy_id,
                    HarnessLoginState(
                        harness=harness,
                        status="pending",
                        error=None,
                        expires_at=now_epoch() + 15 * 60,
                    ),
                )
                conn.active_harness_logins[harness] = busy_id
                accepted = True
                return cast(
                    dict[str, Any],
                    JSONResponse(
                        status_code=409,
                        content={
                            "code": "login_busy",
                            "login_id": busy_id,
                        },
                    ),
                )
            if result.get("status") != "ok":
                raise HTTPException(status_code=502, detail=result.get("error") or "login failed")
            host_login_started = True
            returned_login_id = result.get("login_id")
            verification_url = result.get("verification_url")
            user_code = result.get("user_code")
            expires_at = result.get("expires_at")
            if not (
                returned_login_id == login_id
                and isinstance(verification_url, str)
                and isinstance(user_code, str)
                and isinstance(expires_at, int)
            ):
                raise HTTPException(
                    status_code=502, detail="host returned incomplete login details"
                )
            parsed_verification_url = urlparse(verification_url)
            if parsed_verification_url.scheme != "https" or not parsed_verification_url.netloc:
                raise HTTPException(status_code=502, detail="host returned an invalid login URL")
            state.expires_at = expires_at
            accepted = True
            return {
                "login_id": login_id,
                "verification_url": verification_url,
                "user_code": user_code,
                "expires_at": expires_at,
            }
        finally:
            if not accepted and host_login_started:
                with contextlib.suppress(Exception):
                    await _proxy_harness_login_cancel(
                        host_registry=host_registry,
                        host_conn=conn,
                        login_id=login_id,
                    )
            if not accepted:
                conn.harness_logins.pop(login_id, None)
            if not accepted and conn.active_harness_logins.get(harness) == login_id:
                conn.active_harness_logins.pop(harness, None)

    @router.get("/hosts/{host_id}/harnesses/{harness}/login/{login_id}")
    async def get_host_harness_login(
        request: Request, host_id: str, harness: str, login_id: str
    ) -> dict[str, Any]:
        """Return the current device-login status without exposing its code."""
        require_harness_install()
        harness = harness_account_key(harness) or harness
        _host, conn = await _connected_owned_host(
            request=request,
            host_id=host_id,
            auth_provider=auth_provider,
            host_registry=host_registry,
            host_store=host_store,
        )
        if CAP_HARNESS_LOGIN not in conn.hello.capabilities:
            raise OmnigentError(
                "this host does not support harness login", code=ErrorCode.LOGIN_UNSUPPORTED
            )
        prune_terminal_harness_logins(conn)
        state = conn.harness_logins.get(login_id)
        if state is None or state.harness != harness:
            raise HTTPException(status_code=404, detail="login not found")
        if state.status == "pending" and now_epoch() >= state.expires_at:
            state.status = "expired"
            state.expired = True
            state.error = "login expired"
            state.terminal_at = now_epoch()
            state.terminal_event.set()
            conn.active_harness_logins.pop(harness, None)
            try:
                cancel_result = await _proxy_harness_login_cancel(
                    host_registry=host_registry,
                    host_conn=conn,
                    login_id=login_id,
                )
                if cancel_result.get("status") != "ok":
                    _logger.warning("Host failed to cancel expired login %s", login_id)
            except Exception:
                _logger.warning("Could not cancel expired host login %s", login_id, exc_info=True)
        response: dict[str, Any] = {
            "status": state.status,
            "error": state.error,
            "expired": state.expired,
        }
        if state.configured_harnesses is not None:
            response["configured_harnesses"] = state.configured_harnesses
        if state.harness_accounts is not None:
            response["harness_accounts"] = state.harness_accounts
        return response

    @router.delete("/hosts/{host_id}/harnesses/{harness}/login/{login_id}")
    async def cancel_host_harness_login(
        request: Request, host_id: str, harness: str, login_id: str
    ) -> dict[str, Any]:
        """Cancel an active device login."""
        require_harness_install()
        harness = harness_account_key(harness) or harness
        _host, conn = await _connected_owned_host(
            request=request,
            host_id=host_id,
            auth_provider=auth_provider,
            host_registry=host_registry,
            host_store=host_store,
        )
        if CAP_HARNESS_LOGIN not in conn.hello.capabilities:
            raise OmnigentError(
                "this host does not support harness login", code=ErrorCode.LOGIN_UNSUPPORTED
            )
        prune_terminal_harness_logins(conn)
        state = conn.harness_logins.get(login_id)
        if state is None or state.harness != harness:
            raise HTTPException(status_code=404, detail="login not found")
        if state.status == "pending":
            result = await _proxy_harness_login_cancel(
                host_registry=host_registry, host_conn=conn, login_id=login_id
            )
            if state.status != "pending":
                return {"status": state.status, "error": state.error, "expired": state.expired}
            if result.get("status") != "ok":
                if result.get("error") == "login not found":
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(state.terminal_event.wait(), timeout=0.25)
                    if state.status != "pending":
                        return {
                            "status": state.status,
                            "error": state.error,
                            "expired": state.expired,
                        }
                raise HTTPException(status_code=502, detail=result.get("error") or "cancel failed")
            state.status = "cancelled"
            state.error = result.get("error") if isinstance(result.get("error"), str) else None
            state.terminal_at = now_epoch()
            state.terminal_event.set()
            conn.active_harness_logins.pop(harness, None)
        return {"status": state.status, "error": state.error, "expired": state.expired}

    @router.post("/hosts/{host_id}/harnesses/{harness}/logout")
    async def logout_host_harness(request: Request, host_id: str, harness: str) -> dict[str, Any]:
        """Log Codex or Claude out and return freshly probed account state."""
        require_harness_install()
        harness_key = harness_account_key(harness)
        if harness_key not in {"codex", "claude"}:
            raise HTTPException(
                status_code=400, detail="logout is supported only for codex and claude"
            )
        harness = harness_key
        host, conn = await _connected_owned_host(
            request=request,
            host_id=host_id,
            auth_provider=auth_provider,
            host_registry=host_registry,
            host_store=host_store,
        )
        if CAP_HARNESS_LOGIN not in conn.hello.capabilities:
            raise OmnigentError(
                "this host does not support harness login", code=ErrorCode.LOGIN_UNSUPPORTED
            )
        result = await _proxy_harness_logout(
            host_registry=host_registry, host_conn=conn, harness=harness
        )
        if result.get("status") != "ok":
            raise HTTPException(status_code=502, detail=result.get("error") or "logout failed")
        configured, accounts = await apply_harness_snapshot(host.host_id, conn, result)
        return {"configured_harnesses": configured, "harness_accounts": accounts}

    @router.post("/hosts/{host_id}/harnesses/{harness}/install")
    async def install_host_harness(
        request: Request,
        host_id: str,
        harness: str,
    ) -> dict[str, Any]:
        """
        Install a missing, npm-installable harness CLI onto a host.

        Backs the Web UI's New Chat dialog "Install" action so a user can
        install a harness the connected host is missing without dropping to a
        terminal. Owner-scoped like the other host actions: only the host owner
        may install onto it. Scoped to the UI-installable allowlist (claude,
        codex, pi, opencode, qwen) — curl/brew and interactive-auth harnesses
        are refused. The whole route is gated behind
        ``harness_install`` in ``OMNIGENT_FEATURES`` (default off): when
        disabled it returns 404 so the feature is invisible until opted in.

        Concurrent requests for the same (host, harness) coalesce onto one
        in-flight install so a double-click can't fire two global npm installs.

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param harness: Harness identifier to install, e.g. ``"claude"``.
        :returns: ``{"object": "harness_install", "harness": ...,
            "configured_harnesses": {...}, "version": str | None,
            "gateway_inference": {...} | None}``
            — the host's refreshed readiness map so the UI can flip the badge
            without a reconnect, plus its refreshed gateway-inference map
            (``None`` when the host didn't report one).
        :raises HTTPException: 404 when the feature is disabled or the host is
            unknown, 400 when the harness is not UI-installable, 403 when the
            caller is not the host owner, 409 when the host is offline or its
            daemon is too old to install harnesses, 502 on a host-side install
            failure, 504 on host timeout.
        """
        # A disabled route is indistinguishable from a non-existent one, so
        # the feature is fully dark until the deployment opts in.
        require_harness_install()

        # Allowlist (400) is checked before the ownership check (403) so error
        # codes can't be used to enumerate host ownership. Never trust the
        # client: the server is the source of truth for what is installable.
        if harness not in ui_installable_harnesses():
            raise HTTPException(
                status_code=400,
                detail=f"harness {harness!r} is not installable from the UI",
            )

        # require_user: unauthenticated callers 401 instead of slipping past
        # the owner check below as None.
        user_id = require_user(request, auth_provider)

        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")

        conn = host_registry.get(host.host_id)
        if conn is None:
            raise _host_absent_error(host)
        _require_harness_setup_support(conn, "UI-driven harness installs")

        # Coalesce concurrent installs of the same harness FAMILY onto one
        # in-flight request so a double-click (or `codex` + `codex-native`, which
        # resolve to the same npm package) can't launch two global npm installs
        # (npm's global writes aren't race-safe). Keyed on the resolved install
        # key, not the raw spelling. The map lives on the connection, so it's
        # discarded when the host disconnects.
        #
        # Cleanup is tied to the task's completion (add_done_callback), not the
        # awaiter, and every caller awaits under a shield: if this request is
        # cancelled (client disconnect) mid-install, the shared task keeps
        # running to completion and stays in the map, so a follow-up request
        # coalesces onto it instead of starting a second npm install.
        install_key = ui_install_key(harness) or harness
        existing = conn.inflight_installs.get(install_key)
        if existing is not None and existing.get_name().startswith(_HARNESS_UPDATE_TASK_PREFIX):
            # Coalescing onto an update would read its result as an install.
            raise HTTPException(
                status_code=409,
                detail="an update is already running for this harness",
            )
        if existing is None:
            task = asyncio.create_task(
                _proxy_install_harness(
                    host_registry=host_registry,
                    host_conn=conn,
                    harness=harness,
                )
            )
            conn.inflight_installs[install_key] = task
            task.add_done_callback(lambda _t: conn.inflight_installs.pop(install_key, None))
            existing = task
        result = await asyncio.shield(existing)

        if result.get("status") == "failed":
            raise HTTPException(
                status_code=502,
                detail=f"host install failed: {result.get('error') or 'unknown error'}",
            )

        # An install can flip gateway backing (a freshly installed CLI now
        # resolves the workspace gateway), so take the map the host just
        # recomputed instead of waiting for its next readiness push.
        # Decoded through the same tolerant reader the tunnel path uses: this
        # is a host-supplied reply body, so a non-mapping is "unknown", not a
        # 500 out of ``dict(...)``.
        installed_gateway = optional_str_bool_map(result, "gateway_inference")
        if installed_gateway is not None:
            host_registry.record_gateway_inference(host.host_id, installed_gateway)
        installed_configured, installed_accounts = await apply_harness_snapshot(
            host.host_id, conn, result
        )

        return {
            "object": "harness_install",
            "harness": harness,
            "configured_harnesses": installed_configured,
            "harness_accounts": installed_accounts,
            "version": result.get("version"),
            # Passed through as-is: ``None`` is "unknown", not "none backed".
            "gateway_inference": installed_gateway,
        }

    @router.get("/hosts/{host_id}/harnesses/report")
    async def get_host_harness_report(
        request: Request, host_id: str, check_latest: bool = False
    ) -> Any:
        """
        Report each harness's installed and minimum version on a host.

        Installed versions are read locally on the host. Latest versions are looked
        up only when ``check_latest`` is set, so opening the page sends no registry
        traffic. Gated behind ``harness_install`` (checked per request, so the route
        is dark while the flag is off).

        :param check_latest: Also look up each harness's newest published version.
        :returns: ``{"object": "harness_report", "host_id": ..., "harnesses": [...]}``,
            one row per harness with ``status`` and ``can_update``.
        :raises HTTPException: 404 when disabled or the host is unknown, 403 for a
            foreign host, 502 on a host failure. A host that predates the report
            answers 409 with code ``harness_report_unsupported``.
        """
        require_harness_install()
        host, conn = await _connected_owned_host(
            request=request,
            host_id=host_id,
            auth_provider=auth_provider,
            host_registry=host_registry,
            host_store=host_store,
        )
        if CAP_HARNESS_REPORT not in conn.hello.capabilities:
            return JSONResponse(
                status_code=409,
                content={
                    "code": "harness_report_unsupported",
                    "detail": "this host predates the harness report; update omnigent there",
                },
            )
        result = await _proxy_harness_report(
            host_registry=host_registry, host_conn=conn, check_latest=check_latest
        )
        if result.get("status") != "ok":
            raise HTTPException(
                status_code=502, detail=result.get("error") or "harness report failed"
            )
        return {
            "object": "harness_report",
            "host_id": host.host_id,
            "harnesses": result.get("harnesses") or [],
        }

    @router.post("/hosts/{host_id}/harnesses/{harness}/update")
    async def update_host_harness(
        request: Request,
        host_id: str,
        harness: str,
        body: UpdateHarnessRequest | None = None,
    ) -> Any:
        """
        Upgrade one harness CLI on a host and verify the installed version advanced.

        Refused with 409 ``sessions_running`` while sessions run on the host unless
        ``force`` is set. The host decides whether the harness is updatable, so a
        plugin harness the server does not know still works. Registers in the same
        per-harness in-flight map as the install route, so an install and an update
        of one CLI cannot run together.

        :raises HTTPException: 404 when disabled or the host is unknown, 400 when the
            host reports the harness cannot be updated from the UI, 403 for a foreign
            host, 409 when busy, already running, or the host predates the report,
            502 when the upgrade fails.
        """
        require_harness_install()
        host, conn = await _connected_owned_host(
            request=request,
            host_id=host_id,
            auth_provider=auth_provider,
            host_registry=host_registry,
            host_store=host_store,
        )
        if CAP_HARNESS_REPORT not in conn.hello.capabilities:
            raise HTTPException(
                status_code=409,
                detail="this host does not support harness updates; update omnigent on the host",
            )
        # Same key and guard as the install route: one npm install per CLI family at a time.
        install_key = ui_install_key(harness) or harness
        if install_key in conn.inflight_installs:
            raise HTTPException(
                status_code=409,
                detail="an install or update is already running for this harness",
            )
        task = asyncio.create_task(
            _proxy_update_harness(
                host_registry=host_registry,
                host_conn=conn,
                harness=harness,
                force=body is not None and body.force,
            ),
            name=f"{_HARNESS_UPDATE_TASK_PREFIX}{install_key}",
        )
        conn.inflight_installs[install_key] = task
        task.add_done_callback(lambda _t: conn.inflight_installs.pop(install_key, None))
        result = await asyncio.shield(task)
        status = result.get("status")
        if status == "unsupported":
            raise HTTPException(
                status_code=400,
                detail=f"harness {harness!r} cannot be updated from the UI",
            )
        if status == "busy":
            return JSONResponse(
                status_code=409,
                content={
                    "code": "sessions_running",
                    "running_sessions": result.get("running_sessions"),
                    "detail": "sessions are running on this host; retry with force to update",
                },
            )
        if status not in ("ok", "noop"):
            raise HTTPException(
                status_code=502,
                detail=f"host update failed: {result.get('error') or 'unknown error'}",
            )
        updated_gateway = optional_str_bool_map(result, "gateway_inference")
        if updated_gateway is not None:
            host_registry.record_gateway_inference(host.host_id, updated_gateway)
        updated_configured, updated_accounts = await apply_harness_snapshot(
            host.host_id, conn, result
        )
        return {
            "object": "harness_update",
            "harness": harness,
            "status": status,
            "version_before": result.get("version_before"),
            "version_after": result.get("version_after"),
            "configured_harnesses": updated_configured,
            "harness_accounts": updated_accounts,
        }

    @router.post("/hosts/{host_id}/harnesses/{harness}/credential")
    async def store_host_harness_credential(
        request: Request,
        host_id: str,
        harness: str,
        body: StoreHarnessCredentialRequest,
    ) -> dict[str, Any]:
        """
        Write a harness provider credential onto a connected host.

        Backs the Web UI setup dialog's "Add a credential" action so a user can
        configure a Claude / Codex / Pi credential on a connected host without a
        terminal. Owner-scoped, allowlisted, and gated behind
        ``harness_install`` release feature exactly like the install route
        (404 when disabled). The host daemon does the write with the same
        non-interactive core the ``omnigent setup`` wizard uses.

        Security: the server is an authz'd pass-through — it validates
        ownership + the allowlist and forwards the secret over the (TLS) tunnel;
        it never persists the secret or logs it. The secret rides in the request
        body (not the URL), and the frame field is redaction-named so it never
        lands on a telemetry span.

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier.
        :param harness: Harness being configured, e.g. ``"claude"``.
        :param body: The credential payload (kind + secret / gateway / adopt).
        :returns: ``{"object": "harness_credential", "harness": ...,
            "configured_harnesses": {...}, "gateway_inference": {...} | None}``
            — refreshed readiness so the UI can flip the badge without a
            reconnect, plus the refreshed gateway-inference map (``None`` when
            the host didn't report one).
        :raises HTTPException: 404 when disabled or host unknown, 400 when the
            harness isn't UI-configurable or the body is invalid, 403 when not
            the owner, 409 when offline or the host daemon is too old to store
            credentials, 502 on host-side failure, 504 on timeout.
        """
        require_harness_install()

        # Allowlist before ownership (403) so error codes can't enumerate
        # ownership. Gate on the credential-CONFIGURABLE set (Claude/Codex/Pi),
        # not merely installable — opencode/qwen are installable but env-auth,
        # so the host can't write a credential for them. Rejecting here gives a
        # clean 400 instead of forwarding a frame the host bounces as a 502.
        if harness not in ui_credential_configurable_harnesses():
            raise HTTPException(
                status_code=400,
                detail=f"harness {harness!r} is not configurable from the UI",
            )
        if body.kind not in ("key", "gateway", "adopt"):
            raise HTTPException(status_code=400, detail=f"unknown credential kind {body.kind!r}")

        user_id = require_user(request, auth_provider)

        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")

        conn = host_registry.get(host.host_id)
        if conn is None:
            raise _host_absent_error(host)
        _require_harness_setup_support(conn, "storing harness credentials")

        frame = HostStoreSecretFrame(
            request_id=secrets.token_hex(8),
            harness=harness,
            kind=body.kind,
            secret_value=body.secret,
            base_url=body.base_url,
            default_model=body.default_model,
            wire_api=body.wire_api,
            env_var=body.env_var,
        )
        # Serialize credential writes to this host: the daemon's write is a
        # non-atomic load→merge→save of config.yaml (twice — entry, then
        # default), so two overlapping writes (a double-click, or key + gateway
        # in quick succession) could interleave and clobber a sibling providers:
        # entry. The lock lives on the connection, so it's discarded when the
        # host disconnects.
        async with conn.credential_write_lock:
            result = await _proxy_store_secret(
                host_registry=host_registry,
                host_conn=conn,
                frame=frame,
            )

        if result.get("status") == "failed":
            # The host's reason is non-secret (validation / write failure).
            raise HTTPException(
                status_code=502,
                detail=f"host credential write failed: {result.get('error') or 'unknown error'}",
            )

        # Pointing a family at the workspace gateway is exactly what this write
        # does, so record the recomputed map now rather than on the host's next
        # readiness push.
        # Same tolerant decode as the install route above.
        written_gateway = optional_str_bool_map(result, "gateway_inference")
        if written_gateway is not None:
            host_registry.record_gateway_inference(host.host_id, written_gateway)
        written_configured, written_accounts = await apply_harness_snapshot(
            host.host_id, conn, result
        )

        return {
            "object": "harness_credential",
            "harness": harness,
            "configured_harnesses": written_configured,
            "harness_accounts": written_accounts,
            # Passed through as-is: ``None`` is "unknown", not "none backed".
            "gateway_inference": written_gateway,
        }

    @router.get("/hosts/{host_id}/credentials/detected")
    async def detect_host_credentials(
        request: Request,
        host_id: str,
    ) -> dict[str, Any]:
        """List adoptable credentials already present on a connected host.

        Backs the setup dialog's "adopt an existing credential" affordance: the
        host reports which UI-auth-family credentials it already has as
        NON-secret descriptors (family + source label + env var name), so the UI
        can offer a one-click "Use it". Owner-scoped and flag-gated like the
        credential-write route (404 when disabled). Never returns a secret value.

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier.
        :returns: ``{"object": "detected_credentials", "credentials": [...]}``.
        :raises HTTPException: 404 when disabled or host unknown, 403 when not
            the owner, 409 when offline or the host daemon is too old to detect
            credentials, 502/504 on host failure/timeout.
        """
        require_harness_install()

        user_id = require_user(request, auth_provider)

        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")

        conn = host_registry.get(host.host_id)
        if conn is None:
            raise _host_absent_error(host)
        _require_harness_setup_support(conn, "detecting existing credentials")

        result = await _proxy_detect_credentials(host_registry=host_registry, host_conn=conn)
        return {
            "object": "detected_credentials",
            "credentials": result.get("credentials") or [],
        }

    @router.get("/hosts/{host_id}/worktrees")
    async def list_host_worktrees(
        request: Request,
        host_id: str,
        path: str = Query(...),
    ) -> dict[str, Any]:
        """
        List the git worktrees of a repository on a host.

        Used by the Web UI's new-session worktree picker to show the
        worktrees a session can start in directly. Owner-scoped exactly
        like the filesystem browse endpoints; NOT scoped to a session.
        A path that is not a git repository is reported as 400 so the
        picker can quietly fall back to "no worktrees".

        :param request: FastAPI request (for auth).
        :param host_id: Host identifier, e.g. ``"host_a1b2c3d4..."``.
        :param path: Absolute path inside the repo on the host to list
            worktrees for, e.g. ``"/Users/alice/myrepo"``.
        :returns: ``{"object": "list", "data": [{path, branch,
            is_main, detached, updated_at?}, ...]}`` (main first).
        :raises HTTPException: 404 if host not found, 403 if not owned
            by caller, 409 if host is offline/unresponsive, 400 on path
            validation or a non-git path.
        """
        from omnigent.server.routes._host_worktree import (
            WorktreeHostUnavailableError,
            WorktreeProxyError,
            list_worktrees_on_host,
        )

        # require_user: unauthenticated callers 401 instead of slipping
        # past the owner check below as None.
        user_id = require_user(request, auth_provider)

        host = await asyncio.to_thread(host_store.get_host, host_id)
        if host is None:
            raise HTTPException(status_code=404, detail="host not found")
        if user_id is not None and host.user_id != user_id:
            raise HTTPException(status_code=403, detail="not your host")

        if not path.strip():
            raise HTTPException(status_code=400, detail="path must not be empty")
        if "\x00" in path:
            raise HTTPException(status_code=400, detail="path must not contain NUL bytes")

        conn = host_registry.get(host.host_id)
        if conn is None:
            raise _host_absent_error(host)

        try:
            worktrees = await list_worktrees_on_host(
                host_registry=host_registry,
                host_conn=conn,
                repo_path=path,
            )
        except WorktreeHostUnavailableError as exc:
            raise HTTPException(status_code=409, detail=exc.message) from exc
        except WorktreeProxyError as exc:
            # Not a git repo / git failure — user-correctable; the picker
            # treats this as "no worktrees here".
            raise HTTPException(status_code=400, detail=exc.message) from exc

        return {"object": "list", "data": worktrees}

    return router
