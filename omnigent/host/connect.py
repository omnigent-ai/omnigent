"""Host process main loop for ``omnigent host``.

Connects to the server via WebSocket, registers as a host, and
listens for ``host.launch_runner`` / ``host.stop_runner`` frames.
Spawns runner subprocesses on demand and reports results back to
the server.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import errno
import functools
import importlib
import itertools
import json
import logging
import os
import random
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, SupportsIndex, SupportsInt, TypeVar, cast

import click
import httpx
import psutil
import websockets.asyncio.client
import yaml
from pydantic import ValidationError
from websockets.exceptions import ConnectionClosed, InvalidStatus, InvalidURI

from omnigent._platform import (
    IS_POSIX,
    WINDOWS_ENV_PASSTHROUGH,
    installed_interactive_shells,
    normalize_interactive_shells,
)
from omnigent.cli_invocation import cli_invocation
from omnigent.debug_logging import (
    ORIGIN_WORKSPACE_ID_ENV_VAR,
    PRIMARY_SESSION_ID_ENV_VAR,
    USER_ID_ENV_VAR,
    debug_event,
    publish_origin_identity,
    runner_log_scope,
)
from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.errors import (
    ErrorCategory,
    ErrorImpact,
    ErrorPhase,
    category_for_code,
    phase_for_code,
)
from omnigent.gateway_inference import gateway_inference_map
from omnigent.harness_accounts import HarnessAccount, HarnessAccounts
from omnigent.harness_aliases import (
    canonicalize_harness,
    harness_account_key,
    is_claude_sdk_harness_name,
)
from omnigent.harness_availability import HARNESS_BINARY_MISSING, HarnessAvailability
from omnigent.host import HOST_FATAL_EXIT_CODE
from omnigent.host.daemon_lifecycle import DaemonLifecycleLock
from omnigent.host.extension import HostExtension, load_host_extension
from omnigent.host.frames import (
    DISK_STATUS_MAX_VOLUMES,
    HARNESS_NOT_CONFIGURED_ERROR_CODE,
    HOST_CAPABILITIES,
    LAUNCH_HANDLER_FAILED_ERROR_CODE,
    RUNNER_LOG_TAIL_HEADING,
    SERVER_CAP_DISK_STATUS,
    SERVER_CAPABILITIES_HEADER,
    WORKSPACE_MISSING_ERROR_CODE,
    HostChromeBrowserConfigFrame,
    HostChromeBrowserConfigResultFrame,
    HostChromeCopySignInsFrame,
    HostChromeCopySignInsResultFrame,
    HostChromeProfileResetFrame,
    HostChromeProfileResetResultFrame,
    HostChromeProfileSetupCancelFrame,
    HostChromeProfileSetupCancelResultFrame,
    HostChromeProfileSetupCompletedFrame,
    HostChromeProfileSetupConfigFrame,
    HostChromeProfileSetupConfigResultFrame,
    HostChromeProfileSetupFrame,
    HostChromeProfileSetupResultFrame,
    HostChromeProfileSetupSettingsFrame,
    HostChromeProfileSetupStatusFrame,
    HostChromeProfileSetupStatusResultFrame,
    HostCloneRepositoryFrame,
    HostConnectionErrorFrame,
    HostCreateDirFrame,
    HostCreateDirResultFrame,
    HostCreateWorktreeFrame,
    HostCreateWorktreeResultFrame,
    HostDetectCredentialsFrame,
    HostDetectCredentialsResultFrame,
    HostDiskStatusFrame,
    HostFrame,
    HostFsRequestFrame,
    HostFsResultFrame,
    HostFsWriteFrame,
    HostHarnessLoginCancelFrame,
    HostHarnessLoginCancelResultFrame,
    HostHarnessLoginCompletedFrame,
    HostHarnessLoginFrame,
    HostHarnessLoginResultFrame,
    HostHarnessLogoutFrame,
    HostHarnessLogoutResultFrame,
    HostHarnessReadinessFrame,
    HostHarnessStartupFrame,
    HostHarnessStartupResultFrame,
    HostHelloFrame,
    HostImportedLocalSession,
    HostImportLocalByIdFrame,
    HostImportLocalCancelFrame,
    HostImportLocalDoneFrame,
    HostImportLocalFrame,
    HostImportLocalProgressFrame,
    HostImportLocalProgressStopFrame,
    HostInstallHarnessFrame,
    HostInstallHarnessResultFrame,
    HostLaunchRunnerFrame,
    HostLaunchRunnerResultFrame,
    HostListDirEntry,
    HostListDirFrame,
    HostListDirResultFrame,
    HostListWorktreesFrame,
    HostListWorktreesResultFrame,
    HostMcpServersFrame,
    HostMcpServersResultFrame,
    HostMcpToolsFrame,
    HostMcpToolsResultFrame,
    HostModelOptionsFrame,
    HostModelOptionsResultFrame,
    HostPluginsFrame,
    HostPluginsResultFrame,
    HostProbeAccountsFrame,
    HostProbeAccountsResultFrame,
    HostRecoverSessionsFrame,
    HostRefreshHarnessesFrame,
    HostRefreshHarnessesResultFrame,
    HostRemoveWorktreeFrame,
    HostRemoveWorktreeResultFrame,
    HostRunnerExitedFrame,
    HostRunnerStatusFrame,
    HostRunnerStatusResultFrame,
    HostSessionStopStatusFrame,
    HostSessionStopStatusResultFrame,
    HostSetMcpServerEnabledFrame,
    HostSetMcpServerEnabledResultFrame,
    HostSkillContentFrame,
    HostSkillContentResultFrame,
    HostSkillsFrame,
    HostSkillsResultFrame,
    HostStatFrame,
    HostStatResultFrame,
    HostStopRunnerFrame,
    HostStopRunnerResultFrame,
    HostStoreSecretFrame,
    HostStoreSecretResultFrame,
    HostWorkspaceCallFrame,
    HostWorkspaceCancelFrame,
    ImportSessionChunkingUnsupportedError,
    decode_host_frame,
    encode_host_frame,
    encode_import_local_session_frames,
    frame_for_server,
    parse_server_capabilities,
    workspace_missing_message,
)
from omnigent.host.git_clone import clone_repository
from omnigent.host.git_worktree import (
    WorktreeError,
    create_worktree,
    list_worktrees,
    remove_worktree,
)
from omnigent.host.identity import HostIdentity, load_or_create_host_identity
from omnigent.host.maintenance import HostMaintenanceJanitor
from omnigent.host.runner_zygote import (
    ZygoteManager,
    ZygoteRunnerProc,
    ZygoteUnavailable,
    claim_prestarted_runner_zygote,
    runner_zygote_enabled,
)
from omnigent.host.session_env import consume_session_env_handoff
from omnigent.host.session_stop_tracking import SessionStopTracking
from omnigent.inner import _proc
from omnigent.onboarding.harness_accounts import (
    HARNESS_ACCOUNT_KEYS,
    probe_harness_account,
)
from omnigent.onboarding.harness_auth import (
    adopt_env_credential,
    detect_adoptable_credentials,
    store_harness_credential,
)
from omnigent.onboarding.harness_install import (
    harness_cli_installed,
    harness_cli_unusable_reason,
    harness_cli_version,
    harness_setup_hint,
    invalidate_harness_probe_caches,
    launch_probe_scope,
    try_install_harness_cli,
    ui_install_key,
)
from omnigent.onboarding.harness_login import (
    CodexLoginSession,
    claude_logout,
    codex_logout,
)
from omnigent.onboarding.harness_readiness import (
    configured_harness_map,
    harness_is_configured,
)
from omnigent.onboarding.provider_config import ANTHROPIC_FAMILY, OPENAI_FAMILY
from omnigent.process_logging import (
    LOG_TTY_FD_ENV_VAR,
    PROCESS_LOG_FILE_ENV_VAR,
    child_logging_popen_kwargs,
    configure_process_logging,
    display_log_path,
    nonblocking_terminal_stdio,
    open_process_log_file,
    process_log_dir,
    redact_log_text,
    should_log_to_stderr,
)
from omnigent.runner.chrome_browser_profile import (
    CHROME_BROWSER_PROFILE_SETUP_ENV,
    ChromeBrowserProfileSetup,
    configured_profile_setup,
    parse_profile_setup,
    profile_setup_error,
)
from omnigent.runner.identity import (
    RUNNER_AUTH_REJECTED_EXIT_CODE,
    RUNNER_CONNECT_MARKER_ENV_VAR,
    RUNNER_DELEGATED_AUTH_ENV_VAR,
    RUNNER_FINISH_WORK_SIGNAL,
    RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR,
    RUNNER_ID_ENV_VAR,
    RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR,
    RUNNER_INTERACTIVE_SHELLS_ENV_VAR,
    RUNNER_LAUNCH_HARNESS_ENV_VAR,
    RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR,
    RUNNER_PARENT_PID_ENV_VAR,
    RUNNER_SESSION_ENV_NAMES_ENV_VAR,
    RUNNER_SLICE_KEY_ENV_VAR,
    RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
    RUNNER_WORKSPACE_ENV_VAR,
    runner_sign_in_is_pending,
    token_bound_runner_id,
)
from omnigent.runner.transports.ws_tunnel.diagnostics import TunnelDiagnostics
from omnigent.runner.transports.ws_tunnel.frames import (
    PingFrame,
    PongFrame,
    decode_frame,
    encode_frame,
)
from omnigent.runtime.harnesses.paths import (
    HARNESS_TMP_PARENT_ENV_VAR,
    absolute_harness_tmp_parent,
    resolve_harness_tmp_parent,
)
from omnigent.runtime.websocket_metrics import (
    classify_disconnect_reason,
    record_websocket_connected,
    record_websocket_disconnected,
    websocket_close_code,
    websocket_close_reason,
    websocket_rate_limit_hint,
)
from omnigent.scheduled_context import current_scheduled_run, scheduled_run_scope
from omnigent.session_import.errors import (
    MISSING_SQLITE_MESSAGE,
    SESSION_READ_FAILURE_REASONS,
    ImportErrorCode,
    SessionReadFailure,
    mentions_missing_sqlite,
)
from omnigent.session_import.models import IMPORT_SOURCE_LABELS
from omnigent.util.env_credentials import env_names_with_omnigent_prefix
from omnigent.util.suspend_watch import watch_for_resume
from omnigent.util.tls import client_ssl_context
from omnigent.util.tunnel_limits import (
    TUNNEL_AUTH_RETRY_BASE_ENV_VAR,
    TUNNEL_KEEPALIVE_PING_INTERVAL_S,
    TUNNEL_KEEPALIVE_PING_TIMEOUT_S,
    tunnel_auth_retry_delay_s,
)
from omnigent.util.ws_proxy import (
    open_proxy_connect_socket,
    redact_proxy_url,
    ws_env_proxy_url,
)
from omnigent.version import VERSION

if TYPE_CHECKING:
    from omnigent.harnesses.cursor_native.main import CursorModelOption
    from omnigent.host.chrome_browser_host import ChromeBrowserHost
    from omnigent.host.chrome_profile_setup import ChromeProfileSetup, SetupOutcome
    from omnigent.host.chrome_sign_in_copy import SignInCopier
    from omnigent.host.mcp_tools import HostMcpTools
    from omnigent.host.workspace_binding import WorkspaceSocketBinding
    from omnigent.host.workspace_service import WorkspaceSocket
    from omnigent.workspace_fs import WorkspaceReader

# Workspaces whose fs reader (and change registry) stay warm between requests.
_FS_READER_CACHE_SIZE = 8


# Older servers omit a create's timeout_s and wait 150 s for its reply; finish inside that.
_LEGACY_SERVER_CREATE_BUDGET_S = 140.0

_logger = logging.getLogger(__name__)

# How long one ``cursor-agent models`` listing serves New Chat pickers on this host.
_CURSOR_MODEL_CATALOG_TTL_S = 60.0
_T = TypeVar("_T")


def _print_host_status(
    message: str,
    *,
    stderr: bool = False,
    runner_id: str | None = None,
    session_id: str | None = None,
) -> None:
    """A detached console must not interrupt host work or replace its failure cause."""
    stream = sys.stderr if stderr else sys.stdout
    try:
        print(message, file=stream, flush=True)
    except (OSError, ValueError) as exc:
        if (
            isinstance(exc, BrokenPipeError)
            and (stream is sys.__stdout__ or stream is sys.__stderr__)
            and stream is not None
        ):
            # Python retries buffered output at shutdown and can replace the exit code.
            # Confirm the real stream is broken before redirecting its descriptor.
            with contextlib.suppress(OSError, ValueError):
                try:
                    stream.flush()
                except BrokenPipeError:
                    with open(os.devnull, "w") as sink:
                        os.dup2(sink.fileno(), stream.fileno())
        # A log handler may share the detached console.
        with contextlib.suppress(OSError, ValueError):
            _logger.warning(
                "Host console output is unavailable",
                extra=debug_event(
                    "host_console_write_failed",
                    runner_id=runner_id,
                    session_id=session_id,
                    exception_type=type(exc).__name__,
                    stream="stderr" if stderr else "stdout",
                ),
            )


def _coerce_int(value: object) -> int:
    """Convert a validated JSON scalar with the standard ``int`` semantics."""
    return int(cast(str | bytes | bytearray | SupportsInt | SupportsIndex, value))


# Quick-probe cadence. Binary appearance itself is not cheap to probe on
# every wakeup: a shutil.which miss walks the whole PATH, and on hosts where
# each stat is expensive (long PATH, endpoint-security filter drivers) a 5s
# cadence over several uninstalled harnesses burns a sustained CPU core while
# the daemon is idle — hence the TTL verdict cache below.
HARNESS_READINESS_REFRESH_INTERVAL_S = 5.0
# Auth changes and removals need the full, potentially expensive readiness map.
HARNESS_READINESS_FULL_REFRESH_INTERVAL_S = 60.0
HARNESS_ACCOUNT_PROBE_TIMEOUT_S = 7.0
HARNESS_LOGIN_START_TIMEOUT_S = 20.0
HARNESS_LOGIN_COMPLETION_TIMEOUT_S = 15 * 60.0
# How long a quick-probe verdict stays cached. New-CLI installs surface within
# this window (a minute of badge staleness is invisible); the quick probe's
# 5s cadence re-uses the cached verdict for free. Matches the full-refresh
# cadence so quick-probe staleness never exceeds a full-refresh window.
HARNESS_READINESS_QUICK_PROBE_CACHE_TTL_S = 60.0
_quick_probe_cache: dict[str, float] = {}
_quick_probe_cached: dict[str, bool] = {}


def _invalidate_quick_probe_cache() -> None:
    """Drop cached quick-probe verdicts (tests; installs refilled within TTL)."""
    _quick_probe_cache.clear()
    _quick_probe_cached.clear()


def _harness_now_configured(harness: str) -> bool:
    """harness_is_configured through the quick-probe TTL cache."""
    now = time.monotonic()
    stamp = _quick_probe_cache.get(harness)
    if stamp is not None and now - stamp < HARNESS_READINESS_QUICK_PROBE_CACHE_TTL_S:
        return _quick_probe_cached[harness]
    verdict = harness_is_configured(harness)
    _quick_probe_cache[harness] = now
    _quick_probe_cached[harness] = verdict
    return verdict


def _unavailable_harness_became_ready(
    previous: Mapping[str, HarnessAvailability],
) -> bool:
    """Detect newly available binaries; auth and tmux changes wait for the full refresh."""
    return any(
        (availability is False or availability == HARNESS_BINARY_MISSING)
        and _harness_now_configured(harness)
        for harness, availability in previous.items()
    )


def _runner_log_dir() -> Path:
    """Return the directory holding per-session runner logs for this host.

    Each ``host.launch_runner`` writes its runner subprocess's captured
    stdout/stderr to a ``runner-*.log`` file here. Computed at call time
    (not a module constant) so tests that repoint ``Path.home`` see the
    override.

    :returns: The runner log directory, e.g.
        ``<data-dir>/logs/runner``.
    """
    return process_log_dir("runner")


# Max bytes read from the end of a dead runner's log when composing an
# exit report. 4 KiB is roughly the last 40-60 lines — enough to carry
# a Python traceback or the tunnel rejection message.
_LOG_TAIL_MAX_BYTES = 4096

# Max log-tail lines included in a runner exit report. The report ends
# up verbatim in a CLI error message, so it must stay short enough that
# the error summary above it remains visible.
_LOG_TAIL_MAX_LINES = 15

# Poll cadence for the per-runner exit watcher. 0.5s matches the client's
# steady-state online-poll cadence (daemon_launch.DAEMON_POLL_INTERVAL_S),
# so a crashed runner is reported within about one client poll.
_RUNNER_WATCH_INTERVAL_S = 0.5

# The server's 30s send wait handles user feedback; this host check also covers
# create-time launches and outlasts the runner's 150s pending-sign-in wait.
_RUNNER_CONNECT_DEADLINE_S = 180.0

# How often a local import that asked for progress tells the server how far it got, when
# nothing else has: the heartbeat covers enumeration and slow reads between sessions.
_IMPORT_PROGRESS_INTERVAL_S = 10.0

# After the server rejects this host's credentials, the tunnel stays up until no
# launch has been starting for the settle window, so a waiting send gets the cause.
_REJECTED_TUNNEL_SETTLE_S = 2.0
_REJECTED_TUNNEL_DRAIN_CAP_S = 30.0
# A connected host re-checks its credentials on this cadence, so one that stops
# working while no runner is starting still takes the host offline.
_CREDENTIAL_PROBE_INTERVAL_S = 300.0
_CREDENTIAL_PROBE_RECHECK_S = 10.0


def _any_path_exists(paths: Sequence[Path]) -> bool:
    """Whether any of *paths* exists; blocking, so call it off the loop."""
    return any(path.exists() for path in paths)


def _connect_marker_path(log_path: Path) -> Path:
    """Return this launch's marker path next to its process log."""
    return log_path.with_suffix(".connected")


# Collect adopted children every two seconds. Process discovery runs off-loop;
# exit-status collection uses nonblocking waits.
_ORPHAN_REAP_INTERVAL_S = 2.0


def _install_child_subreaper() -> bool:
    """Make this process reap orphaned descendants (Linux only).

    ``prctl(PR_SET_CHILD_SUBREAPER, 1)`` asks the kernel to reparent any
    orphaned descendant — e.g. a harness's detached tool subprocess whose
    runner parent exited — to THIS process instead of PID 1, so the host's
    orphan reaper can ``wait()`` on it even when the host is not itself
    PID 1 (e.g. ``omni host --server`` launched under a shell). When the
    host already IS PID 1 (container entrypoint) orphans reparent here
    regardless and this call is a harmless no-op.

    Complements — does not replace — the per-runner ``_watch_runner``
    reaping of the host's own direct children.

    :returns: ``True`` if the subreaper bit was set; ``False`` on non-Linux
        or if ``prctl`` is unavailable. Both are non-fatal: direct-child
        reaping and the PID-1 case still work; only the non-PID-1 orphan
        case degrades.
    """
    if sys.platform != "linux":
        return False
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        _PR_SET_CHILD_SUBREAPER = 36
        return libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == 0
    except (OSError, AttributeError):
        return False


def _read_log_tail(path: Path, max_bytes: int = _LOG_TAIL_MAX_BYTES) -> str:
    """Read the last portion of a runner log file for diagnostics.

    :param path: The runner's captured stdout/stderr log file, e.g.
        ``Path("~/.omnigent/logs/runner/runner-ab12.log")``.
    :param max_bytes: Max bytes to read from the end of the file,
        e.g. ``4096``.
    :returns: The decoded tail (lossy UTF-8 — runner output may
        contain arbitrary bytes), or ``""`` when the file is empty,
        missing, or unreadable. Diagnostics are best-effort: an
        unreadable log must not turn a useful "runner died with code
        1" answer into a failure.
    """
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - max_bytes))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _redact_log_tail(tail: str) -> str:
    """Mask credentials before runner-log excerpts reach the API or SPA.

    Reuse the shared redactor, including whitespace-separated credentials.
    """
    return redact_log_text(tail, include_whitespace_credentials=True)


def _runner_exit_error(exit_code: int | None, log_path: Path) -> str:
    """Compose the human-readable error for a runner that died.

    Carries the actual cause to the user: exit code, the host-side log
    path (for the full log), and the trailing log lines — the part that
    usually holds the traceback or tunnel-rejection message. Without
    this, the cause stays in a file on the host and every consumer just
    sees a connect timeout. Credential-shaped values in the tail are
    masked (see :func:`_redact_log_tail`) because the report travels to
    session viewers, not just host operators.

    :param exit_code: The runner process's exit code, e.g. ``1``.
        ``None`` when unknown.
    :param log_path: The runner's captured stdout/stderr log file.
    :returns: A multi-line error message ready to surface verbatim in
        a CLI error or API ``error`` field.
    """
    message = "runner process exited"
    if exit_code is not None:
        message += f" with code {exit_code}"
    message += f" (log on host: {display_log_path(log_path)})"
    tail = _read_log_tail(log_path)
    if tail.strip():
        lines = tail.strip().splitlines()[-_LOG_TAIL_MAX_LINES:]
        message += f"\n{RUNNER_LOG_TAIL_HEADING}\n" + _redact_log_tail("\n".join(lines))
    return message


def _url_is_loopback(url: str) -> bool:
    """Whether ``url``'s host is loopback (``127.0.0.1`` / ``localhost`` / ``::1``).

    Used to distinguish a daemon-spawned local server (no proxy in
    front) from a remote deploy behind the Databricks Apps ingress: the
    reconnect loop treats an abrupt ``no close frame`` as a benign
    ingress recycle only when there IS an ingress, and bounds
    connection-refused retries only when the server is local.

    :param url: A server or ws:// URL, e.g. ``"ws://127.0.0.1:49175"``.
    :returns: ``True`` for a loopback host, ``False`` otherwise (incl.
        unparseable URLs — fail toward "remote", the safer default for
        both reconnect heuristics).
    """
    from urllib.parse import urlparse

    try:
        return urlparse(url).hostname in ("127.0.0.1", "localhost", "::1")
    except ValueError:
        return False


def _connection_refused(exc: BaseException) -> bool:
    """Whether *exc* means the target port actively refused the connection.

    Dual-stack connects surface wrapped: asyncio combines per-address
    failures into ``OSError("Multiple exceptions: ...")`` whose errno is
    lost (only the ``[Errno N]`` texts survive), or an exception group.
    A wrapped form counts only when every sub-error is itself refused.

    :param exc: The exception a connect attempt raised.
    :returns: ``True`` for a connection-refused failure, ``False``
        otherwise (fail toward "not refused" — the loop keeps retrying).
    """
    if isinstance(exc, BaseExceptionGroup):
        return all(_connection_refused(sub) for sub in exc.exceptions)
    if not isinstance(exc, OSError):
        return False
    if exc.errno is not None:
        return exc.errno == errno.ECONNREFUSED
    errnos = re.findall(r"\[Errno (\d+)\]", str(exc))
    return bool(errnos) and all(int(n) == errno.ECONNREFUSED for n in errnos)


# Warm-up and capability discovery compete with the first dial for the
# interpreter, so they start once it settles. The cap keeps a slow dial (a
# credential helper, a distant server) from holding them back for long.
_FIRST_DIAL_WARMUP_MAX_WAIT_S = 0.5
_FIRST_LAUNCH_ARRIVAL_WAIT_S = 2.0
_FIRST_RUNNER_HEAD_START_MAX_S = 10.0
_FIRST_RUNNER_HEAD_START_POLL_S = 0.05
_DIAL_GATE_POLL_S = 0.05
_DIAL_GATE_MAX_WAIT_S = 1800.0
_RECONNECT_BASE_S = 0.5
_RECONNECT_CAP_S = 3.0
_RECONNECT_JITTER = 0.5
# Server recycles spread over [base, base * factor] (0.5-3 s), like the runner
# tunnel, so tunnels a rollout closes together don't all reconnect in one spike.
_RECYCLE_SPREAD_FACTOR = 6.0
# A rate-limited upgrade (HTTP 429) or close (1013) backs off from 1 s to a minute,
# waiting at least the server's hint, and resets only once a tunnel works.
_RATE_LIMIT_BACKOFF_BASE_S = 1.0
_RATE_LIMIT_BACKOFF_CAP_S = 60.0
# Hosts given the same hint spread over the following 20% instead of returning together.
_RATE_LIMIT_HINT_JITTER = 0.2
# Longest server hint honored, so a bad header can't park a host for hours.
_RATE_LIMIT_MAX_HINT_S = 120.0
# A skills request is answered within this long of reaching the host, inside the
# server's 15 s relay wait; waiting for the discovery lock and a rate-limited bundle
# read both count against it.
_SKILLS_ANSWER_BUDGET_S = 12.0
_SKILL_BUNDLE_READ_TIMEOUT_S = 10.0
# Each bundle read keeps at least this long, so a request that waited still reads once.
_SKILL_BUNDLE_MIN_READ_S = 1.0
# When the skills request being answered must be done; set as the host takes it up.
_skills_answer_deadline: ContextVar[float | None] = ContextVar(
    "skills_answer_deadline", default=None
)
# A refused connection means nothing is listening yet (a restarting server) and
# costs neither side anything, so it is retried on a short cadence instead of
# the backoff ladder. The window covers a restart; past it the ladder applies.
_REFUSED_RETRY_S = 0.25
_REFUSED_PROMPT_WINDOW_LOOPBACK_S = 20.0
# Shorter for a remote server, where many hosts may be retrying the same address.
_REFUSED_PROMPT_WINDOW_REMOTE_S = 5.0
# How often the lifecycle monitor re-checks that this daemon still owns its
# registry record. Cheap local-file read; a stale daemon retiring within a
# minute is prompt enough, and 60s keeps polling churn negligible.
# ``OMNIGENT_HOST_LIFECYCLE_POLL_S`` overrides it (e2e tests set it low so the
# self-terminate path is observable without a minute-long wait).
try:
    _LIFECYCLE_POLL_INTERVAL_S = float(os.environ.get("OMNIGENT_HOST_LIFECYCLE_POLL_S", "60"))
except ValueError:
    _LIFECYCLE_POLL_INTERVAL_S = 60.0
# Keep first startup tolerant of a cold server, but do not spend the library's
# full default timeout on each reconnect after an established tunnel drops.
_INITIAL_CONNECT_OPEN_TIMEOUT_S = 10.0
_RECONNECT_OPEN_TIMEOUT_S = 3.0
# Each consecutive handshake timeout doubles the next one up to this cap, so a
# server slow to accept (a replica handoff, or a fresh host's first connect
# under load) is still reached.
_OPEN_TIMEOUT_CAP_S = 30.0
# Consecutive handshake recycle failures before the prompt cadence gives way
# to normal backoff. An ingress cycle is brief; sustained 502 responses are an
# outage and shouldn't hammer the endpoint twice a second.
_RECYCLE_PROMPT_MAX_STREAK = 10
# Fresh hosts get a short auth-retry window for Databricks OAuth refreshes.
# Established hosts retry auth failures indefinitely, on the slower auth backoff, to
# preserve sessions.
_MAX_CONSECUTIVE_AUTH_ERRORS = 3
# Loopback refusals before exit (~5 min: prompt window, then backoff cap);
# nothing listens on the port, so the local server is gone.
_LOOPBACK_REFUSED_FATAL_ATTEMPTS = 160

# Consecutive post-connect 404 rejections (~90 s at the backoff cap) before the
# retry loop escalates its operator message from a transient hint to a "this may
# not self-heal" prompt. Operator-facing only — the host keeps retrying.
_AUTH_REJECT_ESCALATE_ATTEMPTS = 30

# Consecutive accepted-then-silent connections (upgrade completed, then the
# socket died without one inbound frame) before the reconnect loop treats the
# endpoint as unhealthy: it stops using the prompt "recycle" cadence and
# escalates once, loudly. A healthy tunnel sends a frame within seconds; an
# endpoint that accepts and never speaks is functionally down.
_SILENT_CONNECT_ESCALATE_ATTEMPTS = 10

# Capability discovery is advisory and must not delay the host channel forever.
_HOST_CAPABILITY_INIT_TIMEOUT_S = 15.0
# An optional in-process extension must not hold up the host channel or keep a
# replacement daemon waiting for the lifecycle lock during shutdown.
_HOST_EXTENSION_START_TIMEOUT_S = 1.0
_HOST_EXTENSION_STOP_TIMEOUT_S = 5.0

# Host-environment variables a spawned runner is allowed to inherit.
# Deliberately an allowlist (not ``{**os.environ}``): the host runs as the
# user, so its environment holds the user's personal secrets (API keys,
# tokens). A runner has no need for those — agent credentials and config
# come from the agent spec, not the host owner's shell (spec
# self-containment). Anything an agent
# legitimately needs must flow through its spec's env config. Limited to
# process essentials (PATH/HOME/shell/locale/temp) and TLS trust stores so
# the runner's outbound HTTPS still works.
_RUNNER_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "PYTHONPATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TMPDIR",
        # Windows' temp dirs: a runner keeps its terminal dirs where its host's
        # orphan sweep looks for them.
        "TEMP",
        "TMP",
        # The daemon and runner resolve OS-keyring credentials in the user's session.
        "DBUS_SESSION_BUS_ADDRESS",
        "XDG_RUNTIME_DIR",
        "PYTHON_KEYRING_BACKEND",
        "TZ",
        "TERM",
        "TERMINFO",
        "TERMINFO_DIRS",
        "LANG",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        # git's own CA paths: git built on libcurl-gnutls ignores SSL_CERT_FILE,
        # so sandboxes that terminate TLS (e.g. OpenShell) inject these instead.
        "GIT_SSL_CAINFO",
        "GIT_SSL_CAPATH",
        # Force UTF-8 I/O on Windows. Without this, Python on Windows defaults
        # to the system ANSI code page (e.g. cp1252), causing UnicodeEncodeError
        # when the host daemon / runner prints Unicode characters such as "✓" or
        # "↑" in connection status messages — which kills the tunnel in an
        # infinite reconnect loop. Safe to propagate: a non-secret interpreter
        # flag. No-op on POSIX where UTF-8 is the default.
        "PYTHONUTF8",
        # Environment descriptor baked into the sandbox host image
        # (deploy/docker/Dockerfile `host` target), never set on
        # laptops. Claude Code refuses --dangerously-skip-permissions
        # under root unless this devcontainer-convention flag is set,
        # and sandbox containers run as root — without it the
        # claude-sdk harness cannot start inside managed sandboxes.
        "IS_SANDBOX",
        # Databricks config selectors are not bearer secrets. They must
        # reach host-spawned runners so native harnesses resolve the same
        # profile/config file the host resolved (e.g. a spec-declared
        # executor.profile propagated into the daemon's env).
        "DATABRICKS_CONFIG_PROFILE",
        "DATABRICKS_CONFIG_FILE",
        # Discovery and invocation must read the same harness config directories.
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "GENIE_HOME",
        # Forge CLI config selectors must agree across CLI, daemon, and runner.
        # Forward paths and hosts; bearer-token environment variables remain excluded.
        "GLAB_CONFIG_DIR",
        "GITLAB_HOST",
        "GLAB_HOST",
        "GH_CONFIG_DIR",
        "XDG_CONFIG_HOME",
        "XDG_CONFIG_DIRS",
        # DATABRICKS_AUTH_STORAGE selects the token-storage backend ("secure"
        # OS keychain vs "plaintext" JSON cache) — also a non-secret selector.
        # Without it a runner falls back to the ~/.databrickscfg [__settings__]
        # auth_storage default and can resolve a DIFFERENT token store than the
        # host/daemon (which inherits it via the daemon env's DATABRICKS_ prefix
        # in cli.py). That mismatch makes the runner read an empty/stale store
        # and fail to mint a token — the runner tunnel is rejected with HTTP 401
        # even though the host authenticated fine.
        "DATABRICKS_AUTH_STORAGE",
        # Runtime config/data-dir selection. These are filesystem PATHS, not
        # secrets, so they're safe to propagate to the host owner's own
        # daemon/runner subprocesses. They MUST propagate so the whole local
        # chain (CLI → daemon → local server → runner) agrees:
        #   - OMNIGENT_CONFIG_HOME: where config.yaml / provider config live,
        #     so the runner resolves the same providers the CLI configured.
        #   - OMNIGENT_DATA_DIR: where the sqlite db + pidfile live, so the
        #     CLI doesn't read the local-server pidfile from one dir while the
        #     daemon writes it to another (that mismatch timed out discovery).
        # OMNIGENT_DATABASE_URI is intentionally NOT here — it may embed a
        # DB password, so it's propagated to the local daemon only (see
        # cli._ensure_host_daemon), never to a (possibly hosted) runner.
        "OMNIGENT_CONFIG_HOME",
        "OMNIGENT_DATA_DIR",
        "OMNIGENT_HARNESS_TMP_PARENT",
        # Path to the MCP sign-in status file; the executor must read the
        # same file the host lists in /mcp to reconnect after sign-in.
        "OMNIGENT_MCP_AUTH_STATUS_FILE",
        # The workspace this host is bound to (cli_auth.load_databricks_org_id),
        # so runners keep routing to it when the stored record changes.
        "OMNIGENT_DATABRICKS_ORG_PIN",
        # Auth provider selection. The env-unset default was flipped
        # to "accounts", so the whole CLI → daemon → local-server chain has
        # to agree on the mode. Without this, the daemon strips
        # OMNIGENT_AUTH_PROVIDER and the daemon-spawned local server
        # silently boots in accounts mode while the CLI thinks it's talking
        # to a header-mode server — every CLI request 401s (e.g. the
        # test_run_omnigent_resumption suite). Not a secret; safe to propagate to
        # any subprocess.
        "OMNIGENT_AUTH_PROVIDER",
        # Multi-user opt-in switch (create_auth_provider): OMNIGENT_AUTH_ENABLED
        # turns the env-unset header/local default into accounts (or oidc, when
        # OMNIGENT_OIDC_* is set); =0 opts back out. Must propagate down the
        # CLI → daemon → local-server chain or `omnigent run`/`connect` would
        # spawn the wrong auth mode while the operator set the switch on the CLI.
        # Not a secret.
        "OMNIGENT_AUTH_ENABLED",
        # Wrapper CLI name (e.g. ``isaac omni``). Runner-side hints built by
        # cli_invocation() must name the command the user actually runs.
        # Not a secret.
        "OMNIGENT_WRAPPER_COMMAND",
        # Process logging controls. These are diagnostics knobs, not secrets.
        "OMNIGENT_LOG_LEVEL",
        "OMNIGENT_LOG_TO_STDERR",
        LOG_TTY_FD_ENV_VAR,
        # Debug-log sink config. A secret-provider command is preferred because
        # the uploader invokes it asynchronously and keeps its output in memory.
        # The static secret remains supported for existing integrations.
        "OMNIGENT_DEBUG_LOG_CLIENT_ID",
        "OMNIGENT_DEBUG_LOG_CLIENT_SECRET",
        "OMNIGENT_DEBUG_LOG_CLIENT_SECRET_COMMAND",
        "OMNIGENT_DEBUG_LOG_WORKSPACE_URL",
        "OMNIGENT_DEBUG_LOG_ENDPOINT",
        # Secret-store backend selector. The CLI's `configure harnesses` stores
        # pasted API keys via the file backend when this is set (headless /
        # locked-keyring hosts), writing `keychain:<name>` refs. The runner
        # RESOLVES those refs, so it must pick the SAME backend — otherwise it
        # falls back to the OS keyring and fails with "no stored secret named
        # …" for a key the CLI just saved to the file. Not a secret (a boolean
        # flag); safe to propagate.
        "OMNIGENT_DISABLE_KEYRING",
        # claude-sdk sandbox bypass flag. A diagnostic knob (not a
        # secret — a plain boolean) read inside the harness to decide
        # whether to wrap the brain CLI in sandbox-exec. Without it in
        # the allowlist the daemon→runner env strip drops it, so a bare
        # ``OMNIGENT_CLAUDE_SDK_NO_SANDBOX=1 omnigent run …`` had no
        # effect (the operator also had to set
        # ``OMNIGENT_RUNNER_ENV_PASSTHROUGH=OMNIGENT_CLAUDE_SDK_NO_SANDBOX``).
        # Safe to propagate: not a secret.
        "OMNIGENT_CLAUDE_SDK_NO_SANDBOX",
        # Opt-in routing of policy-gated claude-sdk shell through sys_os_shell, read in
        # the runner. A plain boolean switch, not a secret.
        "OMNIGENT_CLAUDE_SDK_GATED_SHELL_VIA_OS_TOOL_ENABLED",
        # Native-Claude launcher plugin selector: the entry-point NAME of a
        # launcher registered in the ``omnigent.claude_launcher`` group (e.g.
        # ``isaac``). Read by omnigent.claude_launcher.resolve_claude_launch in
        # the managed-host runner (``_auto_create_claude_terminal``) to wrap the
        # Claude launch through a downstream binary.
        # The daemon→runner env strip would otherwise drop it, leaving the
        # runner on the default launch. Safe to propagate: not a secret, just a
        # plugin name.
        "OMNIGENT_CLAUDE_LAUNCHER",
        # Claude native project .mcp.json consent switch (decline); not a secret.
        "OMNIGENT_CLAUDE_PROJECT_MCP_SERVERS",
        # claude-sdk executor reads this and forwards it as CLAUDE_CODE_ENTRYPOINT;
        # the daemon→runner strip would otherwise drop it. Not a secret.
        "OMNIGENT_CLAUDE_CODE_ENTRYPOINT",
        # Claude-family background-title model override (a model alias). Not a secret.
        "OMNIGENT_BACKGROUND_TITLE_CLAUDE_MODEL",
        # Testing knob: override the context window size for compaction
        # trigger threshold. Not a secret — a plain integer.
        "AP_CONTEXT_WINDOW_OVERRIDE",
        # Claude Code's Bedrock-mode switch: a non-secret boolean flag that
        # turns on AWS Bedrock / Bedrock-compatible gateway mode. The matching
        # credential (AWS_BEARER_TOKEN_BEDROCK) and endpoint
        # (ANTHROPIC_BEDROCK_BASE_URL) are NOT here: they are credentials and
        # live in HARNESS_CREDENTIAL_ENV_VARS, mirroring ANTHROPIC_API_KEY /
        # ANTHROPIC_BASE_URL. Safe to propagate: not a secret.
        "CLAUDE_CODE_USE_BEDROCK",
        # Claude Code's Bedrock-auth-skip switch: a non-secret boolean flag
        # that disables AWS SigV4 auth so Claude Code can talk to a LiteLLM
        # proxy fronting Bedrock. Without it the runner attempts native AWS
        # auth, which fails for non-AWS proxies. Same rationale as
        # CLAUDE_CODE_USE_BEDROCK above. Safe to propagate: not a secret.
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
        # Claude Code's telemetry opt-in: a non-secret boolean the claude-sdk
        # harness reads to export claude_code.* metrics/events. Must survive
        # the CLI→daemon→runner env strips alongside its OTEL_* exporter
        # config (prefix allowlist) and OMNIGENT_TELEMETRY_ENABLED below —
        # otherwise a background daemon silently disables Claude Code
        # telemetry that a foreground run exports fine.
        "CLAUDE_CODE_ENABLE_TELEMETRY",
        # Non-secret Claude Code flags the native-claude provider path reads from
        # os.environ. If stripped, the runner re-adds CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1,
        # which turns off MCP tool search and loads every tool schema eagerly.
        "CLAUDE_CODE_USE_GATEWAY",
        "ENABLE_TOOL_SEARCH",
        # Claude Code's subagent model selector (a model name, not a secret).
        "CLAUDE_CODE_SUBAGENT_MODEL",
        # Kubernetes config path. A filesystem path (typically
        # ``~/.kube/config``), not a bearer secret — the file *contains*
        # cluster certs/tokens but the env var is just a path string,
        # analogous to ``HOME``. Without it, ``kubectl`` / helm / k9s
        # inside the agent's shell fall back to the default path which may
        # not match what the host owner configured (e.g. a non-standard
        # kubeconfig location or a colon-separated multi-file list).
        "KUBECONFIG",
        # ssh-agent socket path. Same class as KUBECONFIG above: a path to a
        # unix socket, not a bearer secret. Without it every runner-spawned
        # context (sys_os_shell, terminal panes, coding sub-agents) loses
        # ssh-agent auth, so git-over-SSH and SSH-cert-authenticated tooling
        # fail with "dial unix: missing address".
        "SSH_AUTH_SOCK",
        # The user's URL-opener command (e.g. a remote-dev helper that forwards
        # URLs and OAuth callbacks to the laptop). A command name, not a secret.
        # Without it, CLI logins in the agent fall back to a local browser.
        "BROWSER",
        # gcloud Application Default Credentials selectors, same class as
        # KUBECONFIG above: AGY_ADC_AUTH is the boolean the Antigravity CLI
        # (agy) reads to pick ADC auth, GOOGLE_APPLICATION_CREDENTIALS is a
        # filesystem path to the ADC file (not the credential itself), and the
        # project ids are plain selectors. Without them the CLI->daemon->runner
        # strips drop the user's gcloud login, so every antigravity-native pane
        # dispatched through a background host blocks at agy's interactive
        # "Select login method" menu despite a valid ADC credential.
        # CLOUDSDK_CONFIG / CLOUDSDK_ACTIVE_CONFIG_NAME select a non-default
        # gcloud config dir/name. Deliberately exact names, NOT a CLOUDSDK_
        # prefix: gcloud also defines CLOUDSDK_AUTH_ACCESS_TOKEN /
        # CLOUDSDK_AUTH_REFRESH_TOKEN, which are live credentials and must not
        # ride an open-ended prefix into the runner/harness environment.
        "AGY_ADC_AUTH",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "GOOGLE_CLOUD_PROJECT",
        "GOOGLE_CLOUD_QUOTA_PROJECT",
        "CLOUDSDK_CONFIG",
        "CLOUDSDK_ACTIVE_CONFIG_NAME",
        # Telemetry master opt-in. MUST propagate, or the daemon-spawned runner
        # (and the harness it spawns) never see OMNIGENT_TELEMETRY_ENABLED, so
        # telemetry.init() no-ops there and omni-runner / omni-harness export
        # nothing — inheriting OTEL_* alone is no longer enough now that
        # telemetry is opt-in. Not a secret (a boolean). The OMNIGENT_OTEL_*
        # knobs (capture-content, FastAPI toggle) ride the prefix allowlist below.
        "OMNIGENT_TELEMETRY_ENABLED",
        # Preserve the harness stderr opt-in through daemon and runner hops.
        "OMNIGENT_HARNESS_STDERR_ENABLED",
        # Runner release flags must survive CLI -> daemon -> runner.
        "OMNIGENT_FEATURES",
        # Idle-reap windows and the human-wait hold the runner reads at boot
        # (``0`` disables each). Numeric tuning knobs, not secrets.
        "OMNIGENT_HARNESS_IDLE_TIMEOUT_S",
        "OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S",
        "OMNIGENT_RUNNER_HUMAN_WAIT_HOLD_S",
        # Preserve the Claude config-edit guard switch in spawned runners.
        "OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED",
        # The runner's tunnel connect reads this non-secret listener-owner kill switch, so it
        # must survive both hops.
        "OMNIGENT_LOCAL_SERVER_REUSE_OWNER_CHECK",
        "OMNIGENT_GOOSE_APPROVAL_GUARD",
        # Policy-server outage fallback the native policy hook reads in the
        # runner (``deny`` fails closed). Governance knob, not a secret.
        "OMNIGENT_POLICY_UNAVAILABLE_ACTION",
        # The refused-tunnel backoff base, so the host's runners follow the same schedule.
        TUNNEL_AUTH_RETRY_BASE_ENV_VAR,
        # Opaque request-routing headers (dev/test): a JSON header map folded by
        # cli_auth.databricks_request_headers into every client→server connection
        # so a request pins to a specific server instance/replica. Must reach the
        # spawned runner so its tunnel + server callbacks route to the SAME
        # instance the host registered on — otherwise the host lands on the
        # selected instance while its runners fall back to the default one.
        # Routing config, not a secret; unset in prod. Allowlisting it forwards it
        # host→runner intrinsically, so the setter need not also list it in
        # OMNIGENT_RUNNER_ENV_PASSTHROUGH.
        "OMNIGENT_DATABRICKS_EXTRA_HEADERS",
        # The operator's env-forwarding control var itself. Without it here, the
        # var is stripped before it reaches the daemon in --server mode (the
        # remote daemon prefixes are DATABRICKS_ + LC_/MLFLOW_/OTEL_/OMNIGENT_OTEL_,
        # not plain OMNIGENT_), so _build_runner_env never sees the names it lists
        # and the whole passthrough is a no-op remotely. It carries only env var
        # NAMES, not secrets, so allowlisting it leaks nothing on its own.
        # (Literal, not RUNNER_ENV_PASSTHROUGH_ENV_VAR, which is defined below.)
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH",
        # Path (not a secret) to the launcher-refreshed front-door bearer, and
        # the only server it may be sent to.
        "OMNIGENT_PROXY_BEARER_FILE",
        "OMNIGENT_PROXY_BEARER_SERVER_URL",
        # The outer sandbox hint must survive both daemon and runner filtering.
        "OMNIGENT_HOST_SANDBOX_BACKEND",
        # linux_bwrap's relative-grant kill switch; the runner that resolves the
        # sandbox policy must see a host-set value.
        "OMNIGENT_BWRAP_SINGLE_GRANT_RESOLUTION_ENABLED",
        # The non-secret switch that gives sandboxed goose, qwen and kimi a private copy of
        # their CLI state. The runner that spawns those harnesses reads it, so it must
        # survive the host filter.
        "OMNIGENT_PRIVATE_HARNESS_HOME",
        # Deferred-wake actor switch: a host-set value must reach the runners that read it.
        "OMNIGENT_DEFERRED_WAKE_ACTOR",
        # The workspace git reads' no-fetch opt-out, read by spawned runners.
        "OMNIGENT_GIT_READS_ALLOW_FETCH",
        # The local-Ollama listener owner-check mode; the runner prewarms provider detection.
        "OMNIGENT_OLLAMA_LISTENER_CHECK",
        # Opt-in that puts Git's own message back into workspace git failure
        # details; the runner-side reads honor it too.
        "OMNIGENT_GIT_READS_VERBOSE_ERRORS",
        # Antigravity's hidepid refusal switch; the runner runs the agy
        # launch check, so a host-set value must reach it.
        "OMNIGENT_ANTIGRAVITY_REQUIRE_HIDEPID",
        # The opencode-native relay-only policy switch, a non-secret boolean. The
        # runner reads it at launch, so a host that set it must reach the runner or
        # the fallback bearer is still provisioned.
        "OMNIGENT_OPENCODE_POLICY_RELAY_ONLY",
        # Executable selection must survive CLI -> daemon -> runner. The
        # passthrough list is only applied at the second boundary.
        "OMNIGENT_CLAUDE_PATH",
        "OMNIGENT_CODEX_PATH",
        "OMNIGENT_GENIE_PATH",
        "OMNIGENT_PI_PATH",
        # Credential-env denylists must survive both daemon and runner hops.
        # This carries variable names only; their values still follow normal forwarding.
        "OMNIGENT_PI_ENV_UNSET",
        "OMNIGENT_ACP_ENV_UNSET",
        # Keep host and spawned-runner routing decisions aligned when the
        # host-slice-key kill switch is explicitly disabled.
        "OMNIGENT_HOST_SLICE_KEY_ENABLED",
        # Keep the native-terminal idle-poll backoff kill switch (a non-secret
        # boolean) readable by spawned runners, where the watcher reads it.
        "OMNIGENT_TERMINAL_IDLE_POLL_BACKOFF",
        # Non-secret switches for runner downloads, read by the runner: "0"
        # turns off the policy mask check, "1" restores path-based opens.
        "OMNIGENT_DOWNLOAD_MASK_CHECK",
        "OMNIGENT_DOWNLOAD_PATH_OPEN",
        # Non-secret boolean kill switch read by the runner's sys_terminal tools,
        # so it must survive both hops.
        "OMNIGENT_SYS_TERMINAL_ALLOW_RUNNER_TERMINALS",
        # Kill switch for the uncontained Git read hardening; spawned runners and their
        # helpers read it, so a host-set value must reach them.
        "OMNIGENT_UNCONTAINED_GIT_READ_HARDENING",
        # Loopback DevTools address (not a secret) of the Chrome the Chrome
        # browser tab shows; runners need it to attach.
        "OMNIGENT_CHROME_BROWSER_CDP_URL",
        # Path of the host-owned Chrome's state file, where runners record
        # which session owns which tab.
        "OMNIGENT_CHROME_BROWSER_STATE_FILE",
        # "1" when the host holds its Chrome's loopback grant, so runners give none.
        "OMNIGENT_CHROME_BROWSER_LOOPBACK_HELD",
        # Which pages mean the Chrome profile needs a managed sign-in (JSON, no
        # secrets); a self-hosted fallback when the server sends no setting.
        "OMNIGENT_CHROME_BROWSER_PROFILE_SETUP",
    }
    # Windows system / profile constants (SYSTEMROOT is mandatory for Winsock,
    # USERPROFILE for Path.home(), etc.); a no-op on POSIX. See _platform.
    | set(WINDOWS_ENV_PASSTHROUGH)
)
# Allowed by prefix: locale family (``LC_*``), MLflow, and OpenTelemetry config —
# both the standard ``OTEL_*`` vars and Omnigent's ``OMNIGENT_OTEL_*`` knobs
# (capture-content, FastAPI toggle) so they reach the runner/harness too.
# No ``CLOUDSDK_`` prefix on purpose: it would also pass gcloud's
# ``CLOUDSDK_AUTH_*`` bearer/refresh tokens; the two config selectors are
# allowlisted by exact name above instead.
_RUNNER_ENV_ALLOWLIST_PREFIXES: tuple[str, ...] = ("LC_", "MLFLOW_", "OTEL_", "OMNIGENT_OTEL_")

# Harness credential / endpoint env vars forwarded host→runner when
# present. These are the names the harnesses themselves resolve —
# ANTHROPIC_* for claude-sdk / pi (claude-code also honors
# ANTHROPIC_AUTH_TOKEN + ANTHROPIC_BASE_URL for gateways, and
# ANTHROPIC_MODEL to pin a gateway-served model (must travel with the
# key/endpoint, else native Claude launches with a default the gateway
# rejects), AWS_BEARER_TOKEN_BEDROCK + ANTHROPIC_BEDROCK_BASE_URL for Bedrock mode,
# and CLAUDE_CODE_OAUTH_TOKEN for `claude setup-token` subscription auth),
# OPENAI_* for codex / openai-agents (CODEX_ACCESS_TOKEN is the codex
# CLI's headless ChatGPT-workspace credential, minted in the ChatGPT
# admin console — Business/Enterprise plans), GEMINI_API_KEY for the
# gemini family. GIT_TOKEN / GIT_USERNAME feed the sandbox host
# image's git credential helper (deploy/docker/Dockerfile `host`
# target) so the agent's own fetch/push against a private repository
# authenticates, not just the launch-time clone. Unlike the rest of
# the host's environment, these are credentials the host owner sets
# PRECISELY so their runners can use them (on a laptop: exported keys;
# on a server-managed sandbox: the deployment's injected provider
# secrets) — forwarding them is the intent, not a leak. Vars absent
# from the host env are simply not set.
_BASE_HARNESS_CREDENTIAL_ENV_VARS: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "AWS_BEARER_TOKEN_BEDROCK",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CODEX_ACCESS_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "GEMINI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GIT_TOKEN",
        "GIT_USERNAME",
    }
)
HARNESS_CREDENTIAL_ENV_VARS: frozenset[str] = frozenset(
    name
    for canonical in _BASE_HARNESS_CREDENTIAL_ENV_VARS
    for name in env_names_with_omnigent_prefix(canonical)
)

# Comma-separated EXTRA env var names to forward host→runner, beyond
# HARNESS_CREDENTIAL_ENV_VARS — for provider wiring the defaults don't
# cover (custom gateway vars, `providers:`-config `env:` refs, exotic
# SDK knobs). Operator-controlled: the host owner names exactly what
# their runners need; everything unnamed stays behind the allowlist.
RUNNER_ENV_PASSTHROUGH_ENV_VAR: str = "OMNIGENT_RUNNER_ENV_PASSTHROUGH"

# HTTP statuses on the WebSocket upgrade that are worth retrying. Everything
# else in the 4xx range is a permanent client error (auth, authorization,
# wrong/old server) where reconnecting can never succeed — those fail loud.
# 408 (Request Timeout) and 429 (Too Many Requests) are transient by HTTP
# semantics, so they stay in the reconnect path.
_RETRYABLE_UPGRADE_STATUSES: frozenset[int] = frozenset({408, 429})

# Consecutive login-page redirects tolerated on a host that has NEVER
# completed a WS upgrade in this process. A single redirect can be a server
# mid-restart (the Apps OAuth proxy answers before the app is ready),
# so a couple of retries rule out a blip; past that, a host with
# no prior successful upgrade is almost certainly unauthenticated and must
# fail loud instead of looping silently forever. A host that
# HAS connected keeps retrying indefinitely, so a deploy restart never
# kills a live host with running sessions.
_LOGIN_REDIRECT_FATAL_ATTEMPTS = 3

# Max chars of a rejected-upgrade response body surfaced in the operator-facing
# error. The server's own refusals (_refuse_upgrade) are short plain text, but
# an edge/proxy can answer with a multi-KB HTML error page; cap it so a legit
# refusal reason stays readable and a stray HTML blob can't flood the terminal.
_UPGRADE_BODY_MAX_CHARS = 300


async def _close_working_copy_snapshots() -> None:
    """Remove this host's working-copy stores; a failure is logged, never ends shutdown."""
    try:
        # Imported here too, so even a failed import can't end shutdown early.
        from omnigent.host.workspace_git import snapshots

        await snapshots.close()
    except Exception:
        _logger.warning("Couldn't remove the working-copy snapshot stores", exc_info=True)


def _log_capability_discovery_failure(task: asyncio.Task[None]) -> None:
    """Log an unexpected startup discovery error; the next connection retries it."""
    if not task.cancelled() and (error := task.exception()) is not None:
        _logger.error("Host startup capability discovery failed", exc_info=error)


def _log_deferred_warmup_failure(task: asyncio.Task[None]) -> None:
    """Log an unexpected warm-up error; the host serves without the warm-up."""
    if not task.cancelled() and (error := task.exception()) is not None:
        _logger.error("Host startup warm-up failed", exc_info=error)


def _import_model_probe_modules() -> None:
    """Load the modules the model-options probes import on first use."""
    importlib.import_module("omnigent.harnesses.codex_native.app_server")
    importlib.import_module("omnigent.harnesses.claude_native.main")


class HostConnectError(Exception):
    """A non-retryable failure while opening the host tunnel.

    Raised when connection setup or the server reports a failure that
    reconnecting cannot fix — the Databricks Apps proxy bounced the connection to
    a login page (wrong/absent workspace credentials), the server
    returned a permanent ``4xx`` (unauthenticated, unauthorized, or a
    build that predates the host API), or a loopback server refused a
    sustained streak of connects (nothing listens — the local server is
    gone). The reconnect loop re-raises this instead of backing off, so
    ``omnigent host`` exits with an actionable message rather than
    looping silently forever.

    The message is the full, user-facing explanation including the
    suggested fix; it is printed verbatim by :func:`run_host_process`.
    """


def _build_runner_env(
    base_env: Mapping[str, str],
    *,
    server_url: str,
    runner_id: str,
    binding_token: str,
    workspace: str,
    parent_pid: int,
    initial_auth_token: str | None = None,
    host_id: str | None = None,
    harness: str | None = None,
    mcp_disabled_servers_active_harnesses: list[str] | None = None,
    interactive_shells: list[str] | None = None,
    host_owns_global_cleanup: bool = False,
    harness_tmp_parent: Path | None = None,
    inference_config: dict[str, object] | None = None,
    session_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """
    Build the environment for a spawned runner subprocess.

    Inherits only the allowlisted subset of *base_env* (see
    :data:`_RUNNER_ENV_ALLOWLIST`) so the host owner's secrets don't leak
    into runners, then layers on the runner wiring vars.

    Harness credentials are the deliberate exception to the allowlist:
    the names in :data:`HARNESS_CREDENTIAL_ENV_VARS` (plus any extras
    the host owner lists in :data:`RUNNER_ENV_PASSTHROUGH_ENV_VAR`)
    forward when present, so runners can authenticate to LLM providers
    with the credentials the host owner provisioned for them.

    :param base_env: Host process environment to filter, e.g.
        ``os.environ``.
    :param server_url: Omnigent server URL the runner connects back to, e.g.
        ``"https://example.databricks.com"``.
    :param runner_id: Token-bound runner id, e.g. ``"runner_abc123"``.
    :param binding_token: One-time tunnel binding token.
    :param workspace: Absolute runner cwd on the host, e.g.
        ``"/Users/alice/proj"``.
    :param parent_pid: Host process pid, for orphan detection.
    :param initial_auth_token: Current host bearer for the runner's initial
        server connection. The runner consumes and removes it before spawning
        any children. ``None`` leaves the legacy auth path unchanged.
    :param harness: Canonical harness of the launching session, e.g.
        ``"claude-native"``; lets the runner start harness-specific prewarms
        at boot. ``None`` (unknown / older server) omits the stamp.
    :param host_owns_global_cleanup: Whether an active host janitor owns the
        machine-global cleanup that standalone runners perform synchronously.
    :param harness_tmp_parent: Absolute harness socket root shared with the
        host janitor. ``None`` preserves the standalone runner default.
    :param session_env: Variables the launching CLI forwarded for this
        session only. They bypass the allowlist but not the runner wiring.
    :returns: The runner subprocess environment.
    """
    extra_names = {
        name.strip()
        for name in base_env.get(RUNNER_ENV_PASSTHROUGH_ENV_VAR, "").split(",")
        if name.strip()
    }
    # Forward env vars that the providers config references via
    # ``api_key_ref: env:VAR`` or ``api_key: $VAR``. Without this, a user
    # who configures a gateway provider with a custom env var (e.g.
    # ``api_key_ref: env:MY_TOKEN``) would need to manually add it to
    # OMNIGENT_RUNNER_ENV_PASSTHROUGH — their credential resolves fine in
    # the CLI/daemon but silently drops before reaching the runner subprocess.
    from omnigent.errors import OmnigentError as _OmnigentError
    from omnigent.onboarding.provider_config import (
        load_config,
        provider_credential_env_vars,
    )

    try:
        config_env_vars = provider_credential_env_vars(load_config())
    except (OSError, _OmnigentError):
        config_env_vars = frozenset()
    if inference_config is not None:
        config_env_vars |= provider_credential_env_vars(
            inference_config, include_dollar_key_refs=True
        )
    forwarded = HARNESS_CREDENTIAL_ENV_VARS | extra_names | config_env_vars
    env = {
        key: value
        for key, value in base_env.items()
        if key in _RUNNER_ENV_ALLOWLIST
        or key.startswith(_RUNNER_ENV_ALLOWLIST_PREFIXES)
        or key in forwarded
    }
    # Runners start in the session workspace, so resolve a relative override here.
    if auth_status_file := env.get("OMNIGENT_MCP_AUTH_STATUS_FILE"):
        env["OMNIGENT_MCP_AUTH_STATUS_FILE"] = str(Path(auth_status_file).expanduser().absolute())
    if session_env:
        env.update(session_env)
        env[RUNNER_SESSION_ENV_NAMES_ENV_VAR] = ",".join(sorted(session_env))
    env["RUNNER_SERVER_URL"] = server_url
    env[RUNNER_ID_ENV_VAR] = runner_id
    env[RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR] = binding_token
    env[RUNNER_DELEGATED_AUTH_ENV_VAR] = "1"
    if initial_auth_token:
        env[RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR] = initial_auth_token
    env[RUNNER_WORKSPACE_ENV_VAR] = workspace
    env[RUNNER_PARENT_PID_ENV_VAR] = str(parent_pid)
    if host_owns_global_cleanup:
        env[RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR] = "1"
    if harness_tmp_parent is not None:
        env[HARNESS_TMP_PARENT_ENV_VAR] = str(absolute_harness_tmp_parent(harness_tmp_parent))
    # Bound glibc allocator RSS in the runner (no-op off Linux). Injected
    # explicitly because the allowlist above would otherwise drop an inherited
    # MALLOC_ARENA_MAX. setdefault so an operator override still wins.
    for key, value in _proc.malloc_tuning_env().items():
        env.setdefault(key, value)
    if host_id:
        # Tell the runner its host so its tunnel co-locates with the host's on
        # one replica (turn dispatch / terminal-attach for its sessions reach it
        # there). The runner forwards this to databricks_request_headers, which
        # emits the routing header only on a host-sharded deployment.
        env[RUNNER_SLICE_KEY_ENV_VAR] = host_id
    if harness:
        env[RUNNER_LAUNCH_HARNESS_ENV_VAR] = harness
    if mcp_disabled_servers_active_harnesses is not None:
        env[RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR] = json.dumps(
            mcp_disabled_servers_active_harnesses
        )
    if interactive_shells is not None:
        env[RUNNER_INTERACTIVE_SHELLS_ENV_VAR] = json.dumps(interactive_shells)
    return env


def _write_runner_inference_config(session_id: str, inference_config: dict[str, object]) -> Path:
    """Materialize an immutable inference revision without changing host settings."""
    import hashlib
    import tempfile

    from omnigent.process_logging import data_dir

    payload = json.dumps(inference_config, sort_keys=True, separators=(",", ":"))
    session_key = hashlib.sha256(session_id.encode()).hexdigest()
    revision = hashlib.sha256(payload.encode()).hexdigest()
    directory = data_dir() / "session-inference" / session_key
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{revision}.json"
    fd, temp_name = tempfile.mkstemp(prefix=".config-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        os.replace(temp_name, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temp_name)
    return path


def _paginate_list_dir(
    *,
    entries: list[HostListDirEntry],
    request_id: str,
    limit: int,
    after: str | None,
    before: str | None,
) -> HostListDirResultFrame:
    """
    Slice a sorted directory listing into a page.

    Cursors (``after`` / ``before``) reference an entry's ``path``.
    Forward pagination (``after``) returns up to ``limit`` entries
    strictly after the cursor; backward pagination (``before``)
    returns up to ``limit`` entries strictly before. Empty cursors
    return the first page. ``has_more`` is set when more entries
    remain in the pagination direction: forward of the page for
    ``after``, before the page for ``before``.

    :param entries: Full sorted list of directory entries.
    :param request_id: Request id to echo back on the result frame.
    :param limit: Max entries per page, e.g. ``20``. Capped at
        1000 by the route layer.
    :param after: Cursor for forward pagination. ``None`` → start
        at the first entry.
    :param before: Cursor for backward pagination. ``None`` → no
        upper bound.
    :returns: A list_dir result frame with the requested page.
    """
    # Identify the cut points by entry path so cursors survive
    # concurrent directory mutations between calls.
    start = 0
    end = len(entries)
    if after is not None:
        for idx, entry in enumerate(entries):
            if entry.path == after:
                start = idx + 1
                break
    if before is not None:
        for idx, entry in enumerate(entries):
            if entry.path == before:
                end = idx
                break
    if before is not None:
        page_start = max(start, end - limit)
        page = entries[page_start:end]
        has_more = page_start > start
    else:
        page = entries[start:end][:limit]
        has_more = end - start > limit
    return HostListDirResultFrame(
        request_id=request_id,
        status="ok",
        entries=page,
        has_more=has_more,
    )


@dataclass(frozen=True)
class ModelOptionsResult:
    """One resolved model listing: picker rows + the settable-but-unlisted ids.

    :param models: Verbatim catalog rows (id/model/displayName/isDefault…).
    :param routable_models: Ids a launch can pin that the picker does not
        list (older generations the endpoint still serves).
    """

    models: list[dict[str, object]]
    routable_models: list[str]


def _model_configuration_source_for_harness(harness: str) -> dict[str, str] | None:
    """Resolve the host's ambient model provider without exposing credentials."""
    from omnigent.models.model_catalog import model_configuration_source, resolve_model_provider
    from omnigent.spec.types import AgentSpec, ExecutorSpec

    spec = AgentSpec(
        spec_version=1,
        name="host-model-preview",
        executor=ExecutorSpec(type="omnigent", config={"harness": harness}),
    )
    provider = resolve_model_provider(spec, harness)
    return model_configuration_source(provider, harness=harness)


def _with_model_configuration_source(
    models: list[dict[str, object]], harness: str
) -> list[dict[str, object]]:
    source = _model_configuration_source_for_harness(harness)
    if source is None:
        return models
    return [{**model, "source": source} for model in models]


# Orders runner handles by launch; see _RunnerHandle.launch_order.
_RUNNER_LAUNCH_ORDER = itertools.count()


@dataclass
class _RunnerHandle:
    """A spawned runner subprocess and where its output lands.

    :param proc: The runner subprocess handle.
    :param log_path: File capturing the runner's stdout/stderr, e.g.
        ``Path("~/.omnigent/logs/runner/runner-ab12.log")``.
        Read back for diagnostics when the runner dies before
        connecting its tunnel.
    :param session_id: The session this runner was launched for, e.g.
        ``"conv_abc123"``. Lets a relaunch tear down the session's
        previous runner (the server rotates the binding token per
        attempt, so the runner id alone can't identify a predecessor).
        ``None`` for frames from servers that predate ``session_id``.
    :param connect_marker: First-connect marker watched by the host;
        ``None`` disables the watchdog.
    :param stop_requested: Suppress diagnostics for intentional stops
        or superseded launches, even after the exit watcher pops them.
    :param create_time: Process start time recorded while the runner was
        alive, used to reject a reused PID before signalling a forked runner.
    :param launch_order: Increases with each handle, so the latest launch for
        a session can be told from an older runner that still names it.
    """

    proc: subprocess.Popen[bytes] | ZygoteRunnerProc
    log_path: Path
    session_id: str | None = None
    connect_marker: Path | None = None
    stop_requested: bool = False
    stop_in_progress: bool = False
    stop_evidence: bool = False
    exit_observed_during_stop: bool = False
    create_time: float | None = None
    launch_order: int = dataclass_field(default_factory=lambda: next(_RUNNER_LAUNCH_ORDER))


@dataclass(frozen=True)
class _HostFrameFailureContext:
    """Safe metadata retained when a host-frame task fails."""

    frame_kind: str | None = None
    request_id: str | None = None
    session_id: str | None = None
    runner_id: str | None = None


@dataclass
class _ActiveHarnessLogin:
    """One Codex device login owned by the live host tunnel."""

    login_id: str
    session: CodexLoginSession
    task: asyncio.Task[object]
    vendor_login_id: str | None = None
    cancel_requested: asyncio.Event = dataclass_field(default_factory=asyncio.Event)
    teardown_complete: asyncio.Event = dataclass_field(default_factory=asyncio.Event)


def _host_frame_failure_context(raw: str) -> _HostFrameFailureContext:
    """Decode only correlation metadata for a failure diagnostic.

    This failure-only pass returns no metadata for malformed or partially
    decoded frames, rather than trusting fields from an invalid payload.
    """
    try:
        frame: HostFrame = decode_host_frame(raw)
        payload = json.loads(raw)
        frame_kind = payload.get("kind") if isinstance(payload, dict) else None
        if not isinstance(frame_kind, str):
            frame_kind = type(frame).__name__
    except Exception:  # noqa: BLE001 — failure logging must never fail again
        return _HostFrameFailureContext()

    def _text_field(name: str) -> str | None:
        value = getattr(frame, name, None)
        return value if isinstance(value, str) and value else None

    return _HostFrameFailureContext(
        frame_kind=frame_kind,
        request_id=_text_field("request_id"),
        session_id=_text_field("session_id"),
        runner_id=_text_field("runner_id"),
    )


def _session_read_failure(exc: BaseException) -> str:
    """The :class:`SessionReadFailure` for an exception reading one transcript."""
    # Decode and JSON errors are ValueErrors, so they're checked first.
    if isinstance(exc, UnicodeDecodeError):
        return SessionReadFailure.INVALID_ENCODING
    if isinstance(exc, json.JSONDecodeError):
        return SessionReadFailure.MALFORMED_RECORD
    if isinstance(exc, FileNotFoundError):
        return SessionReadFailure.FILE_MISSING
    if isinstance(exc, PermissionError):
        return SessionReadFailure.PERMISSION_DENIED
    if isinstance(exc, OSError):
        return SessionReadFailure.READ_ERROR
    return SessionReadFailure.UNSUPPORTED_FORMAT


def _unreadable_session_failure(exc: BaseException) -> dict[str, object]:
    """The failure entry for a session the host could not read.

    A missing SQLite module gets its own code (and the fix) so the server can say what
    to do. Anything else sends only a :class:`SessionReadFailure` and its fixed reason,
    since the exception text may hold local paths.
    """
    if isinstance(exc, ImportError) and mentions_missing_sqlite(str(exc)):
        return {
            "reason": MISSING_SQLITE_MESSAGE,
            "code": ImportErrorCode.HOST_PYTHON_MISSING_SQLITE,
        }
    read_failure = _session_read_failure(exc)
    return {"reason": SESSION_READ_FAILURE_REASONS[read_failure], "read_failure": read_failure}


class HostRetryableConnectionError(Exception):
    """Server-reported channel failure that should use reconnect backoff."""


# How long the Settings switch waits for Chrome's first launch; within the server's 30 s.
_CHROME_BROWSER_FIRST_LAUNCH_S = 15.0
_CHROME_BROWSER_EXTERNAL = (
    "This host uses the Chrome that OMNIGENT_CHROME_BROWSER_CDP_URL names, so it doesn't "
    "start its own."
)


class HostProcess:
    """Manages the host daemon lifecycle.

    Connects to the server, handles launch/stop commands, and
    tracks spawned runner subprocesses.

    :param identity: Host identity (id + name) from ``config.yaml``.
    :param server_url: Omnigent server URL, e.g.
        ``"https://omnigent-app.databricksapps.com"``.
    """

    def __init__(
        self,
        identity: HostIdentity,
        server_url: str,
        lifecycle_lock: DaemonLifecycleLock | None = None,
        interactive_shells: list[str] | None = None,
        host_extension: HostExtension | None = None,
        server_still_ours: Callable[[], bool] | None = None,
        chrome_browser: ChromeBrowserHost | None = None,
        chrome_browser_requested: bool = False,
        config_path: Path | None = None,
        zygote: ZygoteManager | None = None,
        credential_setup: threading.Event | None = None,
    ) -> None:
        """Initialize the host process.

        :param identity: Host identity from ``config.yaml``.
        :param server_url: Server URL to connect to.
        :param lifecycle_lock: Optional guard binding this daemon's lifetime
            to its registry record. When present, the daemon holds the lock
            and self-terminates once the record is deleted or reassigned.
        :param interactive_shells: Optional shell inventory override for tests.
            By default the host discovers its installed shells once at startup.
        :param host_extension: Optional host-local background service.
        :param server_still_ours: For a local-mode host, reports whether the
            local server it started is still the one on ``server_url``; while
            it is ``False`` each attempt is treated as refused instead of dialing.
        :param chrome_browser: The Chrome this host owns for the Chrome browser
            tab, or ``None`` when host-owned Chrome is off.
        :param chrome_browser_requested: Whether ``--chrome-browser`` was passed.
        :param config_path: The host's ``config.yaml``, where Settings turns
            host-owned Chrome on or off; the global config when ``None``.
        :param zygote: A runner zygote the caller already began starting (see
            :func:`claim_prestarted_runner_zygote`); the host builds its own when ``None``.
        :param credential_setup: Set once the owner's credentials are applied (see
            :func:`_begin_owner_credential_setup`); ``None`` when nothing is pending.
        """
        self._credential_setup = credential_setup
        self._first_runner_head_start_given = False
        self._dial_gate_passed = False
        self._credential_setup_wait: asyncio.Future[bool] | None = None
        self._chrome_browser: ChromeBrowserHost | None = None
        self._chrome_profile_setup: ChromeProfileSetup | None = None
        self._chrome_sign_in_copier: SignInCopier | None = None
        if chrome_browser is not None:
            self._attach_chrome_browser(chrome_browser)
        self._chrome_browser_requested = chrome_browser_requested
        self._config_path = config_path
        # One switch at a time, so Chrome's state and config.yaml always agree.
        self._chrome_browser_switch_lock = asyncio.Lock()
        self._identity = identity
        self._host_extension = host_extension
        self._host_extension_start_task: asyncio.Task[None] | None = None
        self._host_extension_stop_task: asyncio.Task[None] | None = None
        self._host_extension_cleanup_task: asyncio.Task[None] | None = None
        self._host_extension_stop_called = False
        self._host_extension_stop_timed_out = False
        from omnigent.runner import pull_request_metadata

        # Every pull request metadata stamp names the host that read it. Whether this gh can
        # name a saved account's token is checked once, on a thread of its own.
        pull_request_metadata.set_host_id(identity.host_id)
        pull_request_metadata.start_capability_check()
        self._server_url = server_url.rstrip("/")
        self._server_still_ours = server_still_ours
        # One reader per workspace, so its registry keeps state between
        # requests (the changed-files snapshot search reuses for untracked
        # files). Each entry remembers the repository root it was built for.
        self._fs_readers: OrderedDict[str, tuple[Path | None, WorkspaceReader]] = OrderedDict()
        self._fs_readers_lock = threading.Lock()
        self._interactive_shells = normalize_interactive_shells(
            interactive_shells
            if interactive_shells is not None
            else installed_interactive_shells()
        )
        if not self._interactive_shells:
            self._interactive_shells = ["bash"]
        self._harness_tmp_parent = resolve_harness_tmp_parent()
        self._runners: dict[str, _RunnerHandle] = {}
        self._session_stops = SessionStopTracking()
        self._disk_paths: set[Path] = set()
        # The server's Chrome browser profile setup (JSON) for this connection;
        # it replaces the host's own values for new runners.
        self._chrome_profile_setup_json: str | None = None
        # The host's own setting, saved from Settings; it beats the host's environment.
        from omnigent.config import global_config_path
        from omnigent.host.chrome_browser_host import saved_profile_setup

        self._saved_chrome_profile_setup = saved_profile_setup(global_config_path())
        # One rewrite of config.yaml's host: section at a time; both Chrome settings live there.
        self._host_config_save_lock = asyncio.Lock()
        from omnigent.onboarding.provider_config import load_config

        config = load_config()
        host_config = config.get("host", {})
        self._workspace_file_mentions: dict[str, bool] = {}
        if config.get("acp"):
            try:
                from omnigent.onboarding.acp_auth import acp_file_mentions_map

                self._workspace_file_mentions = acp_file_mentions_map(config)
            except Exception:
                _logger.debug("ACP file mention metadata unavailable", exc_info=True)
        self._recover_interrupted_sessions = (
            isinstance(host_config, dict)
            and host_config.get("recover_interrupted_sessions") is True
        )
        from omnigent.host.skills import HostSkillDiscovery

        self._skill_discovery = HostSkillDiscovery(self._fetch_skill_bundle)
        from omnigent.host.mcp_inventory import HostMcpInventory

        self._mcp_inventory = HostMcpInventory()
        # Built on first use: its imports are not needed to reach the server.
        self._mcp_tools: HostMcpTools | None = None
        # Retain the host's refreshable auth context after the first tunnel
        # handshake so runner launches can reuse its warm bearer. Failed or
        # unavailable resolution is not latched, allowing a later reconnect
        # to retry credential discovery.
        self._auth_token_factory: Callable[[], str | None] | None = None
        self._auth_token_factory_resolved = False
        self._credential_check_running = False
        # A tunnel the server no longer authenticates; launches on it are refused.
        self._credentials_rejected_ws: websockets.asyncio.client.ClientConnection | None = None
        # This host's owning user, resolved once after the first accepted tunnel
        # upgrade (GET /v1/me). Injected into every runner it spawns and published
        # to OMNIGENT_USER_ID so host/runner debug-log rows carry it. None until
        # resolved, or on a single-user server / managed host where it is absent.
        self._owner_user_id: str | None = None
        # Background owner lookup; a launch waits for it so its runner is attributed.
        self._owner_lookup_task: asyncio.Task[None] | None = None
        # The fronting Databricks workspace id for this server, published to
        # DATABRICKS_WORKSPACE_ID for the host's own debug-log rows and injected
        # into every runner this host spawns; None on a non-Databricks server.
        # run_host_process already resolved it, so this is a cache hit there.
        self._origin_workspace_id: str | None = publish_origin_identity(self._server_url)
        # Set on the first accepted WS upgrade. Distinguishes a host that
        # never authenticated (login redirects / 401 / 403 turn fatal) from a
        # live host hit by a transient failure — a server restart or a dropped
        # VPN whose proxy answers 401/403 before the request reaches the
        # server — where the same failures retry forever instead of killing a
        # host with running sessions.
        self._ever_connected = False
        # Capability discovery belongs to daemon initialization, not the
        # connection handshake. Reconnects reuse this snapshot while the live
        # refresh task keeps it current.
        self._configured_harnesses: dict[str, HarnessAvailability] | None = None
        # Capabilities the connected server advertised on its upgrade response.
        self._server_capabilities: frozenset[str] = frozenset()
        self._harness_accounts: HarnessAccounts | None = None
        self._gateway_inference: dict[str, bool] | None = None
        self._capabilities_initialized = False
        # Invalidates deferred probe results when an install or credential
        # write has already produced a fresher snapshot. Capability state is
        # mutated only on the event loop, so no cross-thread lock is needed.
        self._capability_generation = 0
        # Account probes have their own generation so metadata refreshes neither
        # discard readiness nor overwrite a newer login/logout result.
        self._account_generation = 0
        self._active_harness_logins: dict[str, _ActiveHarnessLogin] = {}
        # Consecutive login-page redirects; reset by a successful upgrade.
        self._login_redirect_streak = 0
        # 401/403 refusals: bounds a fresh host's refresh retries (any other error starts
        # it over) and paces a connected host's backoff (only a successful upgrade does).
        self._auth_retry_streak = 0
        # Consecutive connection-refused connect failures; reset by an accepted
        # upgrade or any non-refused error. Fatal past a bounded streak only
        # when the server URL is loopback (the local server is gone).
        self._refused_streak = 0
        # When the current run of refused connections began; None outside one.
        self._refused_since: float | None = None
        # Consecutive post-connect 404s (a proxy answering for a restarting
        # backend); reset by an accepted upgrade or any non-404 error. Never
        # fatal — bounds only how loudly the retry loop escalates.
        self._transient_404_streak = 0
        # Consecutive connections that were accepted but died without a single
        # inbound frame; reset by any received frame or a rejected upgrade.
        # Past a bound the reconnect loop escalates instead of fast-recycling.
        self._recycle_streak = 0
        self._silent_connect_streak = 0
        # The next handshake's open timeout: tolerant until the first accepted
        # upgrade, short after it, doubled by each handshake timeout.
        self._open_timeout_s = _INITIAL_CONNECT_OPEN_TIMEOUT_S
        # Per-connection markers feeding the silent-connect streak.
        self._conn_upgrade_accepted = False
        self._conn_frame_received = False
        # Live tunnel connection, set by _serve_frames for the watcher
        # tasks (which outlive any single connection) to report on.
        self._ws: websockets.asyncio.client.ClientConnection | None = None
        self._tunnel_diagnostics: (
            tuple[websockets.asyncio.client.ClientConnection, TunnelDiagnostics] | None
        ) = None
        # runner_id → exit report for exits that could not be sent
        # (tunnel down at the time). Flushed after the next hello.
        self._unreported_exits: dict[str, HostRunnerExitedFrame] = {}
        # Strong refs to per-runner watcher tasks; asyncio only keeps
        # weak refs, so an unreferenced task can be GC'd mid-flight.
        self._watcher_tasks: set[asyncio.Task[None]] = set()
        # Strong refs to detached runner stops (supersede / abandoned spawn),
        # for the same GC reason.
        self._runner_stop_tasks: set[asyncio.Task[None]] = set()
        self._pending_runner_stops: dict[str, set[asyncio.Future[None]]] = {}
        # Strong ref to the orphan-reaper task (see :meth:`_orphan_reaper_loop`).
        self._reaper_task: asyncio.Task[None] | None = None
        # Host-owned machine-global cleanup. Runner exits trigger background
        # passes; runner startup never waits for them.
        self._maintenance_janitor: HostMaintenanceJanitor | None = None
        # Number of host-owned ``subprocess`` operations (e.g. the git worktree
        # commands in :mod:`omnigent.host.git_worktree`) currently in flight.
        # The orphan reaper skips its sweep while this is >0 so it never
        # ``wait()``s a child that ``subprocess.run`` is about to reap itself —
        # stealing it would corrupt that command's returncode to 0 (#1782).
        # Mutated only on the event loop by the guard helpers below, so a plain
        # counter is sufficient.
        self._owned_subprocess_ops = 0
        # Keep cancellation-shielded worker tasks alive until they release the
        # orphan-reaper guard after their subprocesses have actually finished.
        self._host_subprocess_tasks: set[asyncio.Task[object]] = set()
        # Copy-on-write runner forkserver, on by default; set
        # OMNIGENT_RUNNER_ZYGOTE=0 (or false/no/off) to opt out onto the direct
        # Popen path. POSIX-only (needs os.fork + AF_UNIX fd-passing); the host
        # daemon runs on the user's own machine, most often macOS, so gating on
        # IS_POSIX rather than IS_LINUX lets those users share the ~120MB import
        # floor too. Instantiated cheaply here (no process yet — start() spawns
        # it, idempotent under its own lock). On any failure ``_zygote_disabled``
        # latches so future launches take the direct Popen path, while
        # ``_zygote`` is retained so a still-running zygote is reaped on daemon
        # shutdown. The zygote is an optimization, never required.
        self._zygote_enabled = runner_zygote_enabled()
        self._zygote: ZygoteManager | None = zygote if self._zygote_enabled else None
        if self._zygote is None and self._zygote_enabled:
            self._zygote = ZygoteManager()
        self._zygote_disabled = False
        # Warms the zygote at daemon start so the first launch doesn't pay
        # its one-time import; see run().
        self._zygote_prestart_task: asyncio.Task[ZygoteManager | None] | None = None
        # Warms the store-backed native model catalogs for this daemon's
        # lifetime. A tunnel reconnect retains successful or in-flight work;
        # a completed failed attempt may be retried.
        self._model_options_prewarm_task: asyncio.Task[bool] | None = None
        # One ``cursor-agent models`` run serves every picker open at once, and a
        # good listing is reused briefly; failures are never kept.
        self._cursor_model_catalog_task: asyncio.Task[list[CursorModelOption]] | None = None
        self._cursor_model_catalog: tuple[float, list[CursorModelOption]] | None = None
        # Discovery belongs to the daemon so connection retries share one
        # in-flight probe and registration waits for bounded discovery.
        self._capability_init_task: asyncio.Task[None] | None = None
        # Inbound frames are handled on their own tasks (see
        # _start_frame_task) so one slow handler — a model-options CLI exec,
        # an npm install — can't head-of-line block a launch or a stat behind
        # it. Launch/stop keep their arrival order relative to each other via
        # this lock: a session DELETE racing a slow create must not have its
        # stop overtake the launch it targets.
        self._runner_lifecycle_lock = asyncio.Lock()
        # Status queries wait for this runner's queued launch before deciding
        # that an unregistered runner is unknown.
        self._pending_runner_launches: dict[str, set[asyncio.Future[None]]] = {}
        # Launch request ids whose runner process has been spawned; a handler
        # fault after that point is not reported as a failed launch.
        self._spawned_launch_requests: set[str] = set()
        # Strong refs to in-flight frame tasks (create_task results are
        # otherwise GC-able); each discards itself on completion.
        self._frame_tasks: set[asyncio.Task[None]] = set()
        # In-flight import handlers by request id, so a server cancel frame can stop the
        # one it names, and the heartbeat task of each import still sending progress.
        self._import_tasks: dict[str, asyncio.Task[object]] = {}
        self._import_heartbeats: dict[str, asyncio.Task[None]] = {}
        # Workspace calls in progress, by tunnel connection and request id, so the server can
        # stop a streaming read whose caller left.
        self._workspace_calls: dict[tuple[int, str], tuple[str, asyncio.Task[object]]] = {}
        # Background watcher that force-drops a stale tunnel on wake from system
        # suspend (laptop sleep) so the reconnect loop reattaches at once
        # instead of waiting out the ~90s keepalive timeout. See run() /
        # _on_resume_from_suspend.
        self._suspend_task: asyncio.Task[None] | None = None
        # The owner-only workspace API socket, when workspace_direct_access is on.
        self._workspace_socket: WorkspaceSocket | None = None
        # The socket the hello names; served by _workspace_socket once it starts.
        self._workspace_binding: WorkspaceSocketBinding | None = None
        self._workspace_socket_task: asyncio.Task[None] | None = None
        # Set once the first registration is sent or the first dial fails.
        self._first_dial_settled = asyncio.Event()
        self._hello_sent = False
        self._deferred_warmup_task: asyncio.Task[None] | None = None
        # Set by _on_resume_from_suspend when it aborts a live tunnel after a
        # detected resume; read+cleared in run()'s reconnect handler to force a
        # prompt reconnect (skip the backoff).
        self._woke_from_suspend = False
        # Lifecycle guard: hold the target's flock and watch its registry
        # record. When the record is deleted/reassigned the monitor sets
        # _lifecycle_lost and aborts the live tunnel so run() breaks out of its
        # serve and tears down cleanly instead of lingering as a stale daemon.
        self._lifecycle_lock = lifecycle_lock
        self._lifecycle_task: asyncio.Task[None] | None = None
        self._lifecycle_lost = asyncio.Event()

    async def _start_host_extension(self) -> None:
        extension = self._host_extension
        if extension is None:
            return
        task = asyncio.create_task(extension.start(), name="host-extension-start")
        self._host_extension_start_task = task
        try:
            done, _ = await asyncio.wait({task}, timeout=_HOST_EXTENSION_START_TIMEOUT_S)
        except asyncio.CancelledError:
            task.add_done_callback(self._finish_host_extension_start)
            task.cancel()
            raise
        if not done:
            _logger.warning(
                "Optional host extension start exceeded %.1fs; continuing host connection",
                _HOST_EXTENSION_START_TIMEOUT_S,
            )
            task.add_done_callback(self._finish_host_extension_start)
            task.cancel()
            return
        self._host_extension_start_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            _logger.warning("Optional host extension cancelled its own start")
            self._schedule_host_extension_cleanup()
        except Exception:
            _logger.exception("Optional host extension could not start")
            self._schedule_host_extension_cleanup()

    def _schedule_host_extension_cleanup(self) -> None:
        if self._host_extension is None or self._host_extension_cleanup_task is not None:
            return
        cleanup = asyncio.create_task(self._stop_host_extension(), name="host-extension-cleanup")
        self._host_extension_cleanup_task = cleanup
        cleanup.add_done_callback(self._finish_host_extension_cleanup)

    def _finish_host_extension_start(self, task: asyncio.Task[None]) -> None:
        """Clean up a start that finished after its caller stopped waiting."""
        if self._host_extension_start_task is not task:
            return
        self._host_extension_start_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            _logger.exception("Optional host extension failed after start timeout")
        if self._host_extension is None:
            return
        if not self._host_extension_stop_called:
            self._schedule_host_extension_cleanup()
        elif self._host_extension_stop_task is None:
            self._host_extension = None

    def _finish_host_extension_cleanup(self, task: asyncio.Task[None]) -> None:
        if self._host_extension_cleanup_task is task:
            self._host_extension_cleanup_task = None
        if not task.cancelled():
            try:
                task.result()
            except Exception:
                _logger.exception("Optional host extension cleanup failed")

    def _finish_host_extension_stop(self, task: asyncio.Task[None]) -> None:
        if self._host_extension_stop_task is not task:
            return
        self._host_extension_stop_task = None
        try:
            task.result()
        except asyncio.CancelledError:
            pass
        except Exception:
            _logger.exception("Optional host extension could not stop cleanly")
        finally:
            # A timed-out start may still be running. Keep its PID ownership
            # until that task actually settles, even after stop() completes.
            if self._host_extension_start_task is None:
                self._host_extension = None

    async def _stop_host_extension(self) -> None:
        extension = self._host_extension
        if extension is None:
            return
        start_task = self._host_extension_start_task
        if start_task is not None and not start_task.done():
            start_task.cancel()
        if not self._host_extension_stop_called:
            self._host_extension_stop_called = True
            task = asyncio.create_task(extension.stop(), name="host-extension-stop")
            self._host_extension_stop_task = task
            task.add_done_callback(self._finish_host_extension_stop)
        else:
            task = self._host_extension_stop_task
            if task is None or self._host_extension_stop_timed_out:
                return
        done, _ = await asyncio.wait({task}, timeout=_HOST_EXTENSION_STOP_TIMEOUT_S)
        if not done:
            self._host_extension_stop_timed_out = True
            _logger.warning(
                "Optional host extension stop exceeded %.1fs; continuing host shutdown",
                _HOST_EXTENSION_STOP_TIMEOUT_S,
            )
            task.cancel()
        else:
            self._finish_host_extension_stop(task)

    def _tracked_runner_pids(self) -> set[int]:
        """Return child PIDs whose exit status still belongs to a process handle.

        Poll direct children through their Popen so their status survives even
        without a running watcher. Keep the runner records until the watcher
        handles the exit; removing them here would suppress crash reporting.
        """
        pids: set[int] = set()
        for handle in self._runners.values():
            proc = handle.proc
            # Forked-runner polling can block on zygote IPC. An unresponsive
            # owner protects only its own PID, not the rest of the sweep.
            code = proc.returncode if isinstance(proc, ZygoteRunnerProc) else proc.poll()
            if code is None:
                pids.add(proc.pid)
        zygote_pid = self._zygote.unreaped_pid if self._zygote is not None else None
        if zygote_pid is not None:
            pids.add(zygote_pid)
        if self._host_extension is not None:
            pids.update(self._host_extension.owned_pids)
        # asyncio collects the host-owned Chrome's exit; the supervisor reads its code.
        chrome_pid = self._chrome_browser.child_pid if self._chrome_browser is not None else None
        if chrome_pid is not None:
            pids.add(chrome_pid)
        # Likewise the visible setup Chrome; setup waits on its exit.
        setup = self._chrome_profile_setup
        if setup is not None and (setup_pid := setup.child_pid) is not None:
            pids.add(setup_pid)
        pids.update(
            pid
            for active in self._active_harness_logins.values()
            if (pid := active.session.pid) is not None
        )
        return pids

    def signal_runners_finish_work(self, kill: Callable[[int, int], None] = os.kill) -> None:
        """Tell live runners to finish in-flight work once this host exits.

        Runs on the hangup signal-exit thread, so it only reads process state
        and sends signals; the zygote is not a runner and is never signalled.
        A direct child is filtered by a non-blocking poll(), which keeps its
        PID reserved while the host remains its parent. A zygote-forked runner,
        which the host does not reap, is validated against the start identity
        recorded at launch so a reused PID is never signalled.

        :param kill: Signal sender, defaults to :func:`os.kill`; injectable for tests.
        """
        if RUNNER_FINISH_WORK_SIGNAL is None:
            return
        zygote_pid = self._zygote.unreaped_pid if self._zygote is not None else None
        for handle in list(self._runners.values()):
            proc = handle.proc
            pid = proc.pid
            code = proc.returncode if isinstance(proc, ZygoteRunnerProc) else proc.poll()
            if code is not None or pid == zygote_pid:
                continue
            if isinstance(proc, ZygoteRunnerProc) and (
                handle.create_time is None or _proc.process_create_time(pid) != handle.create_time
            ):
                continue
            with contextlib.suppress(OSError):
                kill(pid, RUNNER_FINISH_WORK_SIGNAL)

    @staticmethod
    def _orphan_child_pids() -> list[int]:
        """Snapshot direct children without consuming any exit status."""
        try:
            return _proc.direct_child_pids()
        except psutil.Error:
            _logger.debug("Could not enumerate host children", exc_info=True)
            return []

    async def _orphan_reaper_loop(self) -> None:
        """Collect exited descendants adopted by this host until shutdown."""
        while True:
            try:
                await asyncio.sleep(_ORPHAN_REAP_INTERVAL_S)
                if self._owned_subprocess_ops or not IS_POSIX:
                    continue
                # Process discovery may scan a large process table. Only the
                # nonblocking, ownership-aware waits run on the event loop.
                child_pids = await asyncio.to_thread(self._orphan_child_pids)
                self._reap_orphans_once(child_pids)
            except asyncio.CancelledError:
                raise
            except Exception:  # a reaper must never die on a stray error
                _logger.debug("orphan reaper sweep failed", exc_info=True)

    def _reap_orphans_once(self, child_pids: Iterable[int] | None = None) -> int:
        """Reap each unowned child independently, preserving owned exit status.

        Targeted waits let a stalled owner coexist with orphan cleanup. A
        completed process handle no longer reserves its reusable PID, but its
        runner record remains available to the watcher for crash reporting.

        :param child_pids: Optional direct-child snapshot collected off-loop.
        :returns: Count of orphan (non-runner) processes reaped this sweep.
        """
        if self._owned_subprocess_ops > 0:
            # An unregistered Popen (spawn or host-owned command) must collect
            # its own status before orphan cleanup can safely resume.
            return 0
        if not hasattr(os, "WNOHANG"):
            return 0
        if child_pids is None:
            child_pids = self._orphan_child_pids()
        try:
            tracked = self._tracked_runner_pids()
        except Exception:
            # An extension that cannot report its children must not let the
            # orphan reaper consume exit statuses that it still owns.
            _logger.exception("Could not identify host-owned child processes")
            return 0
        reaped = 0
        for pid in child_pids:
            if pid in tracked:
                continue
            try:
                waited_pid, _status = os.waitpid(pid, os.WNOHANG)
            except OSError:
                # A watcher may have consumed this exit after the snapshot.
                continue
            reaped += waited_pid > 0
        if reaped:
            _logger.debug("orphan reaper reaped %d process(es)", reaped)
        return reaped

    @contextlib.contextmanager
    def _host_subprocess_op(self) -> Iterator[None]:
        """Pause orphan cleanup while an unregistered subprocess has an owner.

        Counter updates and reaping run on the event loop. The guarded work
        may run in a worker thread, but its entry and exit must not.
        """
        self._owned_subprocess_ops += 1
        try:
            yield
        finally:
            self._owned_subprocess_ops -= 1

    async def _run_host_subprocess_in_thread(self, operation: Callable[[], _T]) -> _T:
        """Run a subprocess-owning operation off-loop without losing its exit status.

        Cancellation stops waiting for the result but cannot stop a worker
        thread. Keep the orphan reaper paused until the worker itself finishes.
        """
        self._owned_subprocess_ops += 1
        task = asyncio.create_task(asyncio.to_thread(operation))
        retained_task = cast("asyncio.Task[object]", task)
        self._host_subprocess_tasks.add(retained_task)

        def _release(completed: asyncio.Task[_T]) -> None:
            self._host_subprocess_tasks.discard(cast("asyncio.Task[object]", completed))
            self._owned_subprocess_ops -= 1
            if not completed.cancelled():
                # A canceled caller no longer retrieves a later worker error.
                completed.exception()

        task.add_done_callback(_release)
        return await asyncio.shield(task)

    def _alive_runner_ids(self) -> list[str]:
        """Return runner IDs without waiting for forkserver control replies.

        :returns: IDs whose exit has not yet been observed.
        """
        alive = []
        for runner_id, handle in self._runners.items():
            proc = handle.proc
            # Hello cannot wait for forkserver IPC. The watcher owns polling,
            # removal and exit reporting, including exits observed during hello.
            code = proc.returncode if isinstance(proc, ZygoteRunnerProc) else proc.poll()
            if code is None:
                alive.append(runner_id)
        return alive

    def _tunnel_url(self) -> str:
        """Build the WebSocket tunnel URL.

        :returns: Full WS URL, e.g.
            ``"wss://server/v1/hosts/host_abc/tunnel"``.
        """
        base = self._server_url
        scheme = "wss" if base.startswith("https") else "ws"
        host_part = base.split("://", 1)[1] if "://" in base else base
        return f"{scheme}://{host_part}/v1/hosts/{self._identity.host_id}/tunnel"

    def _login_hint_url(self) -> str:
        """The server URL to show in ``omnigent login`` remedy hints.

        The display form (the workspace ``/omnigent`` URL with ``?o=``
        when known) rather than the internal API mount — it reads right
        and round-trips through ``omnigent login`` to the same server.

        :returns: The display URL, e.g.
            ``"https://ws.databricks.com/omnigent?o=123"``.
        """
        from omnigent.util.server_url import display_server_url

        return display_server_url(self._server_url)

    def _print_sign_in_required(self, status: int, wait_s: float) -> None:
        """Say that the server keeps refusing this connected host's tunnel, and when it retries.

        :param status: The refusal's HTTP status, e.g. ``401``.
        :param wait_s: Seconds until the next attempt, e.g. ``42.0``.
        :returns: None.
        """
        notice = (
            f"Sign-in required: the server has refused the host tunnel "
            f"{self._auth_retry_streak} times in a row (HTTP {status}). Run "
            f"`{cli_invocation()} login {self._login_hint_url()}`, or reconnect your VPN "
            f"if this network is blocked. Retrying in {wait_s:.0f}s, backing off to about "
            "every 5 minutes; the host reconnects on its own once the server accepts it."
        )
        _logger.warning("%s", notice)
        _print_host_status(f"⚠ {notice}", stderr=True)

    def _credentials_fix_hint(self) -> str:
        """Build the remedy for a credential failure.

        Shared by the login-redirect and HTTP 401 messages.

        :returns: An actionable remedy sentence naming the exact
            command, e.g. ``"Run `omnigent login <url>` ..."``.
        """
        return (
            f"Run `{cli_invocation()} login {self._login_hint_url()}` to authenticate (it "
            "detects Databricks-fronted servers and logs in to the right "
            "workspace), or check your ambient Databricks credentials."
        )

    def _login_fix_hint(self) -> str:
        """Suggest ``omnigent login`` as a remedy for an auth rejection.

        The host tunnel's bearer is resolved from a stored ``omnigent
        login`` record first, then ambient Databricks credentials (see
        :func:`omnigent.runner._entry._make_auth_token_factory`). When
        the server runs Omnigent accounts or OIDC auth, a Databricks
        workspace token can authenticate at the proxy yet still be rejected
        by the server itself — so the actionable fix is to log in to the
        server directly, which stores the session token the tunnel needs.

        :returns: A one-sentence remedy naming the exact command, e.g.
            ``"If this server uses Omnigent accounts or OIDC login, run
            `omnigent login http://localhost:6767` to authenticate."``.
        """
        return (
            "If this server uses Omnigent accounts or OIDC login, run "
            f"`{cli_invocation()} login {self._login_hint_url()}` to authenticate."
        )

    def _fatal_upgrade_error(self, exc: InvalidURI | InvalidStatus) -> HostConnectError | None:
        """Classify a WebSocket-upgrade failure as fatal, or return ``None``.

        Distinguishes permanent failures (auth / authorization / wrong or
        outdated server) from transient ones (server bounce, network blip)
        so the reconnect loop only backs off on the latter.

        Login-page redirects (``InvalidURI``) are ambiguous: they mean
        missing/wrong credentials, but also occur transiently while the
        server restarts behind the Apps OAuth proxy. They become fatal
        only on a host that has never completed an upgrade in this
        process, after :data:`_LOGIN_REDIRECT_FATAL_ATTEMPTS` consecutive
        occurrences; an already-connected host retries them forever.

        :param exc: The upgrade-time exception raised while opening the
            tunnel — either an :class:`~websockets.exceptions.InvalidURI`
            (redirect to a non-ws scheme) or an
            :class:`~websockets.exceptions.InvalidStatus` carrying e.g. a
            ``403`` upgrade response.
        :returns: A :class:`HostConnectError` with a user-facing message
            when *exc* is non-retryable, or ``None`` when the caller
            should treat *exc* as transient and reconnect.
        """
        if isinstance(exc, InvalidURI):
            # websockets followed a redirect whose Location wasn't ws/wss —
            # the Apps OAuth proxy bounced the upgrade to a login page. This
            # also happens transiently during server restarts (the proxy
            # redirects before the app is ready), so a host that has already
            # connected retries forever, while a host that never
            # authenticated gets a few retries to rule out a blip and then
            # fails loud instead of looping silently while the
            # only diagnostics land in the log file.
            self._login_redirect_streak += 1
            cause = (
                "Authentication failed: the server redirected the host "
                "tunnel to a login page instead of accepting it, so no "
                "session was established."
            )
            if (
                not self._ever_connected
                and self._login_redirect_streak >= _LOGIN_REDIRECT_FATAL_ATTEMPTS
            ):
                return HostConnectError(
                    f"{cause} The redirect persisted across "
                    f"{self._login_redirect_streak} attempts. "
                    + self._credentials_fix_hint()
                    + " (If the server is mid-restart, wait a minute and retry.)"
                )
            _logger.warning("%s %s", cause, self._credentials_fix_hint())
            if self._login_redirect_streak == 1:
                # The warning above lands in the CLI log file, not the
                # terminal — print once per redirect streak so a foreground
                # `omnigent host` shows the auth problem and its fix instead
                # of sitting silent while it retries.
                _print_host_status(
                    f"⚠ {cause} Retrying — this also happens briefly while "
                    f"the server restarts. {self._credentials_fix_hint()}",
                    stderr=True,
                )
            return None
        # Carry the upgrade response's body through so a refusal that names its
        # own cause (the server sends one via _refuse_upgrade — e.g. a malformed
        # host id, or an edge/proxy 400) surfaces that text verbatim instead of a
        # guessed, status-only message. Best-effort decode; a bare close has none.
        raw_body = getattr(exc.response, "body", b"") or b""
        # Collapse whitespace to one line and cap the length: the body is
        # interpolated verbatim into the operator-facing error, and an edge/proxy
        # refusal can be a multi-KB HTML page rather than the server's short
        # plain-text reason.
        body = " ".join(raw_body.decode("utf-8", "replace").split())
        if len(body) > _UPGRADE_BODY_MAX_CHARS:
            body = body[:_UPGRADE_BODY_MAX_CHARS] + "…"
        return self._classify_http_status(exc.response.status_code, body)

    def _classify_http_status(self, status: int, body: str = "") -> HostConnectError | None:
        """Map a rejected-upgrade HTTP status to a fatal error, or ``None``.

        :param status: HTTP status on the failed WS upgrade response, e.g.
            ``403``.
        :param body: The response body the server sent with the refusal, if any
            (decoded, stripped). When present it is the authoritative,
            reason-specific explanation, so it is surfaced verbatim for statuses
            without their own client-actionable guidance.
        :returns: A :class:`HostConnectError` for a permanent 4xx, or
            ``None`` for a transient status (retryable 4xx in
            :data:`_RETRYABLE_UPGRADE_STATUSES`, a 404 on a host that has
            already connected per :meth:`_classify_transient_404`, or any
            non-4xx such as a 5xx server bounce) that the reconnect loop
            should retry.
        """
        if status in _RETRYABLE_UPGRADE_STATUSES or not (400 <= status < 500):
            return None
        if status == 404:
            return self._classify_transient_404()
        if status in (401, 403):
            # Fresh hosts can race OAuth refresh; connected hosts preserve active sessions.
            self._auth_retry_streak += 1
            cause = f"Connection refused (HTTP {status}): the host tunnel was rejected."
            should_retry = self._ever_connected or (
                self._auth_retry_streak < _MAX_CONSECUTIVE_AUTH_ERRORS
            )
            if should_retry:
                _logger.warning("%s Retrying — check your VPN/network.", cause)
                if self._auth_retry_streak == 1:
                    # The warning above lands only in the CLI log file;
                    # print once per outage so a foreground `omnigent host`
                    # isn't silent.
                    _print_host_status(
                        f"⚠ {cause} Retrying — this usually means the VPN or "
                        "network dropped. It will reconnect automatically "
                        "once connectivity returns.",
                        stderr=True,
                    )
                return None
        if status == 401:
            return HostConnectError(
                "Authentication failed (HTTP 401): the server rejected the supplied "
                f"credentials across {_MAX_CONSECUTIVE_AUTH_ERRORS} consecutive attempts. "
                + self._credentials_fix_hint()
                + " "
                + self._login_fix_hint()
            )
        if status == 403:
            # An expired stored login is the common way to land here: the
            # token loader yields nothing, the dial goes out
            # unauthenticated, and the server's refusal looks like an
            # authorization or version-skew problem. Name the real cause.
            from omnigent.cli_auth import stored_token_status

            if stored_token_status(self._server_url) == "expired":
                login_url = self._login_hint_url()
                return HostConnectError(
                    "Connection refused (HTTP 403): your stored login "
                    f"session for {login_url} has EXPIRED, so the "
                    "tunnel was dialed without credentials. Run `omnigent "
                    f"login {login_url}` to re-authenticate, then "
                    "restart the host."
                )
            return HostConnectError(
                "Connection refused (HTTP 403): the server repeatedly rejected the host "
                "tunnel. Either your "
                "identity is not authorized to register a host on this server, "
                "or the server is running a build that predates the host API "
                "(the /v1/hosts tunnel route). Confirm you have access and that "
                "the server is up to date, then retry. " + self._login_fix_hint()
            )
        if status == 409:
            return HostConnectError(
                "Connection refused (HTTP 409): this machine is already "
                "registered to a different account on this server, so the "
                "account you authenticated as cannot claim it. This usually "
                "means the host was first registered under another identity "
                "(e.g. an M2M service principal selected from "
                "~/.databrickscfg, or the single-user 'local' owner before "
                "the server switched to accounts auth). Run "
                f"`{cli_invocation()} host reset-id` to mint a fresh host id "
                "for this machine and retry, or ask an administrator to "
                "remove the existing host registration. " + self._login_fix_hint()
            )
        # Any other permanent 4xx (e.g. a 400 for a malformed host id, or an
        # edge/proxy rejection): the server's own body is the authoritative
        # reason, so surface it verbatim rather than guessing. Fall back to a
        # generic message only when the refusal carried no body.
        if body:
            return HostConnectError(f"Connection refused (HTTP {status}): {body}")
        return HostConnectError(
            f"Connection refused (HTTP {status}): the server rejected the host "
            "tunnel request. This is a permanent error; retrying will not help. "
            "Check the server URL and your access."
        )

    def _launch_failed(
        self,
        frame: HostLaunchRunnerFrame,
        error: str,
        *,
        error_code: str | None = None,
        error_category: ErrorCategory = ErrorCategory.HOST,
    ) -> HostLaunchRunnerResultFrame:
        """Report and return a failed runner launch.

        :param frame: Launch request that failed.
        :param error: Human-readable failure reason.
        :param error_code: Optional machine-readable failure category.
        :param error_category: Fault attribution for a failure whose code has no
            mapping of its own; a coded preflight refusal uses its code's
            mapping instead.
        :returns: Failed result frame for the server.
        """
        session_id = frame.session_id or "<unknown>"
        # An unmapped code must not erase the caller's attribution, or a host
        # fault reads as UNKNOWN rather than HOST. The server guards the same
        # way when it logs the refusal.
        mapped_category = category_for_code(error_code) if error_code else ErrorCategory.UNKNOWN
        if mapped_category is ErrorCategory.UNKNOWN:
            mapped_category = error_category
        mapped_phase = phase_for_code(error_code) if error_code else ErrorPhase.UNKNOWN
        if mapped_phase is ErrorPhase.UNKNOWN:
            # This frame is a launch regardless of how the code is mapped.
            mapped_phase = ErrorPhase.RUNNER_LAUNCH
        diagnostic_lines = error.splitlines()
        diagnostic = diagnostic_lines[0] if diagnostic_lines else error
        _logger.warning(
            "Runner launch failed for session %r in workspace %r: %r",
            session_id,
            frame.workspace,
            diagnostic,
            extra=debug_event(
                "runner_launch_failed",
                session_id=frame.session_id,
                runner_id=(
                    token_bound_runner_id(frame.binding_token)
                    if frame.binding_token.strip()
                    else None
                ),
                host_request_id=frame.request_id,
                stage="runner_launch",
                error_code=error_code or "runner_spawn_failed",
                error_category=mapped_category.value,
                error_impact=ErrorImpact.BLOCKING.value,
                error_phase=mapped_phase.value,
            ),
        )
        _print_host_status(
            "  ! Runner launch failed\n"
            f"    session: {session_id!r}\n"
            f"    workspace: {frame.workspace!r}\n"
            f"    reason: {diagnostic!r}",
        )
        return HostLaunchRunnerResultFrame(
            request_id=frame.request_id,
            status="failed",
            error=error,
            error_code=error_code,
        )

    def _classify_transient_404(self) -> HostConnectError | None:
        """Treat a 404 on the tunnel upgrade as a transient restart blip.

        A reverse proxy in front of the server answers 404 for the tunnel
        route while the backend container restarts (upgrade, config change,
        agent re-seed bounce). A host that has already completed an upgrade
        in this process rides that window out indefinitely, so a routine
        server bounce never tears down its live runner sessions.

        A host that has NEVER connected keeps the pre-existing behaviour: a
        404 is a permanent client error and fails loud on the first attempt,
        so a genuinely wrong server URL -- or a server too old to expose the
        tunnel route -- surfaces immediately instead of hanging.

        :returns: ``None`` while an already-connected host should retry the
            404, or a :class:`HostConnectError` for a never-connected host.

        Note: a future "host is gone" signal must use a distinct status
        (e.g. 410), never 404, or it would be retried forever here.
        """
        if self._ever_connected:
            self._transient_404_streak += 1
            cause = (
                "Connection refused (HTTP 404): the host tunnel route is not "
                "answering — the server is likely restarting behind its proxy."
            )
            if (
                self._transient_404_streak >= _AUTH_REJECT_ESCALATE_ATTEMPTS
                and self._transient_404_streak % _AUTH_REJECT_ESCALATE_ATTEMPTS == 0
            ):
                # A sustained streak is no longer a restart blip: the route may
                # be genuinely gone (rollback, URL change). Escalate the
                # operator signal but keep retrying to preserve live sessions.
                escalated = (
                    f"{cause} It has answered 404 "
                    f"{self._transient_404_streak} times in a row — this is no "
                    "longer a brief restart window. Check the server URL and "
                    "deployment. Still retrying."
                )
                _logger.warning("%s", escalated)
                _print_host_status(f"⚠ {escalated}", stderr=True)
            else:
                _logger.warning("%s Retrying.", cause)
                if self._transient_404_streak == 1:
                    # The warning lands in the CLI log file — print once per
                    # restart window so a foreground `omnigent host` isn't
                    # silent while it rides the 404s out.
                    _print_host_status(
                        f"⚠ {cause} Retrying — it will reconnect automatically "
                        "once the server is back.",
                        stderr=True,
                    )
            return None
        return HostConnectError(
            "Connection refused (HTTP 404): the server did not expose the "
            "host tunnel route. The server URL may be wrong, or the server "
            "may predate the host API (the /v1/hosts tunnel route). Check the "
            "URL and that the server is up to date, then retry."
        )

    async def _wait_for_credential_setup(self) -> None:
        """Wait until the owner's credentials are applied; immediate once they are."""
        setup = self._credential_setup
        if setup is None or setup.is_set():
            return
        if self._credential_setup_wait is None:
            self._credential_setup_wait = asyncio.ensure_future(asyncio.to_thread(setup.wait))
        await asyncio.shield(self._credential_setup_wait)

    async def _handle_launch(self, frame: HostLaunchRunnerFrame) -> HostLaunchRunnerResultFrame:
        # Attribution must not move token validation ahead of the launch preflight.
        log_runner_id = (
            token_bound_runner_id(frame.binding_token) if frame.binding_token.strip() else None
        )
        # The probe scope lets a refusal name this launch's own CLI probe outcome.
        with (
            runner_log_scope(frame.session_id, log_runner_id),
            scheduled_run_scope(frame.scheduled_run, session_id=frame.session_id),
            launch_probe_scope(),
        ):
            _logger.info(
                "Runner launch requested",
                extra=debug_event(
                    "runner_launch_started",
                    stage="runner_launch",
                    host_request_id=frame.request_id,
                    harness=frame.harness,
                ),
            )
            return await self._handle_launch_impl(frame)

    async def _handle_launch_impl(
        self,
        frame: HostLaunchRunnerFrame,
    ) -> HostLaunchRunnerResultFrame:
        """Handle a launch_runner request from the server.

        Spawns a runner subprocess with the binding token and
        workspace from the frame, after verifying the session's
        harness (when the frame carries one) is configured on this
        machine.

        :param frame: The launch request frame.
        :returns: Result frame with status and runner_id, or a
            ``"failed"`` result. Deterministic preflight refusals
            include a machine-readable ``error_code``.
        """
        if self._ws is not None and self._ws is self._credentials_rejected_ws:
            return self._launch_failed(
                frame, self._credentials_rejected_error(), error_category=ErrorCategory.CONFIG
            )
        await self._wait_for_credential_setup()
        # Refuse to spawn for a harness this machine can't actually run —
        # otherwise the runner starts, the session looks alive, and the
        # first turn dies confusingly inside the executor. ``None`` (an
        # older server, or a session with no resolvable harness) skips the
        # check so version skew fails open.
        #
        # Off the loop: the check runs ``<cli> --version``, up to 10s on a hung
        # CLI, which inline would stall the keepalive pong and every other frame.
        from omnigent.inference_config import binding_for_harness

        has_binding = (
            frame.harness is not None
            and frame.inference_config is not None
            and (binding_for_harness(frame.inference_config, frame.harness) is not None)
        )
        if has_binding:
            from omnigent.onboarding.harness_install import (
                READINESS_CLI_PROBE_TIMEOUT_S,
                missing_harness_cli,
            )

            assert frame.harness is not None
            missing = await asyncio.to_thread(
                missing_harness_cli, frame.harness, READINESS_CLI_PROBE_TIMEOUT_S
            )
            harness_ready = missing is None
        else:
            harness_ready = frame.harness is None or await asyncio.to_thread(
                harness_is_configured, frame.harness
            )
        if frame.harness in {"pi", "pi-native"}:
            from omnigent.harnesses.pi_native.main import (
                PiNativeCliOutdatedError,
                check_pi_cli_version_floor,
                pi_version,
                resolve_pi_executable,
            )

            try:
                executable = resolve_pi_executable()
            except click.ClickException:
                version = None
            else:
                version = await asyncio.to_thread(pi_version, executable)
            if version is not None:
                try:
                    check_pi_cli_version_floor(version)
                except PiNativeCliOutdatedError as exc:
                    return self._launch_failed(
                        frame, str(exc), error_code=HARNESS_NOT_CONFIGURED_ERROR_CODE
                    )
        if not harness_ready:
            setup_hint = await asyncio.to_thread(harness_setup_hint, frame.harness)
            # Say whether the CLI is missing or outdated; None when the CLI isn't
            # the cause (e.g. missing credentials), so the message stays as before.
            unusable_reason = (
                await asyncio.to_thread(harness_cli_unusable_reason, frame.harness)
                if frame.harness is not None
                else None
            )
            reason = f" ({unusable_reason})" if unusable_reason else ""
            return self._launch_failed(
                frame,
                (
                    f"harness {frame.harness!r} is not configured on host "
                    f"{self._identity.name!r}{reason} — {setup_hint}"
                ),
                error_code=HARNESS_NOT_CONFIGURED_ERROR_CODE,
            )

        workspace = Path(frame.workspace).expanduser()
        self._remember_disk_path(workspace)
        workspace_recreated = False
        if frame.recovery and not workspace.is_dir():
            return self._launch_failed(
                frame,
                workspace_missing_message(workspace),
                error_code=WORKSPACE_MISSING_ERROR_CODE,
            )
        if not workspace.is_dir():
            # Recreate a vanished leaf (pruned worktree, an agent's rm -rf) so the
            # session keeps working; a missing *parent* signals a stale path or an
            # unmounted volume, so refuse rather than build on the wrong filesystem.
            try:
                await asyncio.to_thread(workspace.mkdir, exist_ok=True)
            except OSError as exc:
                _logger.warning(
                    "Cannot recreate missing workspace %r for session %r: %s",
                    str(workspace),
                    frame.session_id or "<unknown>",
                    exc,
                )
                return self._launch_failed(
                    frame,
                    workspace_missing_message(workspace),
                    error_code=WORKSPACE_MISSING_ERROR_CODE,
                )
            workspace_recreated = True
            _logger.warning(
                "Recreated missing workspace %r for session %r",
                str(workspace),
                frame.session_id or "<unknown>",
                extra=debug_event(
                    "workspace_recreated",
                    session_id=frame.session_id,
                    host_request_id=frame.request_id,
                    stage="runner_launch",
                ),
            )
            print(
                "  ! Recreated missing workspace\n"
                f"    session: {frame.session_id or '<unknown>'!r}\n"
                f"    workspace: {str(workspace)!r}",
                flush=True,
            )

        runner_id = token_bound_runner_id(frame.binding_token)
        initial_auth_token = await asyncio.to_thread(
            self._current_auth_token,
            initialize=False,
        )
        session_env = (
            await asyncio.to_thread(
                consume_session_env_handoff, frame.session_id, frame.session_env_handoff_id
            )
            if frame.session_id
            else {}
        )
        env = _build_runner_env(
            os.environ,
            server_url=self._server_url,
            runner_id=runner_id,
            binding_token=frame.binding_token,
            workspace=str(workspace),
            parent_pid=os.getpid(),
            initial_auth_token=initial_auth_token,
            host_id=self._identity.host_id,
            harness=frame.harness,
            mcp_disabled_servers_active_harnesses=frame.mcp_disabled_servers_active_harnesses,
            interactive_shells=self._interactive_shells,
            host_owns_global_cleanup=self._maintenance_janitor is not None,
            harness_tmp_parent=self._harness_tmp_parent,
            inference_config=frame.inference_config,
            session_env=session_env,
        )
        # Only a setting with a sign-in start page guides the runner; one that just
        # lists sites to copy never replaces the next one down.
        server_setting = (
            parse_profile_setup(self._chrome_profile_setup_json)
            if self._chrome_profile_setup_json is not None
            else None
        )
        if self._chrome_browser is not None:
            env.update(self._chrome_browser.runner_env())
        saved_setting = self._saved_chrome_profile_setup
        if self._chrome_profile_setup_json is not None and (
            server_setting is None or server_setting.guides_sign_in
        ):
            env[CHROME_BROWSER_PROFILE_SETUP_ENV] = self._chrome_profile_setup_json
        elif saved_setting is not None and saved_setting.guides_sign_in:
            env[CHROME_BROWSER_PROFILE_SETUP_ENV] = json.dumps(saved_setting.to_json_object())
        if frame.inference_config is not None:
            try:
                inference_path = await asyncio.to_thread(
                    _write_runner_inference_config,
                    frame.session_id or runner_id,
                    frame.inference_config,
                )
            except OSError as exc:
                return self._launch_failed(
                    frame, f"Cannot install session inference config: {exc}"
                )
            env["OMNIGENT_INFERENCE_CONFIG"] = str(inference_path)
        # The runner serves one primary session (plus any co-located subagents);
        # pass it so runner-level log records can be attributed to that session.
        if frame.session_id:
            env[PRIMARY_SESSION_ID_ENV_VAR] = frame.session_id
        # The runner is 1:1 with this host's owner (cross-owner co-location is
        # rejected server-side), so hand it our resolved owner for user_id
        # attribution of runner-level log records.
        if (owner_lookup := self._owner_lookup_task) is not None and not owner_lookup.done():
            await asyncio.wait({owner_lookup})
        if self._owner_user_id:
            env[USER_ID_ENV_VAR] = self._owner_user_id
        # The workspace id is resolved from the same server URL the runner dials,
        # so hand it the already-resolved value rather than making it re-derive.
        if self._origin_workspace_id:
            env[ORIGIN_WORKSPACE_ID_ENV_VAR] = self._origin_workspace_id

        # Embed the session id so operators can find all logs for a session
        # with `omnigent debug logs --session <id>`. Cap at 32 chars to keep
        # filenames manageable; strip anything non-word to guard against
        # unexpected id shapes from older servers.
        import re

        _session_slug = (
            re.sub(r"[^\w-]", "", frame.session_id)[:32] + "-" if frame.session_id else ""
        )

        # Spawning blocks (log-file open, plus the zygote's one-time import on
        # first launch), so run it off the event loop. Shielded so a
        # cancellation mid-spawn cannot abandon a live runner: the handle is
        # only registered in ``self._runners`` after this returns, so an
        # abandoned fork would never be watched, stopped, or reaped, and the
        # zygote would retain its exit status forever. On cancellation we let
        # the spawn land and then tear that runner down.
        with self._host_subprocess_op():
            spawn = asyncio.ensure_future(
                asyncio.to_thread(
                    self._spawn_runner_with_extension,
                    env,
                    _session_slug,
                    workspace,
                    session_id=frame.session_id,
                    harness=frame.harness,
                    runner_id=runner_id,
                )
            )
            try:
                proc, log_path = await asyncio.shield(spawn)
                if frame.stop_evidence:
                    self._session_stops.started(frame.session_id or "", runner_id)
                # A runner now exists and may connect on its own.
                self._spawned_launch_requests.add(frame.request_id)
                # Forkserver polls block on control IPC, just like spawning.
                returncode = await asyncio.to_thread(proc.poll)
            except asyncio.CancelledError:
                task = asyncio.create_task(
                    self._stop_abandoned_spawn(
                        spawn, frame.session_id or "", runner_id, stop_evidence=frame.stop_evidence
                    ),
                    name="host-stop-abandoned-runner-spawn",
                )
                self._retain_runner_stop(runner_id, task)
                raise
            except OSError as exc:
                if frame.request_id in self._spawned_launch_requests:
                    raise
                return self._launch_failed(
                    frame,
                    f"failed to spawn runner: {exc}",
                )
        if returncode is not None:
            if frame.stop_evidence:
                self._session_stops.completed(frame.session_id or "", runner_id)
            # The runner exited before launch acknowledgement — its actual error
            # is in the captured log, so ship the tail with the result
            # instead of making the user go find the file on the host.
            error = _runner_exit_error(proc.returncode, log_path)
            self._trigger_maintenance("runner_launch_failed")
            # The returned result retains the diagnostic tail, while
            # _launch_failed limits the host lifecycle line to its first line.
            return self._launch_failed(frame, error, error_category=ErrorCategory.RUNNER)

        # One live runner per session: the session's previous runner —
        # whose binding the server has already rotated away — is
        # superseded, but only now that its replacement is alive (a failed
        # spawn must not trade a working runner for nothing). Left alive
        # it would idle forever: tunnel still authenticating, transcript
        # forwarder still posting — one leaked generation per relaunch.
        # Mark stops under the lifecycle lock; termination itself is
        # detached so a stop that waits out its 5s grace cannot
        # head-of-line block other sessions' launches on this host.
        # A server that names the superseded runners is authoritative: after
        # /clear or /switch the session's old runner serves another session.
        if frame.superseded_runner_ids is not None:
            named = set(frame.superseded_runner_ids)
            superseded = [
                (rid, handle)
                for rid, handle in self._runners.items()
                if rid in named and (not frame.stop_evidence or not handle.stop_in_progress)
            ]
        elif frame.session_id:
            superseded = [
                (rid, handle)
                for rid, handle in self._runners.items()
                if handle.session_id == frame.session_id
                and (not frame.stop_evidence or not handle.stop_in_progress)
            ]
        else:
            superseded = []
        for rid, handle in superseded:
            self._runners.pop(rid, None)
            handle.stop_requested = True
            if frame.stop_evidence:
                handle.stop_in_progress = True
                self._session_stops.started(handle.session_id or "", rid)
                self._session_stops.stopping(handle.session_id or "", rid)
            self._spawn_superseded_stop(
                rid, handle, frame.session_id or "", stop_evidence=frame.stop_evidence
            )
        self._runners[runner_id] = _RunnerHandle(
            proc=proc,
            log_path=log_path,
            session_id=frame.session_id or None,
            connect_marker=_connect_marker_path(log_path),
            create_time=_proc.process_create_time(proc.pid),
            stop_evidence=frame.stop_evidence,
        )
        launch_context = current_scheduled_run()
        with scheduled_run_scope(None, session_id=frame.session_id):
            watcher = asyncio.create_task(
                self._watch_runner(runner_id, launch_context=launch_context)
            )
        self._watcher_tasks.add(watcher)
        watcher.add_done_callback(self._watcher_tasks.discard)
        connect_watchdog = asyncio.create_task(
            self._watch_runner_connect(runner_id, exit_watcher=watcher)
        )
        self._watcher_tasks.add(connect_watchdog)
        connect_watchdog.add_done_callback(self._watcher_tasks.discard)
        _logger.info(
            "Launched runner %s for workspace %s (pid=%d)",
            runner_id,
            workspace,
            proc.pid,
            extra=debug_event(
                "runner_spawned",
                session_id=frame.session_id,
                runner_id=runner_id,
                stage="runner_launch",
                host_request_id=frame.request_id,
            ),
        )
        # Print the exact runner log file (not just the dir): a foreground
        # host's own terminal shows lifecycle lines, but the runner's real
        # output — the agent turn, tracebacks — lands only in this file.
        session_line = f"\n    session: {frame.session_id}" if frame.session_id else ""
        _print_host_status(
            f"  ↑ Runner started: {runner_id} (pid={proc.pid})\n"
            f"    log: {display_log_path(log_path)}"
            f"{session_line}",
            runner_id=runner_id,
            session_id=frame.session_id,
        )
        return HostLaunchRunnerResultFrame(
            request_id=frame.request_id,
            status="launched",
            runner_id=runner_id,
            workspace_recreated=workspace_recreated,
        )

    def _ensure_zygote_started(self) -> ZygoteManager | None:
        """Start (or reuse) the runner zygote, latching the fallback on failure.

        Blocking — the first call pays the zygote's one-time import of the
        runner graph — so call it from a worker thread.
        ``ZygoteManager.start`` is idempotent under its own lock, so the
        boot-time prewarm (see :meth:`run`) and a concurrent launch can both
        call this safely.

        :returns: The started zygote, or ``None`` when the zygote is disabled
            (opt-out, non-POSIX, or a prior failure) or failed to start now.
        """
        zygote = self._zygote
        if zygote is None or self._zygote_disabled:
            return None
        try:
            zygote.start()
        except ZygoteUnavailable as exc:
            # Spawning the zygote itself is broken; retrying on every
            # launch would only add a doomed spawn to each, so disable
            # it for the daemon's life and fall back to direct Popen.
            _logger.warning(
                "Runner zygote failed to start (%s); disabling it and "
                "falling back to direct spawn",
                exc,
            )
            self._zygote_disabled = True
            return None
        return zygote

    def _spawn_runner_with_extension(
        self,
        env: dict[str, str],
        session_slug: str,
        workspace: Path,
        *,
        session_id: str | None,
        harness: str | None,
        runner_id: str,
    ) -> tuple[subprocess.Popen[bytes] | ZygoteRunnerProc, Path]:
        """Prepare optional host-local state without delaying the event loop."""
        extension = self._host_extension
        if extension is not None:
            try:
                extension.before_runner_spawn(
                    session_id=session_id,
                    harness=harness,
                    workspace=workspace,
                    runner_id=runner_id,
                    server_url=self._server_url,
                )
            except Exception:
                _logger.exception("Optional host extension could not prepare runner launch")
        return self._spawn_runner_proc(env, session_slug, workspace)

    def _spawn_runner_proc(
        self,
        env: dict[str, str],
        session_slug: str,
        workspace: Path,
    ) -> tuple[subprocess.Popen[bytes] | ZygoteRunnerProc, Path]:
        """Open the session log and spawn the runner, via zygote or direct Popen.

        Runs on a worker thread (blocking log open + first-launch zygote import).
        When the zygote is enabled it forks the runner there — sharing the import
        graph copy-on-write — and rewrites ``RUNNER_PARENT_PID`` to the zygote's
        pid so the runner's orphan watchdog (which compares ``os.getppid()``)
        stays correct across the extra process hop. A zygote start failure, or a
        channel failure while the zygote is still alive, disables it for the
        daemon's life; a zygote that died is reaped so the next launch respawns
        a fresh one. Either way this launch falls back to a direct Popen.

        :param env: Runner environment from :func:`_build_runner_env` (its
            ``RUNNER_PARENT_PID`` is the daemon pid; overridden on the zygote path).
        :param session_slug: Sanitized session id fragment for the log filename.
        :param workspace: Existing session workspace to use as the runner's cwd.
        :returns: ``(process_handle, log_path)`` — the handle quacks like Popen.
        :raises OSError: If the log file or a direct Popen spawn fails.
        """
        log_path, log_fh = open_process_log_file("runner", prefix=f"runner-{session_slug}")
        try:
            env[PROCESS_LOG_FILE_ENV_VAR] = str(log_path)
            # The runner and host watchdog share this per-launch marker.
            env[RUNNER_CONNECT_MARKER_ENV_VAR] = str(_connect_marker_path(log_path))

            zygote = self._ensure_zygote_started()
            if zygote is not None:
                try:
                    # The runner's OS parent will be the zygote, so its
                    # getppid()-based orphan check must watch the zygote pid.
                    zygote_env = dict(env)
                    zygote_env[RUNNER_PARENT_PID_ENV_VAR] = str(zygote.pid)
                    proc = zygote.fork_runner(zygote_env, str(log_path), str(workspace))
                    _logger.info(
                        "Forked runner via zygote (zygote pid=%s, runner pid=%s)",
                        zygote.pid,
                        proc.pid,
                    )
                    return proc, log_path
                except ZygoteUnavailable as exc:
                    if zygote.is_running():
                        # Alive but its control channel failed. Do NOT stop
                        # it: healthy runners already forked from it would
                        # see their parent die and self-terminate via the
                        # orphan watchdog. Disable for future launches; the
                        # still-running zygote is reaped on daemon shutdown
                        # (see run()'s finally).
                        _logger.warning(
                            "Runner zygote unavailable (%s); disabling it "
                            "and falling back to direct spawn",
                            exc,
                        )
                        self._zygote_disabled = True
                    else:
                        # The zygote process died — its forked runners are
                        # already self-terminating via their own orphan
                        # watchdogs, so nothing depends on this instance.
                        # Reap it and let the next launch's start() respawn
                        # a fresh one instead of losing copy-on-write
                        # forking for the rest of the daemon's life.
                        _logger.warning(
                            "Runner zygote died (%s); falling back to "
                            "direct spawn and respawning the zygote on "
                            "the next launch",
                            exc,
                        )
                        with contextlib.suppress(Exception):
                            zygote.stop()

            with child_logging_popen_kwargs(env) as logging_kwargs:
                proc = subprocess.Popen(
                    # -P keeps cwd off sys.path: a workspace that is itself an
                    # omnigent checkout would otherwise shadow the installed
                    # package. _entry re-adds it for spec-declared local tools.
                    [sys.executable, "-P", "-m", "omnigent.runner._entry"],
                    env=env,
                    # A daemon may outlive the checkout it started from.
                    cwd=str(workspace),
                    # Runners are WS-tunnel clients with no interactive input.
                    # Give them a clean /dev/null stdin instead of inheriting the
                    # daemon's: a long-lived daemon (e.g. backgrounded / nohup'd)
                    # can end up with a closed or recycled stdin fd, and an
                    # inherited bad fd makes the runner die at interpreter startup
                    # with "init_sys_streams: Bad file descriptor" — it never
                    # connects, so the session fails with "runner did not connect".
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=log_fh,
                    # Own session: a hangup of the daemon's terminal reaches only
                    # the daemon, which asks its runners to finish in-flight work.
                    **_proc.spawn_kwargs(),
                    **logging_kwargs,
                )
            return proc, log_path
        finally:
            log_fh.close()

    async def _stop_abandoned_spawn(
        self,
        spawn: asyncio.Future[tuple[subprocess.Popen[bytes] | ZygoteRunnerProc, Path]],
        session_id: str,
        runner_id: str,
        *,
        stop_evidence: bool = False,
    ) -> None:
        """Tear down a runner whose launch was cancelled before registration.

        ``_handle_launch`` shields the spawn, so a cancellation still lets the
        fork land — but nothing registered it in ``self._runners``, so it would
        never be watched, stopped, or reaped (and the zygote would hold its exit
        status forever). Kill it off the loop, since for a zygote-forked runner
        the terminate/wait round-trips are blocking control-socket exchanges.

        :param spawn: The retained spawn future.
        :param session_id: Session whose cancelled launch spawned the runner.
        :param runner_id: Exact generation being terminated.
        :param stop_evidence: Retain completion only for an opted-in launch.
        """
        try:
            proc, _log_path = await asyncio.shield(spawn)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — a failed spawn created nothing to stop
            return
        _logger.warning(
            "Launch cancelled after runner spawn (pid=%s); terminating the orphan",
            proc.pid,
        )
        try:
            if stop_evidence:
                self._session_stops.started(session_id, runner_id)
                self._session_stops.stopping(session_id, runner_id)
                await self._session_stops.finish(
                    session_id,
                    runner_id,
                    self._stop_runner_and_trigger(proc, "runner_spawn_abandoned"),
                    confirmed=bool,
                )
            else:
                await self._stop_runner_and_trigger(proc, "runner_spawn_abandoned")
            if isinstance(proc, ZygoteRunnerProc):
                # No watcher owns an abandoned spawn's retained exit status.
                await asyncio.to_thread(proc.wait, timeout=5.0)
        except Exception:  # detached cleanup must be observed
            _logger.warning(
                "Failed to stop abandoned runner pid=%s",
                proc.pid,
                exc_info=True,
            )

    async def _handle_stop(
        self,
        frame: HostStopRunnerFrame,
    ) -> HostStopRunnerResultFrame:
        """Handle a stop_runner request from the server.

        Terminates the runner subprocess if it exists.

        :param frame: The stop request frame.
        :returns: Result frame with status.
        """
        return await self._finish_stop(frame, self._claim_runner_for_stop(frame))

    def _claim_runner_for_stop(self, frame: HostStopRunnerFrame) -> _RunnerHandle | None:
        """Untrack the runner a stop names, marking its exit as intentional.

        This is the only part of a stop that must keep arrival order with
        launches, so the frame dispatcher runs it under the lifecycle lock.

        :param frame: The stop request frame.
        :returns: The claimed handle, or ``None`` for an unknown runner.
        """
        handle = self._runners.pop(frame.runner_id, None)
        if handle is not None:
            handle.stop_requested = True
        return handle

    async def _finish_stop(
        self,
        frame: HostStopRunnerFrame,
        handle: _RunnerHandle | None,
    ) -> HostStopRunnerResultFrame:
        """Terminate a claimed runner and build the stop result.

        Runs outside the lifecycle lock: termination can wait out the
        runner's exit grace, and launches queued behind a burst of stops
        would otherwise exceed the server's launch timeout.

        :param frame: The stop request frame.
        :param handle: The handle from :meth:`_claim_runner_for_stop`.
        :returns: Result frame with status.
        """
        if handle is None:
            return HostStopRunnerResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"unknown runner: {frame.runner_id}",
            )
        if not (frame.stop_evidence or handle.stop_evidence):
            result, _ = await self._finish_claimed_stop(frame, handle)
            return result
        handle.stop_in_progress = True
        # A stop can opt in after launch; its watcher must retain a later witnessed exit.
        handle.stop_evidence = True
        self._session_stops.started(handle.session_id or "", frame.runner_id)
        self._session_stops.stopping(handle.session_id or "", frame.runner_id)
        completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._track_pending_runner_stop(frame.runner_id, completion)
        try:
            result, _ = await self._session_stops.finish(
                handle.session_id or "",
                frame.runner_id,
                self._finish_claimed_stop(frame, handle),
                confirmed=lambda result: result[1],
            )
            return result
        finally:
            completion.set_result(None)
            if handle.exit_observed_during_stop and frame.runner_id not in self._runners:
                self._complete_runner_stop(frame.runner_id, handle)
            handle.stop_in_progress = False

    async def _finish_claimed_stop(
        self, frame: HostStopRunnerFrame, handle: _RunnerHandle
    ) -> tuple[HostStopRunnerResultFrame, bool]:
        # The poll/terminate/wait round-trips are lock-free waitpid calls for a
        # direct-Popen runner, but blocking control-socket exchanges for a
        # zygote-forked one — run them off the loop so a wedged zygote can't
        # freeze the daemon's control handler.
        confirmed = await self._stop_runner_and_trigger(handle.proc, "runner_stopped")
        _logger.info("Stopped runner %s", frame.runner_id)
        if self._chrome_browser is not None:
            # Sessions whose current runner this was end; their tabs go with them. A
            # session's latest launch decides, so a relaunch keeps its session's tabs.
            launches = sorted(
                [*self._runners.items(), (frame.runner_id, handle)],
                key=lambda item: item[1].launch_order,
            )
            latest_launches = {
                launched.session_id: launched_id
                for launched_id, launched in launches
                if launched.session_id
            }
            try:
                await self._chrome_browser.close_runner_tabs(frame.runner_id, latest_launches)
            except Exception:
                _logger.warning("Could not close the session's Chrome tabs", exc_info=True)
        _print_host_status(
            f"  ↓ Runner stopped: {frame.runner_id}",
            runner_id=frame.runner_id,
            session_id=handle.session_id,
        )
        if (
            frame.stop_evidence
            and handle.exit_observed_during_stop
            and frame.runner_id not in self._runners
        ):
            confirmed = True
        return (
            HostStopRunnerResultFrame(
                request_id=frame.request_id,
                status="stopped",
                exit_confirmed=confirmed if frame.stop_evidence else None,
            ),
            confirmed,
        )

    def _spawn_superseded_stop(
        self,
        runner_id: str,
        handle: _RunnerHandle,
        session_id: str,
        *,
        stop_evidence: bool = False,
    ) -> None:
        """
        Terminate a superseded runner as a retained background task.

        Untrack the handle before scheduling termination under the lifecycle lock.
        """
        if stop_evidence:
            handle.stop_evidence = True
            if self._runners.get(runner_id) is handle:
                self._runners.pop(runner_id)

        async def _stop_and_log() -> None:
            try:
                if stop_evidence:
                    await self._session_stops.finish(
                        handle.session_id or "",
                        runner_id,
                        self._stop_runner_and_trigger(handle.proc, "runner_superseded"),
                        confirmed=bool,
                    )
                else:
                    await self._stop_runner_and_trigger(handle.proc, "runner_superseded")
                _logger.info(
                    "Stopped superseded runner %s for session %s",
                    runner_id,
                    session_id,
                )
            except Exception:  # must never die unobserved
                _logger.warning(
                    "Failed to stop superseded runner %s for session %s; "
                    "the process may linger until it exits on its own",
                    runner_id,
                    session_id,
                    exc_info=True,
                )
            finally:
                if stop_evidence:
                    if handle.exit_observed_during_stop and runner_id not in self._runners:
                        self._complete_runner_stop(runner_id, handle)
                    handle.stop_in_progress = False

        task = asyncio.create_task(_stop_and_log())
        self._retain_runner_stop(runner_id, task)

    def _track_pending_runner_stop(self, runner_id: str, completion: asyncio.Future[None]) -> None:
        pending = getattr(self, "_pending_runner_stops", None)
        if pending is None:
            pending = self._pending_runner_stops = {}
        stops = pending.setdefault(runner_id, set())
        stops.add(completion)

        def finished(done: asyncio.Future[None]) -> None:
            stops.discard(done)
            if not stops:
                pending.pop(runner_id, None)

        completion.add_done_callback(finished)

    def _retain_runner_stop(self, runner_id: str, task: asyncio.Task[None]) -> None:
        self._runner_stop_tasks.add(task)
        task.add_done_callback(self._runner_stop_tasks.discard)
        self._track_pending_runner_stop(runner_id, task)

    def _complete_runner_stop(self, runner_id: str, handle: _RunnerHandle) -> None:
        if handle.stop_evidence:
            self._session_stops.completed(handle.session_id or "", runner_id)
        if self._runners.get(runner_id) is handle:
            self._runners.pop(runner_id)

    async def _stop_runner_and_trigger(
        self,
        proc: subprocess.Popen[bytes] | ZygoteRunnerProc,
        reason: str,
    ) -> bool:
        """Attempt runner termination and report whether its exit was confirmed."""
        stop_task = asyncio.create_task(asyncio.to_thread(self._stop_runner_proc, proc))
        try:
            return await asyncio.shield(stop_task)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await stop_task
            raise
        finally:
            if stop_task.done():
                self._trigger_maintenance(reason)

    @staticmethod
    def _stop_runner_proc(proc: subprocess.Popen[bytes] | ZygoteRunnerProc) -> bool:
        """Terminate a runner: SIGTERM, brief wait, then SIGKILL. Blocking.

        Runs on a worker thread (see :meth:`_handle_stop`). Forked runners
        use OS liveness so a stalled control exchange cannot postpone a stop.

        :param proc: The runner process handle (Popen or zygote shim).
        """
        if isinstance(proc, ZygoteRunnerProc):
            return proc.stop()
        if proc.poll() is not None:
            return True
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            # Bounded: a bare wait() would hang if the handle can't observe the
            # exit (e.g. a zygote-forked runner whose zygote died and whose pid
            # probe is the only signal). The kill has been sent; give it a short
            # window, then move on.
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5.0)
                return True
            return False
        return True

    def _track_pending_runner_launch(
        self, runner_id: str, completion: asyncio.Future[None]
    ) -> None:
        """Keep queued and active launches visible to this runner's status queries."""
        pending = self._pending_runner_launches.setdefault(runner_id, set())
        pending.add(completion)

        def _finished(done: asyncio.Future[None]) -> None:
            pending.discard(done)
            if not pending:
                self._pending_runner_launches.pop(runner_id, None)

        completion.add_done_callback(_finished)

    async def _session_stop_status(self, session_id: str, runner_id: str) -> str:
        """Report exact-generation exit evidence this host process witnessed."""
        if any(
            not stop.done()
            for stop in getattr(self, "_pending_runner_stops", {}).get(runner_id, ())
        ):
            return "teardown_in_progress"
        status = self._session_stops.status(session_id, runner_id)
        # Tracking may outlive a claimed handle; require exit proof below.
        if status != "unknown" and (status != "running" or runner_id in self._runners):
            return status
        if runner_id in self._runners or runner_id in self._pending_runner_launches:
            return "unknown"
        if self._session_stops.has_confirmed_exit(
            session_id, runner_id
        ) and not self._session_stops.runner_may_be_running(runner_id):
            return "stopped"
        return "unknown"

    async def _handle_runner_status(
        self,
        frame: HostRunnerStatusFrame,
    ) -> HostRunnerStatusResultFrame:
        """Answer whether a runner's process is alive, dead, or unknown.

        Wait for this runner's queued launch and spawn before checking its
        process. An unregistered runner can still be starting; reporting it
        as unknown would cause the server to replace it. Unrelated runners'
        status queries remain independent.

        A tracked running process is ``alive`` (booting or serving), an
        exited process is ``dead``, and an untracked runner with no pending
        launch is ``unknown``. The server can recover promptly in the latter
        two cases.

        :param frame: The status query frame.
        :returns: Liveness, or ``sign_in_pending`` for an exact bounded startup wait.
        """
        while pending := self._pending_runner_launches.get(frame.runner_id):
            # Shield shared completions from a status request's cancellation.
            await asyncio.shield(asyncio.gather(*pending, return_exceptions=True))
        handle = self._runners.get(frame.runner_id)
        if handle is None:
            status = "unknown"
        else:
            # poll() is a lock-free waitpid for a direct-Popen runner, but a
            # blocking control-socket round-trip (bounded only by the 30s
            # control timeout, and contended against a booting zygote) for a
            # zygote-forked one — so run it off the loop, matching
            # _watch_runner / _handle_stop, lest a slow zygote stall the daemon.
            status = "alive" if await asyncio.to_thread(handle.proc.poll) is None else "dead"
            if (
                status == "alive"
                and not handle.stop_requested
                and handle.connect_marker is not None
                and await asyncio.to_thread(
                    runner_sign_in_is_pending, handle.connect_marker, frame.runner_id
                )
                and self._runners.get(frame.runner_id) is handle
                and not handle.stop_requested
            ):
                status = "sign_in_pending"
        return HostRunnerStatusResultFrame(
            request_id=frame.request_id,
            status=status,
        )

    async def _watch_runner(
        self, runner_id: str, *, launch_context: ScheduledRunLogContext | None = None
    ) -> None:
        """Watch a spawned runner and report an unexpected exit.

        Polls the runner subprocess until it exits. An exit while the
        runner has no intentional stop pending is unexpected, so
        the watcher composes the exit error — code plus log tail — and
        reports it to the server via ``host.runner_exited``. Without
        this, a runner that crashes before connecting its tunnel
        (auth rejection, bad env, import error) leaves the client
        polling to a timeout with the cause stranded in a log file on
        this host.

        :param runner_id: The runner to watch, e.g.
            ``"runner_abc123..."``.
        :param launch_context: Occurrence retained only for confirmed pre-connect failures.
        :returns: None. Returns silently for intentional stops and clean
            (exit-code-0) shutdowns.
        """
        handle = self._runners.get(runner_id)
        if handle is None:  # pragma: no cover — spawned just before us
            return
        # poll() is a lock-free waitpid for a direct-Popen runner, but a
        # blocking control-socket round-trip (with lock contention against a
        # booting zygote) for a zygote-forked one — so run it off the event
        # loop to avoid freezing the daemon on the enabled path.
        while await asyncio.to_thread(handle.proc.poll) is None:
            await asyncio.sleep(_RUNNER_WATCH_INTERVAL_S)
        if self._runners.get(runner_id) is not handle:
            if handle.stop_evidence and runner_id not in self._runners:
                if handle.stop_in_progress:
                    # Retain this handle's exit; publish only after teardown finishes.
                    handle.exit_observed_during_stop = True
                else:
                    self._session_stops.completed(handle.session_id or "", runner_id)
            # A stop or shutdown removed it first —
            # an intentional termination, not a crash to report.
            return
        if handle.stop_evidence and handle.stop_requested:
            return
        self._complete_runner_stop(runner_id, handle)
        self._trigger_maintenance("runner_exited")
        had_connected = None
        if handle.connect_marker is not None:
            try:
                had_connected = await asyncio.to_thread(handle.connect_marker.exists)
            except OSError:
                _logger.warning("Could not read connect marker for %s", runner_id, exc_info=True)
        # Only a confirmed pre-connect exit belongs to the launching occurrence.
        with scheduled_run_scope(
            launch_context if had_connected is False else None, session_id=handle.session_id
        ):
            if handle.proc.returncode == 0:
                if had_connected is not False:
                    # Post-connect code 0 includes graceful idle-reaper exits.
                    _logger.info("Runner %s exited cleanly (code 0); no crash report", runner_id)
                    return
                # Pre-connect code 0 is a failed launch; send its cause to the server.
                error = _runner_exit_error(handle.proc.returncode, handle.log_path)
                _logger.info(
                    "Runner %s exited cleanly (code 0) before connecting; reporting exit",
                    runner_id,
                )
                await self._report_runner_exit(runner_id, error, had_connected=had_connected)
                return
            error = _runner_exit_error(handle.proc.returncode, handle.log_path)
            # A credential refusal before connecting needs renewed sign-in.
            # Other exits remain runner faults; the log tail carries the cause.
            auth_rejected = (
                handle.proc.returncode == RUNNER_AUTH_REJECTED_EXIT_CODE
                and had_connected is not True
            )
            if auth_rejected:
                error = f"{self._credentials_rejected_error()} Details: {error}"
            _logger.warning(
                "Runner %s died unexpectedly: %s",
                runner_id,
                error,
                extra=debug_event(
                    "runner_died",
                    session_id=handle.session_id,
                    stage="runner_process",
                    runner_id=runner_id,
                    error_category=(
                        ErrorCategory.CONFIG if auth_rejected else ErrorCategory.RUNNER
                    ).value,
                    error_impact=ErrorImpact.BLOCKING.value,
                    error_phase=(
                        ErrorPhase.RUNNER_LAUNCH if auth_rejected else ErrorPhase.UNKNOWN
                    ).value,
                ),
            )
            await self._report_runner_exit(runner_id, error, had_connected=had_connected)
        if auth_rejected:
            await self._drop_tunnel_if_credentials_rejected()

    async def _drop_tunnel_if_credentials_rejected(self) -> None:
        """Reconnect when the server now refuses the credentials this host connects with.

        The tunnel authenticates only at upgrade, so it can outlive a rejected credential.
        Dropping it marks the host offline until a reconnect presents one that works.
        Managed hosts are skipped because ``/v1/me`` does not accept their launch token.
        """
        from omnigent.host.identity import HOST_TOKEN_ENV_VAR

        ws = self._ws
        if (
            ws is None
            or ws is self._credentials_rejected_ws
            or self._credential_check_running
            or os.environ.get(HOST_TOKEN_ENV_VAR)
        ):
            return
        self._credential_check_running = True
        try:
            rejected = await self._run_host_subprocess_in_thread(self._server_rejects_credentials)
        except Exception:
            _logger.debug("Could not check this host's credentials", exc_info=True)
            return
        finally:
            self._credential_check_running = False
        if not rejected or self._ws is not ws:
            return
        message = (
            "The server now rejects this host's credentials, so its runners cannot "
            f"connect. Reconnecting; if this persists, run `{cli_invocation()} login "
            f"{self._login_hint_url()}` on this host."
        )
        _logger.warning("%s", message)
        _print_host_status(f"⚠ {message}", stderr=True)
        self._credentials_rejected_ws = ws
        self._auth_token_factory = None
        self._auth_token_factory_resolved = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _REJECTED_TUNNEL_DRAIN_CAP_S
        quiet_since = loop.time()
        try:
            while self._ws is ws and (now := loop.time()) < deadline:
                if await self._has_starting_runners():
                    quiet_since = now
                elif now - quiet_since >= _REJECTED_TUNNEL_SETTLE_S:
                    break
                await asyncio.sleep(_RUNNER_WATCH_INTERVAL_S)
        finally:
            # A tunnel left marked rejected would refuse every launch while staying online.
            if self._ws is ws:
                self._abort_live_tunnel()

    async def _has_starting_runners(self) -> bool:
        """Return whether a launch is in progress or a live runner has not connected yet."""
        if self._pending_runner_launches:
            return True
        markers = [
            handle.connect_marker
            for handle in self._runners.values()
            if handle.connect_marker is not None and not handle.stop_requested
        ]

        def any_unconnected() -> bool:
            for marker in markers:
                try:
                    if not marker.exists():
                        return True
                except OSError:
                    _logger.debug("Could not read connect marker %s", marker, exc_info=True)
            return False

        return await asyncio.to_thread(any_unconnected)

    def _credentials_rejected_error(self) -> str:
        """Return the sign-in instruction for a runner the server refused on credentials."""
        return (
            "The server rejected this host's credentials, so the runner could not "
            f"connect. Sign in again with `{cli_invocation()} login {self._login_hint_url()}` "
            "on this host, then retry."
        )

    async def _credential_probe_loop(self) -> None:
        """Periodically drop the tunnel if the server refuses this host's credentials.

        A refusal is checked again after a short pause, so one failed token refresh
        does not take the host offline.
        """
        while True:
            await asyncio.sleep(_CREDENTIAL_PROBE_INTERVAL_S)
            try:
                rejected = await self._run_host_subprocess_in_thread(
                    self._server_rejects_credentials
                )
            except Exception:
                _logger.debug("Could not probe this host's credentials", exc_info=True)
                continue
            if rejected:
                await asyncio.sleep(_CREDENTIAL_PROBE_RECHECK_S)
                await self._drop_tunnel_if_credentials_rejected()

    def _server_rejects_credentials(self) -> bool:
        """Return whether ``GET /v1/me`` refuses the tunnel's own headers as unauthenticated."""
        from omnigent.runner._entry import _is_login_redirect_or_unauthorized

        response = httpx.get(
            f"{self._server_url}/v1/me",
            headers=self._build_connect_headers(),
            timeout=10.0,
            verify=client_ssl_context(),
        )
        return _is_login_redirect_or_unauthorized(response)

    async def _watch_runner_connect(
        self, runner_id: str, *, exit_watcher: asyncio.Task[None]
    ) -> None:
        """Log one correlated ERROR if a launched runner never connects.

        Wait for exit or the deadline without polling the zygote socket.
        Intentional stops and superseded launches stay quiet.
        """
        handle = self._runners.get(runner_id)
        if handle is None or handle.connect_marker is None:  # pragma: no cover
            return
        await asyncio.wait({exit_watcher}, timeout=_RUNNER_CONNECT_DEADLINE_S)
        if handle.stop_requested:
            return
        if await asyncio.to_thread(handle.connect_marker.exists):
            return
        if handle.stop_requested:
            # A stop may arrive while the marker check runs off-loop.
            return
        _logger.error(
            "Runner %s for session %s never connected its tunnel within "
            "%.0fs of launch (pid=%d): the runner process is hung, exited "
            "before connecting, or cannot reach the server. Runner log: %s",
            runner_id,
            handle.session_id or "<unknown>",
            _RUNNER_CONNECT_DEADLINE_S,
            handle.proc.pid,
            handle.log_path,
            extra=debug_event(
                "runner_never_connected",
                session_id=handle.session_id,
                runner_id=runner_id,
                error_category=ErrorCategory.RUNNER.value,
                error_impact=ErrorImpact.BLOCKING.value,
                error_phase=ErrorPhase.RUNNER_LAUNCH.value,
            ),
        )

    def _trigger_maintenance(self, reason: str) -> None:
        """Request host-owned cleanup without joining the session path."""
        janitor = self._maintenance_janitor
        if janitor is not None:
            janitor.trigger(reason)

    async def _report_runner_exit(
        self, runner_id: str, error: str, *, had_connected: bool | None = None
    ) -> None:
        """Send a ``host.runner_exited`` report, queueing on failure.

        :param runner_id: The dead runner, e.g. ``"runner_abc123..."``.
        :param error: Composed exit error from
            :func:`_runner_exit_error`.
        :param had_connected: First-connect marker evidence, or ``None`` when unknown.
        :returns: None. A report that cannot be sent (tunnel down or
            mid-reconnect) is parked in ``self._unreported_exits`` and
            flushed by :meth:`_serve_frames` after the next hello.
        """
        report = HostRunnerExitedFrame(
            runner_id=runner_id, error=error, had_connected=had_connected
        )
        ws = self._ws
        if ws is not None:
            try:
                await self._send_text(ws, self._encode_frame(report))
                return
            except Exception:  # any send failure parks the report
                _logger.debug(
                    "Could not send runner_exited for %s; queueing for reconnect",
                    runner_id,
                    exc_info=True,
                )
        self._unreported_exits[runner_id] = report

    def _handle_stat(self, frame: HostStatFrame) -> HostStatResultFrame:
        """Handle a ``host.stat`` request from the server.

        Expands ``~`` against the host process owner's home (the
        host is the source of truth for ``~`` — the server never
        does this), follows symlinks via ``os.stat``, computes the
        canonical realpath, and collapses ENOENT + EACCES into
        ``exists: false``. Unexpected I/O errors return ``status:
        "failed"``. See designs/SESSION_WORKSPACE_SELECTION.md.

        :param frame: The stat request frame. ``frame.path`` may
            be a fully absolute path or a tilde-prefixed path.
        :returns: Stat result frame with ``exists``, ``type``, and
            ``canonical_path`` populated when the path is reachable.
        """
        try:
            expanded = os.path.expanduser(frame.path)
        except (TypeError, ValueError) as exc:
            # Defensive: expanduser shouldn't raise on str inputs,
            # but a malformed path could in principle. Fail loud
            # with a useful message rather than letting a generic
            # error bubble up to the server.
            return HostStatResultFrame(
                request_id=frame.request_id,
                status="failed",
                exists=False,
                error=f"path expansion failed: {exc}",
            )
        try:
            # ``os.stat`` follows symlinks by default — exactly
            # what the design wants ("type reflects the target").
            st = os.stat(expanded)
        except (FileNotFoundError, PermissionError):
            # ENOENT and EACCES collapse to "exists: false" so the
            # server validation has a single contract for "not
            # reachable."
            return HostStatResultFrame(
                request_id=frame.request_id,
                status="ok",
                exists=False,
            )
        except OSError as exc:
            return HostStatResultFrame(
                request_id=frame.request_id,
                status="failed",
                exists=False,
                error=f"stat failed: {exc.strerror or str(exc)}",
            )
        try:
            canonical = os.path.realpath(expanded)
        except OSError as exc:
            return HostStatResultFrame(
                request_id=frame.request_id,
                status="failed",
                exists=False,
                error=f"realpath failed: {exc.strerror or str(exc)}",
            )
        from stat import S_ISDIR, S_ISREG

        if S_ISDIR(st.st_mode):
            entry_type = "directory"
        elif S_ISREG(st.st_mode):
            entry_type = "file"
        else:
            entry_type = "other"
        return HostStatResultFrame(
            request_id=frame.request_id,
            status="ok",
            exists=True,
            type=entry_type,
            canonical_path=canonical,
        )

    async def _handle_import_local(
        self,
        ws: websockets.asyncio.client.ClientConnection,
        frame: HostImportLocalFrame | HostImportLocalByIdFrame,
    ) -> None:
        """Stream requested local transcripts, one frame per session.

        The host owns the session files (``~/.claude`` etc.). An exact session
        id is loaded directly; otherwise it enumerates the targets ("all"
        merges every harness into one global recency order, top ``limit``
        total). It reads + normalizes each and sends it immediately
        (``host.import_local_session``) so a large batch never rides in one frame
        and the server persists as each arrives. A terminal ``host.import_local_done``
        closes the stream. A session that fails to load, normalize, encode, or
        send is skipped and counted so the rest of the batch still uploads; only
        a dead tunnel (ConnectionClosed) or a single-harness enumeration failure
        fails the whole request.

        A request with ``progress`` set gets a heartbeat every
        :data:`_IMPORT_PROGRESS_INTERVAL_S` and a progress frame before each session, until
        the server stops them. A request that lists ``skip_external_session_ids`` gets
        those sessions counted as skipped rather than read. A ``host.import_local_cancel``
        from the server ends the read.
        """

        def _targets() -> tuple[list[tuple[str, str]], tuple[str, str] | None]:
            """The sessions to import, or ``(message, import_code)`` when listing failed."""
            from omnigent.session_import.local import (
                list_recent_local_session_ids,
                list_recent_sessions_across_harnesses,
            )
            from omnigent.session_import.models import ImportSource, SessionImportNotFoundError

            if isinstance(frame, HostImportLocalByIdFrame):
                return [(frame.source, frame.session_id)], None
            if frame.source == "all":
                # Each harness is listed independently, so one broken reader skips only
                # its own sessions; say which were skipped.
                recent = list_recent_sessions_across_harnesses(limit=frame.limit)
                for skipped_source, error_type in getattr(recent, "skipped_harnesses", ()):
                    _logger.warning(
                        "import_local: skipped %s sessions, listing them failed (%s)",
                        skipped_source,
                        error_type,
                    )
                return list(recent), None
            source = cast(ImportSource, frame.source)
            try:
                ids = list_recent_local_session_ids(source, limit=frame.limit)
            except SessionImportNotFoundError:
                return [], None
            except Exception as exc:
                _logger.exception("import_local: listing sessions failed source=%r", source)
                # The raw text may hold local paths; only a missing SQLite module is named,
                # so the server can say how to fix it.
                if mentions_missing_sqlite(str(exc)):
                    return [], (MISSING_SQLITE_MESSAGE, ImportErrorCode.HOST_PYTHON_MISSING_SQLITE)
                label = IMPORT_SOURCE_LABELS.get(source, source)
                return [], (
                    f"{label} sessions could not be listed on this machine.",
                    ImportErrorCode.HOST_READ_FAILED,
                )
            return [(source, sid) for sid in ids], None

        def _load(
            source: str, session_id: str
        ) -> tuple[HostImportedLocalSession | None, dict[str, object] | None]:
            from omnigent.session_import.local import load_local_session
            from omnigent.session_import.models import (
                ImportSource,
                SessionImportEmptyError,
                SessionImportNotFoundError,
                import_item_payload,
            )

            try:
                local = load_local_session(cast(ImportSource, source), session_id)
            except SessionImportEmptyError as exc:
                # Nothing to import, not a failure: the code lets the server report it as
                # skipped (an older server still counts it as failed).
                return None, {"reason": str(exc), "code": ImportErrorCode.SESSION_EMPTY}
            except SessionImportNotFoundError as exc:
                # Designed to be surfaced (e.g. "…was not found"), so pass it through as
                # the per-session failure reason.
                return None, {"reason": str(exc)}
            except (ImportError, OSError, ValueError, TypeError) as exc:
                _logger.exception(
                    "import_local: could not read session source=%r id=%r", source, session_id
                )
                return None, _unreadable_session_failure(exc)
            return (
                HostImportedLocalSession(
                    external_session_id=local.external_session_id,
                    workspace=local.workspace,
                    items=[import_item_payload(item) for item in local.items],
                    title=local.title,
                    source=local.source,
                    archived=local.archived,
                ),
                None,
            )

        # Read by the heartbeat and progress closures, so always the latest counts.
        progress_done = 0
        progress_total: int | None = None
        progress_skipped = 0
        # Sessions the server already has (a re-run of an interrupted batch): counted as
        # skipped without reading, so the re-run spends its time on the rest. An exact-id
        # import always reads its one session.
        skip_ids = (
            frozenset(frame.skip_external_session_ids)
            if isinstance(frame, HostImportLocalFrame)
            else frozenset()
        )
        failures: list[dict[str, object]] = []

        async def _send_progress() -> None:
            # Only an import whose request asked for progress sends it, and only until the
            # server asks the frames to stop.
            if frame.request_id in self._import_heartbeats:
                await self._send_text(
                    ws,
                    self._encode_frame(
                        HostImportLocalProgressFrame(
                            request_id=frame.request_id,
                            done=progress_done,
                            total=progress_total,
                            skipped=progress_skipped,
                        )
                    ),
                )

        async def _heartbeat() -> None:
            # Covers the gaps no session frame fills: enumeration and slow reads.
            while True:
                await asyncio.sleep(_IMPORT_PROGRESS_INTERVAL_S)
                try:
                    await _send_progress()
                except ConnectionClosed:
                    return  # dead tunnel: the import handler owns recovery
                except Exception:  # a heartbeat must not end the import
                    _logger.debug("import heartbeat send failed", exc_info=True)

        current = asyncio.current_task()
        if current is not None:
            self._import_tasks[frame.request_id] = current
        if frame.progress:
            self._import_heartbeats[frame.request_id] = asyncio.create_task(_heartbeat())
        # How the import ended, for the import_local_finished event.
        outcome = "failed"
        started_at = time.monotonic()
        try:
            await _send_progress()
            targets, enum_error = await asyncio.to_thread(_targets)
            if enum_error is not None:
                message, import_code = enum_error
                await self._send_text(
                    ws,
                    self._encode_frame(
                        HostImportLocalDoneFrame(
                            request_id=frame.request_id,
                            status="failed",
                            error=message,
                            import_code=import_code,
                        )
                    ),
                )
                return

            # Oldest first so the server imports newest last → newest sits atop the sidebar.
            ordered = list(reversed(targets))
            total = len(ordered)
            progress_total = total
            for source, session_id in ordered:
                # Before each session, so a failed or skipped one advances the count too.
                await _send_progress()
                try:
                    if session_id in skip_ids:
                        progress_skipped += 1
                        continue
                    session, failure = await asyncio.to_thread(_load, source, session_id)
                    if session is None:
                        # Unreadable or empty transcript: no frame to send, but report it on
                        # the done frame, with its reason and code, so the server's counts
                        # stay honest and the UI can explain it.
                        failures.append(
                            {
                                "external_session_id": session_id,
                                "source": source,
                                **(failure or {"reason": "This session could not be read."}),
                            }
                        )
                        continue
                    # Oversized sessions are sliced into chunk frames; a single
                    # whole-session frame past the tunnel's message cap would
                    # drop the host connection and kill the rest of the batch.
                    for text in encode_import_local_session_frames(
                        frame.request_id,
                        total,
                        session,
                        allow_chunks=frame.allow_session_chunks,
                    ):
                        await self._send_text(ws, text)
                except ImportSessionChunkingUnsupportedError:
                    failures.append(
                        {
                            "external_session_id": session_id,
                            "source": source,
                            "reason": (
                                "This session is too large for the connected server. "
                                "Upgrade the server and retry."
                            ),
                        }
                    )
                    continue
                except ConnectionClosed:
                    # Dead tunnel: abort the batch (recovery is owned upstream),
                    # never a per-session skip — nothing more can be sent.
                    raise
                except Exception:
                    # Any other failure reading, normalizing, encoding, or sending
                    # one session must not drop the rest of the batch: count it and
                    # move on so the remaining sessions still upload.
                    _logger.exception(
                        "import_local: skipping session source=%r id=%r", source, session_id
                    )
                    failures.append(
                        {
                            "external_session_id": session_id,
                            "source": source,
                            "reason": "This session could not be read.",
                        }
                    )
                    continue
                finally:
                    progress_done += 1
            await self._send_text(
                ws,
                self._encode_frame(
                    HostImportLocalDoneFrame(
                        request_id=frame.request_id,
                        status="ok",
                        failed=len(failures),
                        failures=failures,
                        skipped=progress_skipped,
                    )
                ),
            )
            outcome = "ok"
        except ConnectionClosed:
            outcome = "connection_closed"
            raise  # tunnel died mid-stream; _run_frame_handler owns recovery
        except asyncio.CancelledError:
            outcome = "cancelled"  # the server sent host.import_local_cancel
            raise
        except Exception as exc:
            # Send a terminal failure so the server fails fast instead of waiting
            # out its per-frame timeout on an unanswered request.
            _logger.exception("import_local handler failed for source=%r", frame.source)
            with contextlib.suppress(Exception):
                await self._send_text(
                    ws,
                    self._encode_frame(
                        HostImportLocalDoneFrame(
                            request_id=frame.request_id, status="failed", error=str(exc)
                        )
                    ),
                )
        finally:
            heartbeat = self._import_heartbeats.pop(frame.request_id, None)
            if heartbeat is not None:
                heartbeat.cancel()
            if self._import_tasks.get(frame.request_id) is current:
                self._import_tasks.pop(frame.request_id, None)
            _logger.info(
                "import_local finished (%s)",
                outcome,
                extra=debug_event(
                    "import_local_finished",
                    request_id=frame.request_id,
                    source=frame.source,
                    status=outcome,
                    failed=len(failures),
                    skipped=progress_skipped,
                    total=progress_total,
                    duration_ms=int((time.monotonic() - started_at) * 1000),
                ),
            )

    def _handle_list_dir(self, frame: HostListDirFrame) -> HostListDirResultFrame:
        """Handle a ``host.list_dir`` request from the server.

        Walks the requested directory with ``os.scandir``, follows
        symlinks for type detection (matching ``host.stat``), and
        returns a paginated result. ``~`` in the input path expands
        against the host process owner's home, same rules as
        ``host.stat``. Per-entry I/O errors (broken symlinks,
        ephemeral files) are silently skipped so a single bad
        entry doesn't fail the whole listing — same posture as
        the runner's ``list_dir``.

        :param frame: The list_dir request frame. ``frame.path``
            may be absolute or tilde-prefixed; ``limit`` /
            ``after`` / ``before`` drive pagination.
        :returns: List_dir result frame with entries sorted by
            name plus a ``has_more`` flag for the page.
        """
        try:
            expanded = os.path.expanduser(frame.path)
        except (TypeError, ValueError) as exc:
            return HostListDirResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"path expansion failed: {exc}",
            )
        try:
            scanned = list(os.scandir(expanded))
        except FileNotFoundError:
            return HostListDirResultFrame(
                request_id=frame.request_id,
                status="ok",
                error="path does not exist",
            )
        except NotADirectoryError:
            return HostListDirResultFrame(
                request_id=frame.request_id,
                status="ok",
                error="path is not a directory",
            )
        except PermissionError:
            return HostListDirResultFrame(
                request_id=frame.request_id,
                status="ok",
                error="permission denied",
            )
        except OSError as exc:
            return HostListDirResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"scandir failed: {exc.strerror or str(exc)}",
            )

        from stat import S_ISDIR, S_ISREG

        # Walk every entry, classifying by target type. Per-entry
        # OSError → skip (e.g. dangling symlink) so the listing
        # surfaces real entries instead of failing wholesale.
        from omnigent.workspace_fs import is_utf8_encodable

        entries: list[HostListDirEntry] = []
        for de in scanned:
            if not is_utf8_encodable(de.path):
                # A name that isn't valid UTF-8 comes back surrogate-escaped; it
                # can't be sent as JSON or reopened by path, so skip it too.
                continue
            try:
                # follow_symlinks=True so type reflects the target.
                st = de.stat(follow_symlinks=True)
            except OSError:
                continue
            if S_ISDIR(st.st_mode):
                entry_type = "directory"
                size: int | None = None
            elif S_ISREG(st.st_mode):
                entry_type = "file"
                size = st.st_size
            else:
                entry_type = "other"
                size = None
            entries.append(
                HostListDirEntry(
                    name=de.name,
                    path=de.path,
                    type=entry_type,
                    bytes=size,
                    modified_at=int(st.st_mtime),
                )
            )

        # Sort by name for stable pagination cursors. Cursors are
        # entry paths so they survive concurrent directory writes
        # better than an in-memory index.
        entries.sort(key=lambda e: e.name)

        return _paginate_list_dir(
            entries=entries,
            request_id=frame.request_id,
            limit=frame.limit,
            after=frame.after,
            before=frame.before,
        )

    def _handle_create_dir(self, frame: HostCreateDirFrame) -> HostCreateDirResultFrame:
        """Handle a ``host.create_dir`` request from the server.

        Creates the directory (and any missing parents) with
        ``os.makedirs``. ``~`` expands against the host process
        owner's home, same rules as ``host.list_dir``. Expected
        filesystem errors (the directory already exists, permission
        denied, a parent component is a file) return ``status: "ok"``
        with a descriptive ``error`` so the route layer can map them
        to a 409 rather than a 500 — mirroring how ``_handle_list_dir``
        reports a missing path. Only unexpected I/O errors surface as
        ``status: "failed"``.

        :param frame: The create-dir request frame. ``frame.path`` may
            be absolute or tilde-prefixed.
        :returns: Result frame carrying the created absolute path on
            success, or an ``error`` describing why it was not created.
        """
        try:
            expanded = os.path.expanduser(frame.path)
        except (TypeError, ValueError) as exc:
            return HostCreateDirResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"path expansion failed: {exc}",
            )
        try:
            # exist_ok=False so creating an existing folder is a clear
            # "already exists" rather than a silent no-op — the picker
            # should tell the user the name is taken.
            os.makedirs(expanded, exist_ok=False)
        except FileExistsError:
            # makedirs raises FileExistsError whether the leaf is an
            # existing directory or a regular file. Distinguish the two
            # so "name is taken by a file" isn't mislabelled as an
            # existing directory.
            error = (
                "directory already exists"
                if os.path.isdir(expanded)
                else "a file already exists at that path"
            )
            return HostCreateDirResultFrame(
                request_id=frame.request_id,
                status="ok",
                error=error,
            )
        except NotADirectoryError:
            return HostCreateDirResultFrame(
                request_id=frame.request_id,
                status="ok",
                error="a parent path component is not a directory",
            )
        except PermissionError:
            return HostCreateDirResultFrame(
                request_id=frame.request_id,
                status="ok",
                error="permission denied",
            )
        except OSError as exc:
            return HostCreateDirResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"mkdir failed: {exc.strerror or str(exc)}",
            )
        created = os.path.abspath(expanded)
        _logger.info("Created directory %s", created)
        return HostCreateDirResultFrame(
            request_id=frame.request_id,
            status="ok",
            path=created,
        )

    def _handle_install_harness(
        self, frame: HostInstallHarnessFrame
    ) -> HostInstallHarnessResultFrame:
        """Handle a ``host.install_harness`` request from the server.

        Runs the same installer :func:`try_install_harness_cli` (hence
        ``omnigent setup``) uses, then recomputes readiness so the result frame
        carries a fresh ``configured_harnesses`` map. The ``ui_install_key``
        guard re-checks the allowlist as defence in depth against a spoofed
        frame. Idempotent: an already-installed, version-compatible CLI skips
        the install. An outdated CLI runs the installer again to upgrade in
        place. Runs off the event loop (it shells out / probes ``PATH``).

        :param frame: The install request frame. ``frame.harness`` is a UI
            harness identifier, e.g. ``"claude"``.
        :returns: Result frame with ``status`` ``"ok"``/``"failed"``, the
            refreshed readiness map on success, and a reason on failure.
        """
        key = ui_install_key(frame.harness)
        if key is None:
            return HostInstallHarnessResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"harness {frame.harness!r} is not installable from the UI",
            )
        if harness_cli_installed(key):
            # Already installed — skip the slow npm re-resolve and just report
            # current readiness (which may still be "needs-auth", e.g. codex).
            _logger.info("Harness %s already installed; skipping install", frame.harness)
            configured, accounts = self._fresh_harness_state()
            return HostInstallHarnessResultFrame(
                request_id=frame.request_id,
                status="ok",
                configured_harnesses=configured,
                harness_accounts=accounts,
                version=harness_cli_version(key)[0],
                gateway_inference=gateway_inference_map(),
            )
        installed, reason = try_install_harness_cli(key)
        if not installed:
            return HostInstallHarnessResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=reason or "install failed",
            )
        _logger.info("Installed harness %s via UI request", frame.harness)
        configured, accounts = self._fresh_harness_state()
        return HostInstallHarnessResultFrame(
            request_id=frame.request_id,
            status="ok",
            configured_harnesses=configured,
            harness_accounts=accounts,
            version=harness_cli_version(key)[0],
            gateway_inference=gateway_inference_map(),
        )

    async def _handle_refresh_harnesses(
        self, frame: HostRefreshHarnessesFrame
    ) -> HostRefreshHarnessesResultFrame:
        """Force a full readiness probe, bypassing periodic and CLI probe caches."""
        account_generation = self._account_generation
        try:
            invalidate_harness_probe_caches()
            configured, accounts, gateway = await asyncio.gather(
                self._probe_configured_harnesses(startup=False),
                self._probe_harness_accounts(explicit_refresh=True),
                self._probe_gateway_inference(startup=False),
            )
        except Exception as exc:
            _logger.exception("Forced harness readiness refresh failed")
            return HostRefreshHarnessesResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"readiness refresh failed: {exc}",
            )
        if configured is None:
            return HostRefreshHarnessesResultFrame(
                request_id=frame.request_id,
                status="failed",
                error="readiness refresh failed: configured harnesses are unavailable",
            )
        if self._account_generation == account_generation and accounts is not None:
            self._replace_capabilities(None, None, accounts)
        return HostRefreshHarnessesResultFrame(
            request_id=frame.request_id,
            status="ok",
            configured_harnesses=configured,
            harness_accounts=self._harness_accounts,
            gateway_inference=gateway,
        )

    async def _handle_probe_harness_accounts(
        self, frame: HostProbeAccountsFrame
    ) -> HostProbeAccountsResultFrame:
        """Run one server-requested account probe without touching readiness."""
        generation = self._account_generation
        try:
            accounts = await self._probe_harness_accounts(explicit_refresh=frame.refresh_codex)
        except Exception as exc:
            _logger.exception("On-demand harness account probe failed")
            return HostProbeAccountsResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"account probe failed: {exc}",
            )
        if self._account_generation == generation and accounts is not None:
            self._replace_capabilities(None, None, accounts)
        return HostProbeAccountsResultFrame(
            request_id=frame.request_id,
            status="ok",
            harness_accounts=self._harness_accounts,
        )

    async def _handle_harness_login(
        self,
        ws: websockets.asyncio.client.ClientConnection,
        frame: HostHarnessLoginFrame,
    ) -> HostHarnessLoginResultFrame:
        """Start Codex device login and retain its app-server until completion."""
        harness = harness_account_key(frame.harness)
        if harness != "codex":
            return HostHarnessLoginResultFrame(
                request_id=frame.request_id,
                status="failed",
                error="only codex supports device login",
            )
        if harness in self._active_harness_logins:
            active = self._active_harness_logins[harness]
            return HostHarnessLoginResultFrame(
                request_id=frame.request_id,
                status="busy",
                login_id=active.login_id,
                error="a codex login is already active",
            )
        session = CodexLoginSession()
        task = cast("asyncio.Task[object]", asyncio.current_task())
        active = _ActiveHarnessLogin(
            login_id=frame.login_id,
            session=session,
            task=task,
        )
        self._active_harness_logins[harness] = active
        self._owned_subprocess_ops += 1
        start_task = asyncio.create_task(session.start(), name="host-codex-login-start")
        cancel_wait = asyncio.create_task(
            active.cancel_requested.wait(), name="host-codex-login-cancel-wait"
        )
        try:
            done, _pending = await asyncio.wait(
                {start_task, cancel_wait},
                timeout=HARNESS_LOGIN_START_TIMEOUT_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_wait in done:
                start_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await start_task
                return HostHarnessLoginResultFrame(
                    request_id=frame.request_id,
                    status="cancelled",
                    login_id=frame.login_id,
                    error="login cancelled",
                )
            if start_task not in done:
                start_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await start_task
                raise TimeoutError
            login = start_task.result()
            active.vendor_login_id = login.login_id
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - vendor failures become protocol errors
            return HostHarnessLoginResultFrame(
                request_id=frame.request_id,
                status="failed",
                login_id=frame.login_id,
                error=f"could not start codex login: {exc}",
            )
        finally:
            cancel_wait.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_wait
            if not start_task.done():
                start_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await start_task
            self._owned_subprocess_ops -= 1
            if active.vendor_login_id is None:
                current = self._active_harness_logins.get(harness)
                if current is active:
                    self._active_harness_logins.pop(harness, None)
                await session.close()
                active.teardown_complete.set()
        expires_at = int(time.time() + HARNESS_LOGIN_COMPLETION_TIMEOUT_S)
        watcher = asyncio.create_task(
            self._watch_harness_login(
                ws,
                harness,
                frame.login_id,
                login.login_id,
                session,
            ),
            name="host-codex-login",
        )
        active.task = cast("asyncio.Task[object]", watcher)
        return HostHarnessLoginResultFrame(
            request_id=frame.request_id,
            status="ok",
            login_id=frame.login_id,
            verification_url=login.verification_url,
            user_code=login.user_code,
            expires_at=expires_at,
        )

    async def _watch_harness_login(
        self,
        ws: websockets.asyncio.client.ClientConnection,
        harness: str,
        login_id: str,
        vendor_login_id: str,
        session: CodexLoginSession,
    ) -> None:
        """Publish the terminal outcome and clean up the login subprocess."""
        try:
            expired = False
            try:
                success, error = await asyncio.wait_for(
                    session.wait_completed(vendor_login_id),
                    timeout=HARNESS_LOGIN_COMPLETION_TIMEOUT_S,
                )
            except TimeoutError:
                expired = True
                success, error = False, "login expired"
                with contextlib.suppress(Exception):
                    await session.cancel(vendor_login_id)
            configured = await self._probe_configured_harnesses(startup=False)
            accounts = await self._probe_harness_accounts(explicit_refresh=False)
            self._replace_capabilities(configured, self._gateway_inference, accounts)
            await self._send_text(
                ws,
                self._encode_frame(
                    HostHarnessLoginCompletedFrame(
                        login_id=login_id,
                        success=success,
                        expired=expired,
                        error=error,
                        configured_harnesses=configured,
                        harness_accounts=accounts,
                    )
                ),
            )
        except (asyncio.CancelledError, ConnectionClosed):
            raise
        except Exception:
            _logger.exception("Could not publish completion for harness login %s", login_id)
            with contextlib.suppress(Exception):
                await self._send_text(
                    ws,
                    self._encode_frame(
                        HostHarnessLoginCompletedFrame(
                            login_id=login_id,
                            success=False,
                            error="could not finalize harness login",
                        )
                    ),
                )
        finally:
            active = self._active_harness_logins.get(harness)
            if active is not None and active.login_id == login_id:
                self._active_harness_logins.pop(harness, None)
            await session.close()
            if active is not None and active.login_id == login_id:
                active.teardown_complete.set()

    async def _handle_harness_login_cancel(
        self, frame: HostHarnessLoginCancelFrame
    ) -> HostHarnessLoginCancelResultFrame:
        """Cancel a login by its server-assigned login id."""
        active_pair = next(
            (
                (harness, active)
                for harness, active in self._active_harness_logins.items()
                if active.login_id == frame.login_id
            ),
            None,
        )
        if active_pair is None:
            return HostHarnessLoginCancelResultFrame(
                request_id=frame.request_id,
                status="failed",
                error="login not found",
            )
        harness, active = active_pair
        if active.vendor_login_id is None:
            active.cancel_requested.set()
            await active.teardown_complete.wait()
            return HostHarnessLoginCancelResultFrame(
                request_id=frame.request_id,
                status="ok",
            )
        cancel_error: Exception | None = None
        try:
            if active.vendor_login_id is not None:
                await active.session.cancel(active.vendor_login_id)
        except Exception as exc:  # noqa: BLE001 - vendor failures become protocol errors
            cancel_error = exc
        finally:
            active.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await active.task
            await active.session.close()
            current = self._active_harness_logins.get(harness)
            if current is active:
                self._active_harness_logins.pop(harness, None)
        if cancel_error is not None:
            return HostHarnessLoginCancelResultFrame(
                request_id=frame.request_id,
                status="ok",
                error=f"could not cancel login: {cancel_error}",
            )
        return HostHarnessLoginCancelResultFrame(
            request_id=frame.request_id,
            status="ok",
        )

    async def _handle_harness_logout(
        self, frame: HostHarnessLogoutFrame
    ) -> HostHarnessLogoutResultFrame:
        """Log Codex or Claude out, then return freshly probed account state."""
        harness = harness_account_key(frame.harness)
        if harness not in {"codex", "claude"}:
            return HostHarnessLogoutResultFrame(
                request_id=frame.request_id,
                status="failed",
                error="logout is supported only for codex and claude",
            )
        self._owned_subprocess_ops += 1
        try:
            if harness == "codex":
                await codex_logout()
            else:
                await claude_logout()
        except Exception as exc:  # noqa: BLE001 - vendor failures become protocol errors
            return HostHarnessLogoutResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"{harness} logout failed: {exc}",
            )
        finally:
            self._owned_subprocess_ops -= 1
        configured = await self._probe_configured_harnesses(startup=False)
        accounts = await self._probe_harness_accounts(explicit_refresh=False)
        self._replace_capabilities(configured, self._gateway_inference, accounts)
        return HostHarnessLogoutResultFrame(
            request_id=frame.request_id,
            status="ok",
            configured_harnesses=configured,
            harness_accounts=accounts,
        )

    def _attach_chrome_browser(self, chrome_browser: ChromeBrowserHost) -> None:
        """Make *chrome_browser* the host's Chrome, with its profile setup and sign-in copy."""
        from omnigent.host.chrome_profile_setup import ChromeProfileSetup
        from omnigent.host.chrome_sign_in_copy import SignInCopier

        setup = ChromeProfileSetup(
            chrome_browser,
            setting=self._current_chrome_profile_setup,
            on_completed=self._report_chrome_profile_setup,
            copying=lambda: (
                self._chrome_sign_in_copier is not None and self._chrome_sign_in_copier.copying
            ),
        )
        self._chrome_sign_in_copier = SignInCopier(
            chrome_browser,
            setting=self._current_copy_sign_in_domains,
            busy=lambda: setup.busy,
        )
        self._chrome_profile_setup = setup
        self._chrome_browser = chrome_browser

    def _new_chrome_browser(self, data_dir: Path) -> ChromeBrowserHost:
        """The Chrome the Settings switch starts, unprepared; tests swap in a fake."""
        from omnigent.host.chrome_browser_host import ChromeBrowserHost

        return ChromeBrowserHost(data_dir)

    def _chrome_browser_config_file(self) -> Path:
        from omnigent.config import global_config_path

        return self._config_path if self._config_path is not None else global_config_path()

    async def _run_chrome_browser(self) -> None:
        """Start the attached host-owned Chrome, at host start or from the Settings switch."""
        from omnigent.host import crash_reporting
        from omnigent.runner.chrome_browser_state import record_host_chrome_turned_off

        chrome_browser, setup = self._chrome_browser, self._chrome_profile_setup
        if chrome_browser is None:
            return
        # A stop signal ends the host without its async teardown; stop Chrome then too.
        crash_reporting.set_signal_exit_callback(chrome_browser.stop_for_signal_exit)
        # Runners given its address while it was off may use it again.
        await asyncio.to_thread(record_host_chrome_turned_off, chrome_browser.state_file, False)
        if setup is not None:
            await asyncio.to_thread(setup.recover_interrupted)
        await chrome_browser.start()

    async def _turn_chrome_browser_on(self) -> str | None:
        """Start a host-owned Chrome now; returns why it can't, or ``None`` once it runs."""
        from omnigent.host.chrome_browser_host import (
            CHROME_NOT_INSTALLED,
            ChromeProfileInUseError,
            find_chrome_binary,
            uses_own_chrome,
        )
        from omnigent.process_logging import data_dir

        if uses_own_chrome():
            return _CHROME_BROWSER_EXTERNAL
        if await asyncio.to_thread(find_chrome_binary) is None:
            return CHROME_NOT_INSTALLED
        chrome_browser = self._new_chrome_browser(data_dir())
        try:
            await asyncio.to_thread(chrome_browser.prepare)
        except ChromeProfileInUseError as exc:
            return str(exc)
        except OSError as exc:
            _logger.exception("Could not prepare the host-owned Chrome")
            return f"The host couldn't start its Chrome: {exc}"
        self._attach_chrome_browser(chrome_browser)
        try:
            await self._run_chrome_browser()
            # Chrome starts in the background; a first launch that fails is a failed turn-on.
            # A slower one keeps going, and the tab shows how it ends.
            launch_error = await chrome_browser.first_launch_error(_CHROME_BROWSER_FIRST_LAUNCH_S)
        except Exception as exc:
            _logger.exception("Could not start the host-owned Chrome")
            launch_error = f"The host couldn't start its Chrome: {exc}"
        if launch_error is not None:
            # The start's own failure is what the owner needs to see, whatever the rollback does.
            with contextlib.suppress(Exception):
                await self._turn_chrome_browser_off()
            return launch_error
        _print_host_status(f"Chrome browser: host-owned Chrome on {chrome_browser.cdp_url}")
        return None

    async def _turn_chrome_browser_off(self, *, must_record: bool = False) -> str | None:
        """Stop the host-owned Chrome; every runner then shows no Chrome browser.

        :param must_record: Leave Chrome running, and say why, when the off marker
            runners check can't be written; otherwise stop it anyway.
        :returns: Why Chrome was left running, or ``None`` once it's stopped.
        """
        from omnigent.host import crash_reporting
        from omnigent.runner.chrome_browser_state import record_host_chrome_turned_off

        chrome_browser = self._chrome_browser
        setup, copier = self._chrome_profile_setup, self._chrome_sign_in_copier
        if chrome_browser is None:
            return None
        # Before the first await, so no setup, reset or copy starts while Chrome stops.
        self._chrome_profile_setup = None
        self._chrome_sign_in_copier = None
        # First: runners launched while Chrome ran keep its address, and only this marker
        # tells them it's gone.
        try:
            await asyncio.to_thread(record_host_chrome_turned_off, chrome_browser.state_file, True)
        except OSError as exc:
            _logger.warning("Could not record that the host's Chrome is off", exc_info=True)
            if must_record:
                self._chrome_profile_setup, self._chrome_sign_in_copier = setup, copier
                return (
                    "The host couldn't record that its Chrome is off for running sessions, "
                    f"so it left Chrome on: {exc}"
                )
        if setup is not None:
            with contextlib.suppress(Exception):
                await setup.close()
        await chrome_browser.stop()
        # Only once Chrome has stopped: a cancelled or failed stop leaves it attached, so the
        # host's shutdown, its stop signal and the orphan reaper still see it.
        crash_reporting.set_signal_exit_callback(None)
        self._chrome_browser = None
        _print_host_status("Chrome browser: host-owned Chrome turned off")
        return None

    async def _handle_chrome_browser_config(
        self, frame: HostChromeBrowserConfigFrame
    ) -> HostChromeBrowserConfigResultFrame:
        """Read whether the host runs its own Chrome, or turn it on or off and save that."""
        from omnigent.host.chrome_browser_host import (
            chrome_browser_enabled,
            save_chrome_browser_enabled,
        )
        from omnigent.runner.chrome_browser import configured_cdp_url

        config_file = self._chrome_browser_config_file()

        async def result(
            status: str, error: str | None = None
        ) -> HostChromeBrowserConfigResultFrame:
            # Only the config.yaml read blocks; the rest is the host's own state.
            saved = await asyncio.to_thread(chrome_browser_enabled, config_file)
            chrome_browser = self._chrome_browser
            return HostChromeBrowserConfigResultFrame(
                request_id=frame.request_id,
                status=status,
                enabled=chrome_browser is not None,
                saved=saved,
                requested_by_flag=self._chrome_browser_requested,
                external=chrome_browser is None and configured_cdp_url() is not None,
                error=error,
            )

        # A read doesn't wait for a switch in progress, which may take a while to start Chrome.
        if not frame.save:
            return await result("ok")
        async with self._chrome_browser_switch_lock:
            if frame.enabled and self._chrome_browser is None:
                error = await self._turn_chrome_browser_on()
                if error is not None:
                    return await result("unavailable", error)
            elif not frame.enabled and self._chrome_browser is not None:
                setup, copier = self._chrome_profile_setup, self._chrome_sign_in_copier
                if (setup is not None and setup.busy) or (copier is not None and copier.copying):
                    return await result(
                        "busy",
                        "Browser setup, a reset or a sign-in copy is running. Try again when "
                        "it finishes.",
                    )
                error = await self._turn_chrome_browser_off(must_record=True)
                if error is not None:
                    return await result("failed", error)
            async with self._host_config_save_lock:
                try:
                    await asyncio.to_thread(
                        save_chrome_browser_enabled, config_file, frame.enabled
                    )
                except (OSError, yaml.YAMLError, ValueError):
                    _logger.warning("Could not save the Chrome browser setting")
                    return await result(
                        "failed",
                        "The Chrome browser changed, but the host couldn't save it to its "
                        "config.yaml, so it won't last a restart.",
                    )
            return await result("ok")

    def _chrome_profile_setups(self) -> list[ChromeBrowserProfileSetup]:
        """The server's profile setup setting, the host's saved one, then its env's."""
        candidates = [
            parse_profile_setup(self._chrome_profile_setup_json)
            if self._chrome_profile_setup_json is not None
            else None,
            self._saved_chrome_profile_setup,
            configured_profile_setup(),
        ]
        return [setting for setting in candidates if setting is not None]

    def _current_chrome_profile_setup(self) -> ChromeBrowserProfileSetup | None:
        """The first profile setup setting with a sign-in start page.

        A setting that only lists sites to copy doesn't replace a guided one below it.
        """
        return next(
            (setting for setting in self._chrome_profile_setups() if setting.guides_sign_in),
            None,
        )

    def _current_copy_sign_in_domains(self) -> tuple[str, ...]:
        """The copy sites of the first profile setup setting that lists any."""
        return next(
            (
                tuple(setting.copy_sign_in_domains)
                for setting in self._chrome_profile_setups()
                if setting.copy_sign_in_domains
            ),
            (),
        )

    async def _handle_chrome_profile_setup_config(
        self, frame: HostChromeProfileSetupConfigFrame
    ) -> HostChromeProfileSetupConfigResultFrame:
        """Read or save the host's own profile setup setting, for runners started afterwards."""
        from omnigent.config import global_config_path
        from omnigent.host.chrome_browser_host import save_profile_setup

        if frame.save:
            try:
                setting = (
                    None
                    if frame.profile_setup is None
                    else ChromeBrowserProfileSetup.model_validate(frame.profile_setup)
                )
            except ValidationError as exc:
                return HostChromeProfileSetupConfigResultFrame(
                    request_id=frame.request_id,
                    status="invalid",
                    error=profile_setup_error(exc),
                )
            # One save at a time, so the file and the value runners get always agree.
            async with self._host_config_save_lock:
                try:
                    await asyncio.to_thread(save_profile_setup, global_config_path(), setting)
                except (OSError, yaml.YAMLError, ValueError):
                    _logger.warning("Could not save the Chrome browser profile setup setting")
                    return HostChromeProfileSetupConfigResultFrame(
                        request_id=frame.request_id,
                        status="failed",
                        error="The host couldn't read or save its config.yaml.",
                    )
                self._saved_chrome_profile_setup = setting
        saved = self._saved_chrome_profile_setup
        environment = configured_profile_setup()
        return HostChromeProfileSetupConfigResultFrame(
            request_id=frame.request_id,
            status="ok",
            profile_setup=saved.to_json_object() if saved is not None else None,
            environment=environment.to_json_object() if environment is not None else None,
        )

    async def _report_chrome_profile_setup(self, outcome: SetupOutcome) -> None:
        """Tell the connected server how a Chrome browser setup ended."""
        ws = self._ws
        if ws is None:
            return
        await self._send_text(
            ws,
            self._encode_frame(
                HostChromeProfileSetupCompletedFrame(
                    setup_id=outcome.setup_id,
                    success=outcome.success,
                    reason=outcome.reason,
                    message=outcome.message,
                )
            ),
        )

    async def _handle_chrome_profile_frame(
        self,
        frame: HostChromeProfileSetupFrame
        | HostChromeProfileSetupCancelFrame
        | HostChromeProfileSetupStatusFrame
        | HostChromeProfileResetFrame,
    ) -> (
        HostChromeProfileSetupResultFrame
        | HostChromeProfileSetupCancelResultFrame
        | HostChromeProfileSetupStatusResultFrame
        | HostChromeProfileResetResultFrame
    ):
        """Start, cancel, report or reset the host-owned Chrome's profile setup."""
        setup = self._chrome_profile_setup
        unavailable = (
            "This host doesn't own its Chrome, so it can't set the browser up. Turn on "
            "Run a Chrome browser on this host in Settings > General > Chrome browser (or "
            "start the host with `omnigent host --chrome-browser`), or sign your own Chrome "
            "in by hand."
        )
        if isinstance(frame, HostChromeProfileSetupFrame):
            if setup is None:
                return HostChromeProfileSetupResultFrame(
                    request_id=frame.request_id, status="unavailable", error=unavailable
                )
            started = await setup.start(
                frame.setup_id, frame.session_id, start_url=frame.start_url
            )
            return HostChromeProfileSetupResultFrame(
                request_id=frame.request_id,
                status=started.status,
                setup_id=started.setup_id,
                error=started.error,
                close_when_done=started.close_when_done,
            )
        if isinstance(frame, HostChromeProfileSetupStatusFrame):
            if setup is None:
                return HostChromeProfileSetupStatusResultFrame(
                    request_id=frame.request_id, status="unavailable", error=unavailable
                )
            running_id, state = await asyncio.to_thread(setup.status)
            return HostChromeProfileSetupStatusResultFrame(
                request_id=frame.request_id,
                status="ok",
                setup_id=running_id,
                state=state.setup.state,
                started_by_session=state.setup.started_by_session,
                message=state.setup.message,
                setup_completed_at=state.setup_completed_at,
                sign_in_available=await asyncio.to_thread(setup.sign_in_available),
            )
        if isinstance(frame, HostChromeProfileSetupCancelFrame):
            if setup is None or not await setup.cancel(frame.setup_id):
                return HostChromeProfileSetupCancelResultFrame(
                    request_id=frame.request_id,
                    status="not_found",
                    error="No browser setup is running.",
                )
            return HostChromeProfileSetupCancelResultFrame(
                request_id=frame.request_id, status="ok"
            )
        if setup is None:
            return HostChromeProfileResetResultFrame(
                request_id=frame.request_id, status="unavailable", error=unavailable
            )
        status, error = await setup.reset(frame.session_id)
        return HostChromeProfileResetResultFrame(
            request_id=frame.request_id, status=status, error=error
        )

    async def _handle_chrome_copy_sign_ins(
        self, frame: HostChromeCopySignInsFrame
    ) -> HostChromeCopySignInsResultFrame:
        """Copy the owner's cookies from their everyday Chrome, or preview the copy."""
        copier = self._chrome_sign_in_copier
        if copier is None:
            return HostChromeCopySignInsResultFrame(
                request_id=frame.request_id,
                status="unavailable",
                error=(
                    "This host doesn't own its Chrome, so it can't copy cookies into it. Turn "
                    "host-owned Chrome on with `omnigent host --chrome-browser`."
                ),
            )
        result = await (
            copier.preview()
            if frame.preview
            else copier.copy(frame.session_id, frame.domains, all_sites=frame.all_sites)
        )
        return HostChromeCopySignInsResultFrame(
            request_id=frame.request_id,
            status=result.status,
            error=result.error,
            reason=result.reason,
            copied=result.copied,
            domains=list(result.domains),
            domains_copied=list(result.domains_copied),
            domains_without_cookies=list(result.domains_without_cookies),
            domains_rejected=list(result.domains_rejected),
            skipped=result.skipped,
            source_profile=result.source_profile,
            sites_total=result.sites_total,
            sites_copied_total=result.sites_copied_total,
        )

    async def _cancel_all_harness_logins(self) -> None:
        """Terminate device-login processes when their owning tunnel ends."""
        active_logins = list(self._active_harness_logins.values())
        self._active_harness_logins.clear()
        for active in active_logins:
            if active.vendor_login_id is not None:
                with contextlib.suppress(Exception):
                    await active.session.cancel(active.vendor_login_id)
            active.task.cancel()
        for active in active_logins:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await active.task
            await active.session.close()

    @staticmethod
    def _fresh_harness_state() -> tuple[dict[str, HarnessAvailability], None]:
        """Return readiness immediately; account probes are async and bounded."""
        return configured_harness_map(), None

    def _handle_store_secret(self, frame: HostStoreSecretFrame) -> HostStoreSecretResultFrame:
        """Handle a ``host.store_secret`` request from the server.

        Writes a harness provider credential on THIS host via the same
        non-interactive core (:func:`store_harness_credential` /
        :func:`adopt_env_credential`) the ``omnigent setup`` wizard's
        "add a key / gateway" path uses — the secret goes to the OS keychain
        (else ``~/.omnigent/secrets.json``) and ``config.yaml`` gets a
        ``providers:`` entry referencing it, never the raw secret. Then it
        recomputes readiness so the result frame flips the badge (yellow →
        green) without a reconnect.

        The ``ui_install_key`` guard re-checks the allowlist as defence in depth
        against a spoofed frame — only the UI-auth families (Claude/Codex/Pi)
        can drive the writer. The secret is never logged. Runs off the event
        loop (keychain / file I/O).

        :param frame: The store-secret request. ``frame.harness`` is a UI
            harness id; ``frame.kind`` is ``"key"`` / ``"gateway"`` / ``"adopt"``.
        :returns: Result with ``status`` ``"ok"``/``"failed"``, refreshed
            readiness on success, and a non-secret reason on failure.
        """
        # Resolve the harness to a provider family, re-checking the allowlist.
        # claude→anthropic, codex→openai; pi consumes both and prefers anthropic
        # (its first fallback family), so a typed pi key lands on anthropic.
        install_key = ui_install_key(frame.harness)
        family = {
            ANTHROPIC_FAMILY: ANTHROPIC_FAMILY,
            OPENAI_FAMILY: OPENAI_FAMILY,
            "pi": ANTHROPIC_FAMILY,
        }.get(install_key or "")
        if family is None:
            return HostStoreSecretResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"harness {frame.harness!r} is not configurable from the UI",
            )

        if frame.kind == "adopt":
            if not frame.env_var:
                return HostStoreSecretResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error="adopt requires an env_var",
                )
            # Adopt ONLY a credential the host actually detected, and under its
            # OWN family. Requiring a match in detect_adoptable_credentials()
            # enforces the adopt boundary server-side (the raw API is owner-authz'd
            # but otherwise unvalidated): without it a caller could name any set
            # env var — a DB password, an unrelated secret — and have it persisted
            # as a provider credential and sent to the vendor endpoint as auth.
            # Using the detected family (not the harness default) also keeps a
            # cross-family pick correct: pi consumes both anthropic + openai, so a
            # detected $OPENAI_API_KEY adopted for pi lands on openai, not
            # anthropic's endpoint.
            detected_family = next(
                (d.family for d in detect_adoptable_credentials() if d.env_var == frame.env_var),
                None,
            )
            if detected_family is None:
                return HostStoreSecretResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error=f"{frame.env_var} is not an adoptable credential on this host",
                )
            result = adopt_env_credential(family=detected_family, env_var=frame.env_var)
        elif frame.kind in ("key", "gateway"):
            result = store_harness_credential(
                family=family,
                kind=cast(Literal["key", "gateway"], frame.kind),
                secret=frame.secret_value or "",
                base_url=frame.base_url,
                default_model=frame.default_model,
                wire_api=frame.wire_api,
            )
        else:
            return HostStoreSecretResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"unknown credential kind {frame.kind!r}",
            )

        if not result.stored:
            return HostStoreSecretResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=result.reason or "could not write the credential",
            )
        # Deliberately log only the non-secret entry name, never the secret.
        _logger.info(
            "Wrote %s credential for %s (family %s) via UI request",
            frame.kind,
            frame.harness,
            family,
        )
        configured, accounts = self._fresh_harness_state()
        return HostStoreSecretResultFrame(
            request_id=frame.request_id,
            status="ok",
            configured_harnesses=configured,
            harness_accounts=accounts,
            gateway_inference=gateway_inference_map(),
        )

    def _handle_detect_credentials(
        self, frame: HostDetectCredentialsFrame
    ) -> HostDetectCredentialsResultFrame:
        """Handle a ``host.detect_credentials`` request from the server.

        Returns the adoptable credentials already on this host as NON-secret
        descriptors (family + source label + env var name) so the UI can offer
        a one-click "adopt". Never reads or returns a secret value; never raises
        (a detection failure yields an empty list).

        :param frame: The detect request (carries only a request id).
        :returns: Result frame with the non-secret credential descriptors.
        """
        detected = detect_adoptable_credentials()
        return HostDetectCredentialsResultFrame(
            request_id=frame.request_id,
            credentials=[
                {"family": d.family, "source": d.source, "env_var": d.env_var} for d in detected
            ],
        )

    def _bind_workspace_socket(self) -> WorkspaceSocketBinding | None:
        """Bind the direct workspace socket when its extra is installed, else ``None``.

        The server's ``workspace_direct_access`` decides whether anyone gets a
        token for it; without one, every call is refused.
        """
        from omnigent.host.workspace_binding import bind_workspace_socket, workspace_api_installed

        if not workspace_api_installed():
            _logger.debug("No `omnigent[workspace-api]`; the workspace socket is off")
            return None
        return bind_workspace_socket()

    async def _serve_workspace_socket(self, binding: WorkspaceSocketBinding) -> None:
        """Serve the bound workspace socket; a failure withdraws it from later hellos."""
        listener: WorkspaceSocket | None = None
        try:
            # The service's imports take a few hundred ms; keep them off the loop.
            service = await asyncio.to_thread(
                importlib.import_module, "omnigent.host.workspace_service"
            )
            listener = await service.start_workspace_socket(
                self._workspace_reader, host_id=self._identity.host_id, binding=binding
            )
        except asyncio.CancelledError:
            binding.discard()
            raise
        except Exception:
            _logger.warning(
                "Workspace socket failed to start; direct access is off", exc_info=True
            )
        if listener is None:
            binding.discard()
            self._workspace_binding = None
        self._workspace_socket = listener

    async def _warm_up_after_first_dial(self) -> None:
        """Give the first dial a head start, then begin discovery and optional warm-up."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                self._first_dial_settled.wait(), timeout=_FIRST_DIAL_WARMUP_MAX_WAIT_S
            )
        # Discovery runs whether or not the server is reachable, so the next
        # hello can carry its result.
        self._start_capability_discovery()
        await self._wait_for_credential_setup()
        await self._give_first_runner_a_head_start()
        # The probes' imports take a few hundred ms; load them off the loop so
        # a launch that follows registration is not stuck behind them.
        with contextlib.suppress(Exception):
            await asyncio.to_thread(_import_model_probe_modules)
        # Prewarm model listings once per host lifetime; reconnects keep the result.
        self._ensure_model_options_prewarm()
        binding = self._workspace_binding
        if binding is not None and self._workspace_socket_task is None:
            self._workspace_socket_task = asyncio.create_task(
                self._serve_workspace_socket(binding), name="host-workspace-socket-start"
            )

    async def _wait_for_dial_gate(self) -> None:
        """Wait for the launcher's workspace gate before the first dial.

        :raises HostConnectError: When the launcher abandoned the launch or
            never opened the gate, so the host exits instead of idling.
        """
        if self._dial_gate_passed:
            return
        if not _dial_gate_open():
            _print_host_status("Waiting for the workspace to be ready before connecting.")
            deadline = time.monotonic() + _DIAL_GATE_MAX_WAIT_S
            while not _dial_gate_open():
                if self._lifecycle_lost.is_set():
                    return
                if time.monotonic() >= deadline:
                    raise HostConnectError("The launcher never reported the workspace ready.")
                await asyncio.sleep(_DIAL_GATE_POLL_S)
        if _dial_gate_abandoned():
            raise HostConnectError("The launcher could not prepare the workspace.")
        self._dial_gate_passed = True

    async def _give_first_runner_a_head_start(self) -> None:
        """Wait, bounded and once, for a server-launched host's first runner to connect."""
        from omnigent.host.identity import HOST_TOKEN_ENV_VAR

        if self._first_runner_head_start_given or not os.environ.get(HOST_TOKEN_ENV_VAR):
            return
        loop = asyncio.get_running_loop()
        started = loop.time()
        while (waited := loop.time() - started) < _FIRST_RUNNER_HEAD_START_MAX_S:
            markers = [
                handle.connect_marker
                for handle in self._runners.values()
                if handle.connect_marker is not None
            ]
            if markers:
                if await asyncio.to_thread(_any_path_exists, markers):
                    break
            elif not self._pending_runner_launches and waited >= _FIRST_LAUNCH_ARRIVAL_WAIT_S:
                break
            await asyncio.sleep(_FIRST_RUNNER_HEAD_START_POLL_S)
        self._first_runner_head_start_given = True

    def _workspace_reader(self, workspace: str) -> WorkspaceReader:
        """Return the cached reader for an existing workspace directory.

        Shared by tunnel fs requests and the direct workspace socket, so both
        reuse one reader (and its change registry) per workspace. Blocking:
        call it from a worker thread.

        :param workspace: Expanded workspace path, e.g. ``"/home/me/project"``.
        :returns: The workspace's reader.
        """
        from omnigent.runtime.filesystem_registry import detect_git_root
        from omnigent.workspace_fs import WorkspaceReader

        # A workspace can gain or lose its .git while the host is running.
        repo_root = detect_git_root(Path(workspace))
        with self._fs_readers_lock:
            cached = self._fs_readers.get(workspace)
            if cached is None or cached[0] != repo_root:
                cached = (repo_root, WorkspaceReader(Path(workspace)))
                self._fs_readers[workspace] = cached
                while len(self._fs_readers) > _FS_READER_CACHE_SIZE:
                    self._fs_readers.popitem(last=False)
            self._fs_readers.move_to_end(workspace)
            return cached[1]

    def _handle_fs_request(self, frame: HostFsRequestFrame) -> HostFsResultFrame:
        """Serve a read-only workspace filesystem request from the host.

        Runs :class:`omnigent.workspace_fs.WorkspaceReader` against the
        session's workspace so the web UI's file and GitHub panels keep
        working when the runner is offline but the host still holds the
        workspace on disk. Read-only and confined to the workspace root; it
        never writes, but does run read-only ``git`` (status/show/diff) and,
        for the GitHub ops, the developer's own ``gh`` CLI. Called inside a
        worker thread by the dispatcher because that work can block.

        :param frame: The fs request frame (op + workspace + params).
        :returns: A result frame with the runner-shaped payload, or an
            error frame mirroring the status the runner would return.
        """
        from pathlib import Path

        from omnigent.workspace_fs import WorkspaceReaderError, read_repository_branches

        try:
            expanded = os.path.expanduser(frame.workspace)
        except (TypeError, ValueError) as exc:
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=400,
                error_code="invalid_workspace",
                error=f"workspace path expansion failed: {exc}",
            )
        params = frame.params or {}
        # An absolute file target: root the reader at its parent and read the file by name.
        if frame.op == "list_or_read" and not params.get("path") and os.path.isfile(expanded):
            params = {**params, "path": os.path.basename(expanded)}
            expanded = os.path.dirname(expanded)
        if not os.path.isdir(expanded):
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=404,
                error_code="not_found",
                error="workspace directory does not exist on host",
            )

        from omnigent.runner import pr_resource

        try:
            if frame.op == "repository_branches":
                payload = read_repository_branches(
                    Path(expanded), cast("list[dict[str, str]]", params["repositories"])
                )
            else:
                reader = self._workspace_reader(expanded)
                with (
                    pr_resource.server_tracking(
                        params.get("server_tracked"), params.get("default_pr_url")
                    ),
                    pr_resource.github_read_budget_scope(
                        params.get("github_read_budget"), params.get("github_etag_reads")
                    ),
                ):
                    payload = self._dispatch_fs_op(reader, frame.op, frame.session_id, params)
        except WorkspaceReaderError as exc:
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=exc.status,
                error_code=exc.code,
                error=exc.message,
            )
        except ValueError as exc:
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=400,
                error_code="invalid_request",
                error=str(exc),
            )
        except Exception as exc:
            _logger.exception("host fs_request op %r failed", frame.op)
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=500,
                error_code="fs_read_failed",
                error=str(exc),
            )
        return HostFsResultFrame(
            request_id=frame.request_id,
            status="ok",
            payload=payload,
        )

    def _handle_skills(self, frame: HostSkillsFrame) -> HostSkillsResultFrame:
        """Discover directory or session skills in a worker thread."""
        from pathlib import Path

        started = time.monotonic()
        try:
            if not frame.path or "\x00" in frame.path:
                raise ValueError("path must be an absolute or tilde-prefixed directory")
            root = Path(frame.path).expanduser()
            if not root.is_absolute():
                raise ValueError("path must be an absolute or tilde-prefixed directory")
            if not root.is_dir():
                return HostSkillsResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error_code="not_directory",
                    error="skill discovery directory does not exist on host or is not a directory",
                )
            root = root.resolve()
        except (ValueError, RuntimeError) as exc:
            return HostSkillsResultFrame(
                request_id=frame.request_id,
                status="failed",
                error_code="invalid_path",
                error=str(exc),
            )
        except OSError as exc:
            return HostSkillsResultFrame(
                request_id=frame.request_id,
                status="failed",
                error_code="discovery_failed",
                error=str(exc),
            )

        deadline_token = _skills_answer_deadline.set(started + _SKILLS_ANSWER_BUDGET_S)
        try:
            warnings: list[str] = []
            skills = self._skill_discovery.discover(frame, root, warnings=warnings)
            return HostSkillsResultFrame(
                request_id=frame.request_id,
                status="ok",
                skills=skills,
                session_id=frame.session_id,
                agent_id=frame.agent_id,
                warnings=warnings,
            )
        except Exception as exc:
            _logger.exception(
                "Skill discovery failed for %r",
                frame.harness,
                extra=debug_event(
                    "host_skill_discovery_failed",
                    session_id=frame.session_id,
                    request_id=frame.request_id,
                    host_id=self._identity.host_id,
                    harness=frame.harness,
                    discovery_scope="session" if frame.session_id is not None else "directory",
                    error_type=type(exc).__name__,
                    http_status=(
                        exc.response.status_code
                        if isinstance(exc, httpx.HTTPStatusError)
                        else None
                    ),
                    errno=exc.errno if isinstance(exc, OSError) else None,
                ),
            )
            if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                return HostSkillsResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error_code="rate_limited",
                    error="the server is rate limiting this host; try again shortly",
                )
            return HostSkillsResultFrame(
                request_id=frame.request_id,
                status="failed",
                error_code="discovery_failed",
                error="skill discovery failed; see the host log",
            )
        finally:
            _skills_answer_deadline.reset(deadline_token)

    def _handle_harness_startup(
        self, frame: HostHarnessStartupFrame
    ) -> HostHarnessStartupResultFrame:
        """Read launch metadata locally, keeping config values off the tunnel."""
        from omnigent.host.harness_startup import describe_harness_startup

        try:
            return HostHarnessStartupResultFrame(
                frame.request_id, describe_harness_startup(frame.harness)
            )
        except Exception:
            _logger.exception("Harness launch settings failed")
            return HostHarnessStartupResultFrame(frame.request_id)

    def _handle_mcp_servers(self, frame: HostMcpServersFrame) -> HostMcpServersResultFrame:
        """List user-level MCP servers in a worker thread."""
        try:
            servers = self._mcp_inventory.discover()
        except Exception:
            _logger.exception("MCP inventory failed")
            return HostMcpServersResultFrame(
                request_id=frame.request_id,
                status="failed",
                error="MCP inventory failed; see the host log",
            )
        return HostMcpServersResultFrame(
            request_id=frame.request_id, status="ok", mcp_servers=servers
        )

    def _handle_plugins(self, frame: HostPluginsFrame) -> HostPluginsResultFrame:
        """Read installed plugin metadata off the event loop."""
        from omnigent.host.plugins import discover_plugins

        try:
            plugins = discover_plugins()
        except Exception:  # noqa: BLE001 — do not log host file contents
            return HostPluginsResultFrame(
                request_id=frame.request_id, status="failed", error="plugin inventory failed"
            )
        return HostPluginsResultFrame(request_id=frame.request_id, status="ok", plugins=plugins)

    def _handle_skill_content(self, frame: HostSkillContentFrame) -> HostSkillContentResultFrame:
        from omnigent.host.skill_content import read_skill_content

        try:
            skill = read_skill_content(frame.harness, frame.name, source_id=frame.source_id)
        except Exception:  # noqa: BLE001 — file contents must never enter exception logs
            return HostSkillContentResultFrame(
                request_id=frame.request_id,
                status="failed",
                error="skill content lookup failed",
            )
        return HostSkillContentResultFrame(request_id=frame.request_id, status="ok", skill=skill)

    def _handle_set_mcp_server_enabled(
        self, frame: HostSetMcpServerEnabledFrame
    ) -> HostSetMcpServerEnabledResultFrame:
        from omnigent.host.mcp_inventory import configured_mcp_servers, find_configured_server
        from omnigent.mcp_disabled_servers import (
            HARNESS_EXECUTORS,
            DisabledServerWriteError,
            ServerKey,
            set_disabled,
        )

        def rejected(message: str) -> HostSetMcpServerEnabledResultFrame:
            return HostSetMcpServerEnabledResultFrame(
                frame.request_id, "failed", error=message, error_code="invalid_server"
            )

        if frame.harness not in HARNESS_EXECUTORS or frame.server == "omnigent":
            return rejected("This MCP server cannot be toggled")
        servers = configured_mcp_servers()
        if any(
            server.summary["harness"] == frame.harness
            and server.summary["name"] == frame.server
            and server.summary.get("managed") == "true"
            for server in servers
        ):
            return rejected("Managed MCP servers cannot be toggled")
        try:
            server = find_configured_server(
                frame.harness, frame.server, frame.plugin, frame.source_id, servers=servers
            )
        except LookupError:
            return rejected("MCP server no longer exists or its source changed; refresh inventory")
        try:
            set_disabled(ServerKey(frame.harness, frame.server, frame.plugin), not frame.enabled)
        except DisabledServerWriteError as exc:
            return HostSetMcpServerEnabledResultFrame(
                frame.request_id,
                "failed",
                error=str(exc),
                error_code="io" if exc.code == "io" else "invalid_server",
            )
        summary = {**server.summary, "enabled": str(frame.enabled).lower(), "locked": "false"}
        return HostSetMcpServerEnabledResultFrame(frame.request_id, "ok", server=summary)

    async def _handle_mcp_tools(self, frame: HostMcpToolsFrame) -> HostMcpToolsResultFrame:
        if self._mcp_tools is None:
            from omnigent.host.mcp_tools import HostMcpTools

            self._mcp_tools = HostMcpTools()
        try:
            result = await self._mcp_tools.probe(
                frame.harness, frame.server, frame.plugin, frame.source_id
            )
        except BlockingIOError:
            return HostMcpToolsResultFrame(request_id=frame.request_id, status="busy")
        except Exception:  # noqa: BLE001 — transport failures must not expose private config
            return HostMcpToolsResultFrame(
                request_id=frame.request_id, status="failed", error="MCP tools lookup failed"
            )
        return HostMcpToolsResultFrame(request_id=frame.request_id, status="ok", **result)

    def _fetch_skill_bundle(self, frame: HostSkillsFrame) -> httpx.Response:
        """Read the bound session bundle using this host's existing credentials."""
        from urllib.parse import quote

        from omnigent.automations_availability import (
            ACCEPTED_TOOL_GROUPS_HEADER,
            NEGOTIATED_TOOL_GROUPS,
        )
        from omnigent.util.http_retry import parse_retry_after, retry_wait_seconds

        path = quote(frame.session_id or "", safe="")

        def read(timeout: float) -> httpx.Response:
            return httpx.get(
                f"{self._server_url}/v1/sessions/{path}/agent/contents",
                # This host parses every tool group, so it reads the bundle as written.
                headers={
                    **self._build_connect_headers(),
                    ACCEPTED_TOOL_GROUPS_HEADER: ",".join(sorted(NEGOTIATED_TOOL_GROUPS)),
                },
                timeout=timeout,
                # httpx's default context reads SSL_CERT_FILE eagerly and fails on a
                # deleted bundle; verify like the host tunnel does instead.
                verify=client_ssl_context(),
            )

        # A rate limiter refuses before the server reads anything, so wait a short limit
        # out, Retry-After first. Waits and reads all end by the request's deadline.
        deadline = _skills_answer_deadline.get()
        if deadline is None:
            deadline = time.monotonic() + _SKILLS_ANSWER_BUDGET_S
        backoff = _RATE_LIMIT_BACKOFF_BASE_S
        while True:
            left = deadline - time.monotonic()
            timeout = min(_SKILL_BUNDLE_READ_TIMEOUT_S, max(left, _SKILL_BUNDLE_MIN_READ_S))
            response = read(timeout)
            if response.status_code != 429:
                return response
            # Wait only if a read still fits after the wait.
            room = deadline - time.monotonic() - _SKILL_BUNDLE_MIN_READ_S
            hint = parse_retry_after(response.headers.get("retry-after")) or 0.0
            if room <= 0 or hint > room:
                return response
            time.sleep(min(retry_wait_seconds(response, backoff=backoff, max_hint=room), room))
            backoff *= 2

    async def _prewarm_model_options(self) -> bool:
        """
        Fill the on-disk model catalogs for the probing harnesses at boot.

        Runs both harness probes CONCURRENTLY, as detached background work —
        nothing (the tunnel, registration, readiness reporting, launches)
        ever waits on this. A picker request racing the boot probe joins the
        same single-flight probe through the shared store instead of
        starting a second one.

        :returns: Whether both catalogs were available. Probe failures are
            absorbed by the probe wrappers.
        """
        results = await asyncio.gather(
            self._probed_codex_model_options(),
            self._probed_claude_model_options(),
            return_exceptions=True,
        )
        return all(
            result is not None and not isinstance(result, BaseException) for result in results
        )

    def _ensure_model_options_prewarm(self) -> None:
        """Start or retry the host-owned catalog prewarm when needed."""
        task = self._model_options_prewarm_task
        if task is not None:
            if not task.done():
                return
            with contextlib.suppress(asyncio.CancelledError, Exception):
                if task.result():
                    return
        self._model_options_prewarm_task = asyncio.create_task(
            self._prewarm_model_options(), name="host-model-options-prewarm"
        )

    async def _probed_codex_model_options(self) -> ModelOptionsResult | None:
        """
        Store-backed harness-truth Codex listing, or ``None`` on failure.

        Every launch shape is answered from the shared on-disk catalog
        (probed from the configured Codex binary on a miss). There is no
        curated fallback: no catalog means an honest empty answer.

        :returns: The catalog listing, or ``None`` when unavailable.
        """
        from omnigent.harnesses.codex_native.app_server import codex_launch_catalog

        try:
            rows = await codex_launch_catalog()
        except Exception:  # no catalog, never a crash
            _logger.warning("Codex model catalog unavailable", exc_info=True)
            return None
        if rows is None:
            return None
        routable = [row["id"] for row in rows if isinstance(row.get("id"), str) and row["id"]]
        return ModelOptionsResult(models=rows, routable_models=routable)

    async def _probed_claude_model_options(self) -> ModelOptionsResult | None:
        """
        Store-backed harness-truth Claude listing, or ``None`` on failure.

        The shared catalog is keyed by the resolved launch config's
        fingerprint — the same file the runner reads at launch and serves in
        the session gear, so the pre-launch picker and the session cannot
        drift.

        :returns: The catalog listing, or ``None`` when unavailable.
        """
        from omnigent.harnesses.claude_native.main import (
            PRELAUNCH_LIVE_DISCOVERY_MAX_AGE_S,
            claude_launch_catalog,
            resolve_native_claude_config,
            reusing_live_claude_discovery,
        )

        def _resolve_prelaunch_config():
            # The picker polls; a recent live model discovery answers it.
            with reusing_live_claude_discovery(PRELAUNCH_LIVE_DISCOVERY_MAX_AGE_S):
                return resolve_native_claude_config(spec=None)

        try:
            config = await asyncio.to_thread(_resolve_prelaunch_config)
            rows = await claude_launch_catalog(config)
        except Exception:  # no catalog, never a crash
            _logger.warning("Claude model catalog unavailable", exc_info=True)
            return None
        if rows is None:
            return None
        routable = list(config.routable_models) if config is not None else []
        return ModelOptionsResult(models=rows, routable_models=routable)

    async def _cursor_cli_model_catalog(
        self, list_models: Callable[[], list[CursorModelOption]]
    ) -> list[CursorModelOption]:
        """Return this host's Cursor catalog, sharing one ``cursor-agent models`` run.

        Concurrent requests wait on the same run, and a successful listing is reused for
        :data:`_CURSOR_MODEL_CATALOG_TTL_S`. A failed run raises to every waiter and isn't kept,
        so the next open tries again, e.g. right after ``cursor-agent login``.

        :param list_models: Runs the CLI and returns its model options.
        :returns: The model options, e.g. ``[{"id": "composer-2.5", ...}]``.
        """
        cached = self._cursor_model_catalog
        if cached is not None and time.monotonic() < cached[0]:
            return cached[1]
        task = self._cursor_model_catalog_task
        if task is None or task.done():
            task = asyncio.ensure_future(asyncio.to_thread(list_models))
            self._cursor_model_catalog_task = task
        # Shielded: one caller giving up must not cancel the run the others wait on.
        options = await asyncio.shield(task)
        if self._cursor_model_catalog_task is task:
            self._cursor_model_catalog = (time.monotonic() + _CURSOR_MODEL_CATALOG_TTL_S, options)
        return options

    async def _cursor_model_options_result(
        self,
        request_id: str,
        with_source: Callable[[list[dict[str, object]]], list[dict[str, object]]],
    ) -> HostModelOptionsResultFrame:
        """Preview the Cursor picker by running ``cursor-agent models`` on this host.

        Same discovery and base ids as the in-session picker; a pick is a valid ``--model``."""
        from omnigent.harnesses.cursor_native.main import list_cursor_cli_model_options

        def failed(error: str) -> HostModelOptionsResultFrame:
            return HostModelOptionsResultFrame(request_id=request_id, status="failed", error=error)

        try:
            options = await self._cursor_cli_model_catalog(list_cursor_cli_model_options)
        except click.ClickException as exc:
            # A missing optional CLI is an expected picker result, not a host fault.
            return failed(str(exc))
        except subprocess.TimeoutExpired:
            _logger.warning("Cursor model catalog timed out", exc_info=True)
            return failed("cursor-agent models timed out on this host")
        except subprocess.CalledProcessError as exc:
            _logger.warning("Cursor model catalog unavailable", exc_info=True)
            return failed(
                f"cursor-agent models exited with status {exc.returncode}; "
                "if Cursor is signed out on this host, run 'cursor-agent login'"
            )
        except Exception:
            _logger.warning("Cursor model catalog unavailable", exc_info=True)
            return failed("failed to resolve Cursor model options")
        models: list[dict[str, object]] = [dict(option) for option in options]
        return HostModelOptionsResultFrame(
            request_id=request_id,
            status="ok",
            models=with_source(models),
            routable_models=[option["id"] for option in options],
        )

    async def _handle_model_options(
        self,
        frame: HostModelOptionsFrame,
    ) -> HostModelOptionsResultFrame:
        """Resolve the launch picker catalog on the machine that will run it.

        This is a pre-launch PREVIEW of the host's ambient default
        configuration (``spec=None`` — no session exists yet, so there is no
        agent spec to pin). A session whose spec pins a different provider
        resolves its own catalog at launch, and the in-session picker
        re-reads that authoritative snapshot after bind.
        """
        harness = canonicalize_harness(frame.harness) or frame.harness
        with_source = functools.partial(_with_model_configuration_source, harness=harness)
        if harness == "codex-native":
            # Harness-truth lane: every launch shape is answered from the
            # shared catalog, probed from the configured Codex binary itself.
            # No curated fallback and no serving-endpoints listing — a probe
            # that cannot run is a failed lookup, not a successful empty catalog.
            probed = await self._probed_codex_model_options()
            if probed is not None:
                return HostModelOptionsResultFrame(
                    request_id=frame.request_id,
                    status="ok",
                    models=with_source(probed.models),
                    routable_models=probed.routable_models,
                )
            return HostModelOptionsResultFrame(
                request_id=frame.request_id,
                status="failed",
                error="the codex model probe failed — see the host log",
            )

        if harness in ("pi-native", "pi"):
            # ``pi`` is a canonical harness id (the gateway-wrapped headless
            # Pi), not an alias of ``pi-native``; both share one configured
            # inventory.
            try:
                from omnigent.harnesses.pi_native.credentials import pi_native_model_options

                pi_models = await asyncio.to_thread(pi_native_model_options)
            except Exception:  # no catalog, never a crash
                _logger.warning("Pi model catalog unavailable", exc_info=True)
                return HostModelOptionsResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error="failed to resolve Pi model options",
                )
            return HostModelOptionsResultFrame(
                request_id=frame.request_id,
                status="ok",
                models=with_source(pi_models),
            )

        if harness == "devin-native":
            # devin authenticates through its own CLI login; the host shells
            # ``devin models list`` (list_devin_cli_model_options) to preview the
            # family catalog before a session exists. Effort is a separate axis
            # the runner recombines at launch, so the families are the picker rows.
            try:
                from omnigent.harnesses.devin_native.main import list_devin_cli_model_options

                devin_models = await asyncio.to_thread(list_devin_cli_model_options)
            except click.ClickException as exc:
                # A missing optional CLI is an expected picker result, even when
                # an older client keeps requesting its catalog.
                return HostModelOptionsResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error=str(exc),
                )
            except Exception:  # no catalog, never a crash
                _logger.warning("Devin model catalog unavailable", exc_info=True)
                return HostModelOptionsResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error="failed to resolve Devin model options",
                )
            return HostModelOptionsResultFrame(
                request_id=frame.request_id,
                status="ok",
                models=with_source(devin_models),
            )

        if harness == "cursor-native":
            return await self._cursor_model_options_result(frame.request_id, with_source)

        if is_claude_sdk_harness_name(harness):
            # SDK-mode Claude is a pass-through client with no model catalog
            # of its own, so the endpoint listing IS the harness truth — the
            # ids are already in the exact spelling the SDK sends.
            try:
                from omnigent.models.model_catalog import list_models_for_worker
                from omnigent.spec.types import AgentSpec, ExecutorSpec

                sdk_spec = AgentSpec(
                    spec_version=1,
                    name="claude-sdk-prelaunch",
                    executor=ExecutorSpec(
                        type="omnigent",
                        config={"harness": "claude-sdk"},
                    ),
                )
                listing = await asyncio.to_thread(list_models_for_worker, sdk_spec, "claude-sdk")
            except Exception:
                _logger.exception("Failed to resolve pre-launch Claude SDK model options")
                return HostModelOptionsResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error="failed to resolve Claude SDK model options",
                )
            if listing.source == "cli":
                # A CLI-login listing replays the CLI-login catalog's wire ids; serve
                # its rows (display names, aliases, default) from the same launch, which
                # also refreshes a stale catalog in the background.
                from omnigent.harnesses.claude_native.main import claude_launch_catalog

                rows = await claude_launch_catalog(None)
                if rows:
                    return HostModelOptionsResultFrame(
                        request_id=frame.request_id,
                        status="ok",
                        models=with_source(rows),
                        routable_models=[model.id for model in listing.models],
                    )
            if not listing.models:
                # Subscription / CLI-login providers list nothing endpoint-side.
                # The SDK drives the claude CLI, so the CLI's own probed rows
                # (its aliases resolve inside the harness) are the truth here.
                probed = await self._probed_claude_model_options()
                if probed is not None:
                    return HostModelOptionsResultFrame(
                        request_id=frame.request_id,
                        status="ok",
                        models=with_source(probed.models),
                        routable_models=probed.routable_models,
                    )
            return HostModelOptionsResultFrame(
                request_id=frame.request_id,
                status="ok",
                models=with_source(
                    [{"id": model.id, "displayName": model.id} for model in listing.models]
                ),
                routable_models=[model.id for model in listing.models],
            )
        if harness != "claude-native":
            return HostModelOptionsResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"model options are unsupported for harness {frame.harness!r}",
            )
        probed = await self._probed_claude_model_options()
        if probed is not None:
            return HostModelOptionsResultFrame(
                request_id=frame.request_id,
                status="ok",
                models=with_source(probed.models),
                routable_models=probed.routable_models,
            )
        return HostModelOptionsResultFrame(
            request_id=frame.request_id,
            status="failed",
            error="the claude model probe failed — see the host log",
        )

    @staticmethod
    def _dispatch_fs_op(
        reader: object,
        op: str,
        session_id: str,
        params: dict[str, object],
    ) -> dict[str, object]:
        """Route an fs op to the matching :class:`WorkspaceReader` method.

        :param reader: The workspace reader bound to the workspace root.
        :param op: Operation name from the request frame.
        :param session_id: Session id forwarded to change-registry ops.
        :param params: Operation-specific arguments.
        :returns: The runner-shaped result dict.
        :raises ValueError: On an unknown op.
        """
        from typing import cast

        r = cast("WorkspaceReader", reader)
        if op == "list_or_read":
            return r.list_or_read(
                str(params.get("path", "")),
                limit=_coerce_int(params.get("limit", 20)),
                after=cast("str | None", params.get("after")),
                before=cast("str | None", params.get("before")),
                order=str(params.get("order", "desc")),
            )
        if op == "changes":
            return r.changes(session_id)
        if op == "diff":
            return r.diff(session_id, str(params.get("path", "")))
        if op == "search":
            return r.search(
                str(params.get("q", "")),
                include=cast("str | None", params.get("include")),
                exclude=cast("str | None", params.get("exclude")),
                limit=_coerce_int(params.get("limit", 500)),
            )
        if op == "github_info":
            return r.github_info(
                session_id,
                cast("str | None", params.get("pr_url")),
                # Only a server that hides them from all but the owner asks for them.
                account_rights=params.get("account_rights") is True,
            )
        if op == "github_review_threads":
            return r.github_review_threads(
                session_id,
                str(params.get("pr_url", "")),
                str(params.get("after", "")),
                str(params.get("head_sha", "")),
                str(params.get("base_sha", "")),
                # Only a server that hides them from all but the owner asks for them.
                account_rights=params.get("account_rights") is True,
            )
        if op == "github_review_thread_comments":
            return r.github_review_thread_comments(
                session_id,
                str(params.get("pr_url", "")),
                str(params.get("thread_id", "")),
                str(params.get("after", "")),
                account_rights=params.get("account_rights") is True,
            )
        if op == "github_changes":
            return r.github_changes(
                session_id,
                cast("str | None", params.get("pr_url")),
                head_sha=cast("str | None", params.get("head_sha")),
                base_sha=cast("str | None", params.get("base_sha")),
            )
        if op == "github_diff":
            return r.github_file_diff(
                cast("str | None", params.get("base")),
                str(params.get("path", "")),
                session_id=session_id,
                pr_url=cast("str | None", params.get("pr_url")),
                previous_path=cast("str | None", params.get("previous_path")),
                head_sha=cast("str | None", params.get("head_sha")),
                base_sha=cast("str | None", params.get("base_sha")),
            )
        if op == "github_pr_diff":
            return r.github_pr_diff(
                session_id,
                cast("str | None", params.get("pr_url")),
                head_sha=cast("str | None", params.get("head_sha")),
                base_sha=cast("str | None", params.get("base_sha")),
            )
        if op == "github_commits":
            return r.github_commits(
                session_id,
                cast("str | None", params.get("pr_url")),
                head_sha=cast("str | None", params.get("head_sha")),
            )
        if op == "github_commit_diff":
            return r.github_commit_diff(
                session_id,
                cast("str | None", params.get("pr_url")),
                commit_sha=cast("str | None", params.get("commit_sha")),
            )
        if op == "github_compare_diff":
            return r.github_compare_diff(
                session_id,
                cast("str | None", params.get("pr_url")),
                head_sha=cast("str | None", params.get("head_sha")),
                from_sha=cast("str | None", params.get("from_sha")),
            )
        if op == "github_labels":
            return r.github_labels(session_id, cast("str | None", params.get("pr_url")))
        if op == "github_merge_options":
            return r.github_merge_options(session_id, cast("str | None", params.get("pr_url")))
        if op == "github_reviewers":
            return r.github_reviewers(session_id, cast("str | None", params.get("pr_url")))
        raise ValueError(f"unknown fs op: {op!r}")

    def _handle_fs_write(self, frame: HostFsWriteFrame) -> HostFsResultFrame:
        """Serve a workspace-mutating op from the host (runner-offline fallback).

        Mirrors :meth:`_handle_fs_request` but for the small set of writes the
        host can serve — currently the pull request panel's account/base
        preference and PR attach/remove, which touch the host's
        ``~/.omnigent/config.yaml`` and the session's PR registry and run the git
        provider's CLI and ``git`` in the workspace. Called inside a worker
        thread by the dispatcher.

        :param frame: The write frame (op + workspace + params).
        :returns: A result frame with the refreshed payload, or an error frame.
        """
        try:
            expanded = os.path.expanduser(frame.workspace)
        except (TypeError, ValueError) as exc:
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=400,
                error_code="invalid_workspace",
                error=f"workspace path expansion failed: {exc}",
            )
        if not os.path.isdir(expanded):
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=404,
                error_code="not_found",
                error="workspace directory does not exist on host",
            )
        params = {**(frame.params or {}), "session_id": frame.session_id}
        from omnigent.runner import github_etag_reads, pr_resource

        try:
            with (
                pr_resource.server_tracking(
                    params.get("server_tracked"), params.get("default_pr_url")
                ),
                pr_resource.github_read_budget_scope(
                    params.get("github_read_budget"), params.get("github_etag_reads")
                ),
                # A write may change a pull request in ways no ETag probe sees.
                github_etag_reads.forgetting_after(),
            ):
                payload = self._dispatch_fs_write_op(expanded, frame.op, params)
        except ValueError as exc:
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=400,
                error_code="invalid_request",
                error=str(exc),
            )
        except Exception as exc:
            _logger.exception("host fs_write op %r failed", frame.op)
            return HostFsResultFrame(
                request_id=frame.request_id,
                status="error",
                error_status=500,
                error_code="fs_write_failed",
                error=str(exc),
            )
        return HostFsResultFrame(request_id=frame.request_id, status="ok", payload=payload)

    @staticmethod
    def _dispatch_fs_write_op(
        workspace: str,
        op: str,
        params: dict[str, object],
    ) -> dict[str, object]:
        """Route a write op to its handler. Writes call ``pr_resource``
        directly (not the read-only ``WorkspaceReader``).

        :raises ValueError: On an unknown op.
        """
        from typing import cast

        from omnigent.runner import pr_resource

        if op == "github_set_preference":
            return pr_resource.set_pr_preference(
                workspace,
                account=cast("str | None", params.get("account")),
                remote=cast("str | None", params.get("remote")),
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
            )
        if op == "github_prs_update":
            return pr_resource.update_session_pr(
                workspace,
                str(params["session_id"]),
                str(params["url"]),
                str(params.get("action", "attach")),
                reply=cast("str | None", params.get("reply")),
            )
        if op == "github_labels_update":
            return pr_resource.update_pr_labels(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                add=params.get("add", []),
                remove=params.get("remove", []),
            )
        if op == "github_merge":
            return pr_resource.merge_pr(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                merge_method=params.get("merge_method"),
                expected_head=params.get("expected_head"),
            )
        if op == "github_merge_as":
            return pr_resource.merge_pr_as(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                merge_method=params.get("merge_method"),
                expected_head=params.get("expected_head"),
                account=params.get("account"),
            )
        if op == "github_disable_auto_merge":
            return pr_resource.disable_pr_auto_merge(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
            )
        if op == "github_reviewers_update":
            return pr_resource.update_pr_reviewers(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                add=params.get("add", []),
                remove=params.get("remove", []),
            )
        if op == "github_review_thread_create":
            return pr_resource.create_pr_review_thread(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                body=params.get("body"),
                anchor=params.get("anchor"),
            )
        if op == "github_review_thread_reply":
            return pr_resource.reply_to_pr_review_thread(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                thread_id=str(params.get("thread_id", "")),
                body=params.get("body"),
            )
        if op == "github_comment_create":
            return pr_resource.create_pr_comment(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                body=params.get("body"),
            )
        if op == "github_details_update":
            return pr_resource.update_pr_details(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                title=params.get("title"),
                body=params.get("body"),
            )
        if op == "github_attachment_upload":
            # JSON frames carry no raw bytes, so the server sends the file base64-encoded.
            encoded = params.get("content_base64")
            try:
                content = (
                    base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
                )
            except binascii.Error as exc:
                raise ValueError("Expected base64-encoded file content") from exc
            return pr_resource.upload_pr_attachment(
                workspace,
                session_id=cast("str | None", params.get("session_id")),
                pr_url=cast("str | None", params.get("pr_url")),
                name=params.get("name"),
                content=content,
            )
        raise ValueError(f"unknown fs write op: {op!r}")

    async def _handle_create_worktree(
        self,
        frame: HostCreateWorktreeFrame,
    ) -> HostCreateWorktreeResultFrame:
        """Handle a ``host.create_worktree`` request from the server.

        Runs the blocking git work in a worker thread so the tunnel
        loop keeps servicing pings. See designs/SESSION_GIT_WORKTREE.md.

        :param frame: The create-worktree request frame.
        :returns: Result frame with the worktree path and branch on
            success, or ``status: "failed"`` with an error message.
        """
        timeout_s = (
            frame.timeout_s if frame.timeout_s is not None else _LEGACY_SERVER_CREATE_BUDGET_S
        )
        try:
            # Pause the orphan reaper: create_worktree runs git via
            # subprocess.run, whose children are direct children of this host
            # but not tracked runners — the reaper must not wait() them out
            # from under subprocess (#1782).
            with self._host_subprocess_op():
                created = await asyncio.to_thread(
                    create_worktree,
                    repo_path=frame.repo_path,
                    branch_name=frame.branch_name,
                    base_branch=frame.base_branch,
                    existing_branch=frame.existing_branch,
                    timeout_s=timeout_s,
                )
        except WorktreeError as exc:
            return HostCreateWorktreeResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=exc.message,
            )
        except OSError as exc:
            # Reply so the server does not wait out its whole create bound.
            _logger.warning("Could not create worktree from %s", frame.repo_path, exc_info=True)
            return HostCreateWorktreeResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"host filesystem error: {exc}",
            )
        except Exception as exc:
            # Any other crash must still answer, or the server waits out its whole bound.
            _logger.exception("Worktree creation crashed for %s", frame.repo_path)
            return HostCreateWorktreeResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=f"worktree creation crashed on the host ({type(exc).__name__})",
            )
        _logger.info(
            "Created worktree %s (branch %s) from %s",
            created.worktree_path,
            created.branch,
            frame.repo_path,
        )
        return HostCreateWorktreeResultFrame(
            request_id=frame.request_id,
            status="ok",
            worktree_path=created.worktree_path,
            branch=created.branch,
            workspace=created.workspace,
        )

    async def _handle_remove_worktree(
        self,
        frame: HostRemoveWorktreeFrame,
    ) -> HostRemoveWorktreeResultFrame:
        """Handle a ``host.remove_worktree`` request from the server.

        Runs the blocking git work in a worker thread.

        :param frame: The remove-worktree request frame.
        :returns: Result frame with ``status: "ok"`` on success, or
            ``status: "failed"`` with an error message.
        """
        try:
            # Pause the orphan reaper while remove_worktree runs git — see
            # _handle_create_worktree above and _reap_orphans_once (#1782).
            with self._host_subprocess_op():
                await asyncio.to_thread(
                    remove_worktree,
                    worktree_path=frame.worktree_path,
                    branch=frame.branch,
                    delete_branch=frame.delete_branch,
                )
        except WorktreeError as exc:
            return HostRemoveWorktreeResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=exc.message,
            )
        _logger.info(
            "Removed worktree %s (delete_branch=%s, branch=%s)",
            frame.worktree_path,
            frame.delete_branch,
            frame.branch,
        )
        return HostRemoveWorktreeResultFrame(
            request_id=frame.request_id,
            status="ok",
        )

    async def _handle_list_worktrees(
        self,
        frame: HostListWorktreesFrame,
    ) -> HostListWorktreesResultFrame:
        """Handle a ``host.list_worktrees`` request from the server.

        Runs the blocking git work in a worker thread so the tunnel
        loop keeps servicing pings.

        :param frame: The list-worktrees request frame.
        :returns: Result frame with worktrees on success, or
            ``status: "failed"`` with an error message.
        """
        try:
            # Pause the orphan reaper while git runs — see
            # _handle_create_worktree above and _reap_orphans_once.
            with self._host_subprocess_op():
                worktrees = await asyncio.to_thread(
                    list_worktrees,
                    repo_path=frame.repo_path,
                    for_cleanup=frame.for_cleanup,
                )
        except WorktreeError as exc:
            return HostListWorktreesResultFrame(
                request_id=frame.request_id,
                status="failed",
                error=exc.message,
            )
        return HostListWorktreesResultFrame(
            request_id=frame.request_id,
            status="ok",
            worktrees=[
                {
                    "path": wt.path,
                    "branch": wt.branch,
                    "is_main": wt.is_main,
                    "detached": wt.detached,
                    "updated_at": wt.updated_at,
                }
                for wt in worktrees
            ],
        )

    async def _probe_configured_harnesses(
        self,
        *,
        startup: bool,
    ) -> dict[str, HarnessAvailability] | None:
        """Collect harness readiness without letting a probe break the channel."""
        try:
            return await self._run_host_subprocess_in_thread(configured_harness_map)
        except Exception as exc:
            _logger.exception("Host harness readiness probe failed")
            if startup:
                _print_host_status(
                    "⚠ Could not inspect installed harnesses; the host will "
                    f"connect with harness readiness unknown: {exc}",
                    stderr=True,
                )
            return None

    async def _probe_harness_accounts(self, *, explicit_refresh: bool) -> HarnessAccounts | None:
        """Probe account families concurrently, with one timeout per CLI."""

        async def _probe_one(harness: str) -> tuple[str, object]:
            try:
                account = await self._run_harness_account_probe(
                    harness,
                    explicit_refresh=explicit_refresh,
                )
                return harness, account
            except Exception:
                _logger.warning("Host %s account probe failed", harness, exc_info=True)
                return harness, {"kind": "unknown"}

        results = await asyncio.gather(*(_probe_one(key) for key in HARNESS_ACCOUNT_KEYS))
        return {key: account for key, account in results if isinstance(account, dict)}

    async def _run_harness_account_probe(
        self,
        harness: str,
        *,
        explicit_refresh: bool,
    ) -> HarnessAccount | None:
        """Run one cancel-aware account probe without using the default executor."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[HarnessAccount | None] = loop.create_future()
        cancel_event = threading.Event()
        self._owned_subprocess_ops += 1

        def _complete(
            result: HarnessAccount | None,
            error: Exception | None,
        ) -> None:
            self._owned_subprocess_ops -= 1
            if future.done():
                return
            if error is not None:
                future.set_exception(error)
            else:
                future.set_result(result)

        def _run() -> None:
            result: HarnessAccount | None = None
            error: Exception | None = None
            try:
                result = probe_harness_account(
                    harness,
                    refresh_codex=explicit_refresh,
                    timeout_s=HARNESS_ACCOUNT_PROBE_TIMEOUT_S,
                    cancel_event=cancel_event,
                )
            except Exception as exc:  # noqa: BLE001  # vendor probe failures become unknown
                error = exc
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_complete, result, error)

        threading.Thread(
            target=_run,
            name=f"host-{harness}-account-probe",
            daemon=True,
        ).start()
        try:
            return await asyncio.wait_for(
                future,
                timeout=HARNESS_ACCOUNT_PROBE_TIMEOUT_S,
            )
        finally:
            if not future.done() or future.cancelled():
                cancel_event.set()

    async def _probe_gateway_inference(self, *, startup: bool) -> dict[str, bool] | None:
        """Collect gateway metadata without letting a probe break the channel."""
        try:
            return await asyncio.to_thread(gateway_inference_map)
        except Exception as exc:
            _logger.exception("Host gateway-inference probe failed")
            if startup:
                _print_host_status(
                    "⚠ Could not inspect gateway inference; the host will "
                    f"connect with gateway backing unknown: {exc}",
                    stderr=True,
                )
            return None

    async def _initialize_capabilities(self) -> None:
        """Collect startup metadata before registration, with bounded fallback."""
        if self._capabilities_initialized:
            return
        await self._wait_for_credential_setup()
        await self._give_first_runner_a_head_start()
        generation = self._capability_generation
        try:
            configured, gateway = await asyncio.wait_for(
                asyncio.gather(
                    self._probe_configured_harnesses(startup=True),
                    self._probe_gateway_inference(startup=True),
                ),
                timeout=_HOST_CAPABILITY_INIT_TIMEOUT_S,
            )
        except TimeoutError:
            configured = gateway = None
            _logger.error(
                "Host capability discovery exceeded %.0fs; continuing with unknown metadata",
                _HOST_CAPABILITY_INIT_TIMEOUT_S,
            )
            _print_host_status(
                "⚠ Host capability discovery timed out; connecting with readiness unknown.",
                stderr=True,
            )
        if self._capability_generation == generation:
            self._replace_capabilities(configured, gateway)
        self._capabilities_initialized = True

    def _replace_capabilities(
        self,
        configured: dict[str, HarnessAvailability] | None,
        gateway: dict[str, bool] | None,
        accounts: HarnessAccounts | None = None,
    ) -> None:
        """Replace the advisory snapshot and invalidate older probe results."""
        readiness_changed = configured is not None or gateway is not None
        if configured is not None:
            self._configured_harnesses = dict(configured)
        if gateway is not None:
            self._gateway_inference = dict(gateway)
        if accounts is not None:
            self._harness_accounts = dict(accounts)
            self._account_generation += 1
        if readiness_changed:
            self._capability_generation += 1

    def _start_capability_discovery(self) -> None:
        """Share discovery across reconnects, retrying unexpected initialization errors."""
        if self._capability_init_task is None or (
            self._capability_init_task.done() and not self._capabilities_initialized
        ):
            self._capability_init_task = asyncio.create_task(
                self._initialize_capabilities(),
                name="host-capability-discovery",
            )
            self._capability_init_task.add_done_callback(_log_capability_discovery_failure)

    async def _lifecycle_monitor_loop(self) -> None:
        """Self-terminate once this daemon no longer owns its registry record.

        Polls the record; a delete (``omnigent host stop``) or pid change (a
        newer daemon claimed the target) after we have owned it at least once
        means this process is stale. It then sets ``_lifecycle_lost`` and aborts
        the live tunnel (same mechanism as the suspend watcher) so an in-flight
        :meth:`_connect_and_serve` returns now; :meth:`run` sees the flag and
        breaks, and its ``finally`` reaps runners and releases the lock.

        The "owned at least once" latch tolerates the startup window where the
        launching CLI has not written the record yet, so a fresh daemon is not
        killed before it is registered.

        :returns: None.
        """
        lock = self._lifecycle_lock
        if lock is None:
            return
        confirmed = False
        while True:
            await asyncio.sleep(_LIFECYCLE_POLL_INTERVAL_S)
            if await asyncio.to_thread(lock.still_owner):
                if not confirmed:
                    confirmed = True
                    # Marks when the startup-grace latch above opens: any
                    # record mutation from this point on retires the daemon.
                    _logger.debug("Host daemon confirmed registry ownership of %s.", lock.target)
                continue
            if not confirmed:
                continue
            _logger.warning(
                "Host daemon record for %s is gone or reassigned; self-terminating.",
                lock.target,
            )
            self._lifecycle_lost.set()
            self._abort_live_tunnel()
            return

    def _abort_live_tunnel(self) -> None:
        """Abort the live tunnel transport, if any, to break the serve loop.

        Reads ``self._ws`` and aborts synchronously on the event loop, so it is
        atomic w.r.t. ``_serve_frames``. A no-op when nothing is connected — the
        top-of-loop / backoff checks in :meth:`run` handle that case.

        :returns: None.
        """
        ws = self._ws
        transport = getattr(ws, "transport", None) if ws is not None else None
        if transport is not None:
            # Best-effort: aborting an already-closing/dead transport can raise
            # a socket-level error. It's harmless here (run() still exits via
            # _lifecycle_lost), but log it rather than swallow it silently.
            try:
                transport.abort()
            except OSError:
                _logger.debug("lifecycle tunnel abort raised", exc_info=True)

    @property
    def lifecycle_lost(self) -> bool:
        """Whether this daemon lost ownership of its registry record."""
        return self._lifecycle_lost.is_set()

    async def run(self) -> None:
        """Run the host process with reconnection.

        Connects to the server, sends hello, and enters the
        receive loop. Reconnects with exponential backoff on
        disconnect. Ctrl-C and task cancellation enter the graceful cleanup
        path; SIGTERM/SIGHUP are logged and end the process without running
        that path (see :mod:`omnigent.host.crash_reporting`).

        :returns: None. Runs until the process is terminated.
        :raises HostConnectError: On a permanent failure — auth /
            authorization / outdated server, or a loopback server that
            kept refusing connections (the local server is gone).
        """
        from omnigent.host.crash_reporting import host_asyncio_exception_handler

        asyncio.get_running_loop().set_exception_handler(host_asyncio_exception_handler)
        # Reap orphaned harness/tool grandchildren that reparent here when a
        # runner dies (this host is PID 1 in a container, or a subreaper
        # otherwise). Without this they pile up as <defunct> zombies and can
        # OOM the box on a long-blocked run (#1782).
        if _install_child_subreaper():
            _logger.debug("installed PR_SET_CHILD_SUBREAPER; host will reap orphans")
        self._reaper_task = asyncio.create_task(
            self._orphan_reaper_loop(), name="host-orphan-reaper"
        )
        # Bind this daemon's lifetime to its registry record before starting
        # host-owned cleanup. The previous daemon holds this lock until its
        # runners have been terminated, so the delayed startup pass cannot
        # classify a still-shutting-down runner as live and miss it forever.
        if self._lifecycle_lock is not None:
            self._lifecycle_lock.acquire()
            self._lifecycle_task = asyncio.create_task(
                self._lifecycle_monitor_loop(), name="host-lifecycle-monitor"
            )
        try:
            self._maintenance_janitor = HostMaintenanceJanitor.for_host(
                harness_tmp_parent=self._harness_tmp_parent
            )
            self._maintenance_janitor.start()
        except Exception:
            self._maintenance_janitor = None
            _logger.exception("Failed to start host maintenance janitor")
        # Detect wake from system suspend (laptop sleep) and force-drop the
        # then-dead tunnel so the reconnect loop reattaches within seconds
        # instead of waiting out the ~90s keepalive ping timeout.
        self._suspend_task = asyncio.create_task(
            watch_for_resume(self._on_resume_from_suspend), name="host-suspend-watch"
        )
        self._workspace_binding = self._bind_workspace_socket()
        try:
            await self._run_chrome_browser()
        except Exception:
            _logger.exception("Could not start the host-owned Chrome")
            with contextlib.suppress(Exception):
                await self._turn_chrome_browser_off()
        # Warm the runner zygote now: start() blocks on its one-time import
        # of the runner graph (~1-2s), which otherwise lands inside the first
        # session launch of the daemon's life. Best-effort — a failure
        # latches the same direct-Popen fallback the launch path uses.
        if self._zygote is not None and not self._zygote_disabled:
            self._zygote_prestart_task = asyncio.create_task(
                asyncio.to_thread(self._ensure_zygote_started),
                name="host-zygote-prestart",
            )
        backoff = _RECONNECT_BASE_S
        rate_limit_backoff = 0.0
        try:
            await self._start_host_extension()
            self._deferred_warmup_task = asyncio.create_task(
                self._warm_up_after_first_dial(), name="host-deferred-warmup"
            )
            self._deferred_warmup_task.add_done_callback(_log_deferred_warmup_failure)
            while True:
                if self._lifecycle_lost.is_set():
                    break
                try:
                    await self._wait_for_dial_gate()
                    await self._connect_and_serve()
                    backoff = _RECONNECT_BASE_S
                    rate_limit_backoff = 0.0
                except (KeyboardInterrupt, asyncio.CancelledError):
                    break
                except HostConnectError:
                    # Permanent failure (auth / authorization / outdated
                    # server). Do NOT back off and retry — propagate so
                    # ``run_host_process`` can fail loud.
                    raise
                except Exception as exc:
                    self._first_dial_settled.set()
                    if self._lifecycle_lost.is_set():
                        # The lifecycle monitor aborted the tunnel to retire this
                        # stale daemon; the resulting disconnect is expected, so
                        # exit cleanly rather than logging a spurious reconnect.
                        break
                    if not isinstance(exc, InvalidURI):
                        # Any non-redirect failure (5xx bounce, network
                        # blip, mid-serve drop) breaks a login-redirect
                        # streak — _login_redirect_streak counts
                        # CONSECUTIVE redirects only, so a fresh host
                        # riding out a messy restart isn't killed by
                        # redirects accumulated across unrelated errors.
                        self._login_redirect_streak = 0
                    if not self._ever_connected and not (
                        isinstance(exc, InvalidStatus) and exc.response.status_code in (401, 403)
                    ):
                        # Keep a fresh host's refresh window to consecutive auth rejections.
                        self._auth_retry_streak = 0
                    if not (isinstance(exc, InvalidStatus) and exc.response.status_code == 404):
                        # The 404 streak counts CONSECUTIVE restart-window
                        # rejections only, so escalation reflects one outage.
                        self._transient_404_streak = 0
                    # Refused on loopback is decisive: nothing listens on the
                    # port and no network path can heal it, so bound the
                    # retries. Remote refusals retry forever (outages recover).
                    refused = _connection_refused(exc)
                    first_refusal = refused and self._refused_since is None
                    if not refused:
                        self._refused_since = None
                    elif first_refusal:
                        self._refused_since = time.monotonic()
                    if refused and _url_is_loopback(self._server_url):
                        self._refused_streak += 1
                        if self._refused_streak >= _LOOPBACK_REFUSED_FATAL_ATTEMPTS:
                            _logger.error(
                                "Giving up: %s refused %d consecutive connection "
                                "attempts — no server is listening there anymore. "
                                "Exiting.",
                                self._server_url,
                                self._refused_streak,
                            )
                            raise HostConnectError(
                                f"The server at {self._server_url} refused "
                                f"{self._refused_streak} consecutive connection "
                                "attempts — nothing is listening on that local "
                                "address anymore. Start the server, then run "
                                f"`{cli_invocation()} host` again."
                            ) from exc
                    else:
                        self._refused_streak = 0
                    # An accepted upgrade that died without one inbound frame
                    # is an endpoint that answers the door but never speaks —
                    # functionally down even though every connect "succeeds",
                    # so the recycle classification below would spin at the
                    # prompt cadence forever, silently. Escalate once past a
                    # streak; any received frame resets it.
                    if self._conn_upgrade_accepted and not self._conn_frame_received:
                        self._silent_connect_streak += 1
                        if self._silent_connect_streak == _SILENT_CONNECT_ESCALATE_ATTEMPTS:
                            cause = (
                                f"The server at {self._server_url} accepted "
                                f"{self._silent_connect_streak} consecutive "
                                "connections but never responded on any of them."
                            )
                            _logger.error(
                                "%s Treating the endpoint as unhealthy; "
                                "reconnecting on slow backoff until it responds.",
                                cause,
                            )
                            _print_host_status(
                                f"⚠ {cause} The server may be unhealthy. "
                                "Retrying on a slower cadence — this recovers "
                                "automatically once the server responds.",
                                stderr=True,
                            )
                    else:
                        self._silent_connect_streak = 0
                    # Classify the disconnect to choose a reconnect cadence.
                    #
                    # 1012 "service restart" / 1001 "going away" are explicit
                    # close codes a server (or a graceful Apps recycle) sends —
                    # always a prompt reconnect.
                    #
                    # An abrupt "no close frame" / 502 is, on a REMOTE server,
                    # the Databricks Apps ingress cycling a long-lived WebSocket
                    # out from under a healthy app — also a prompt reconnect, so
                    # the host tunnel isn't down long enough to drop a
                    # launch_runner frame ("runner did not connect").
                    #
                    # But on a LOOPBACK server there is no Apps ingress — an
                    # abrupt drop is a real condition (the server closed our
                    # tunnel, e.g. a re-registration of the same host_id). Fast
                    # 0.5s reconnects there *fuel* a re-registration flap: the
                    # next connect overlaps the previous teardown, the server
                    # drops a duplicate, repeat. Back off normally on loopback
                    # so the overlap window closes and the tunnel settles (and a
                    # genuinely persistent failure surfaces instead of a silent
                    # tight loop).
                    close_code = websocket_close_code(exc)
                    close_reason = (websocket_close_reason(exc) or "").lower()
                    explicit_recycle = close_code in {1001, 1012} or any(
                        token in close_reason for token in ("service restart", "going away")
                    )
                    ingress_recycle = (
                        isinstance(exc, InvalidStatus) and exc.response.status_code == 502
                    ) or (isinstance(exc, ConnectionClosed) and close_code is None)
                    # A silent-connect streak overrides the recycle fast path:
                    # prompt reconnects are for endpoints that answer.
                    silent_churn = self._silent_connect_streak >= _SILENT_CONNECT_ESCALATE_ATTEMPTS
                    # A resume from system suspend (laptop wake) always reconnects
                    # promptly: _on_resume_from_suspend already aborted the dead
                    # tunnel, but the abrupt "no close frame" that abort produces
                    # counts as a benign recycle only on a REMOTE server — a local
                    # server would otherwise ride the escalating backoff. OR woke in
                    # outside the silent-churn gate so wake never takes the slow path.
                    woke = self._woke_from_suspend
                    self._woke_from_suspend = False
                    classified_recycle = (
                        explicit_recycle
                        or (ingress_recycle and not _url_is_loopback(self._server_url))
                    ) and not silent_churn
                    if classified_recycle:
                        self._recycle_streak += 1
                        if self._recycle_streak > _RECYCLE_PROMPT_MAX_STREAK:
                            # A recycle is a brief, self-healing event; a
                            # sustained run of them is an outage. Fall back to
                            # the backoff ladder so a dead endpoint is probed
                            # gently instead of twice a second forever.
                            classified_recycle = False
                    recycle = woke or classified_recycle
                    rate_limited, hint_s = websocket_rate_limit_hint(exc)
                    if self._conn_frame_received:
                        # A tunnel that carried frames worked, so a later limit starts over.
                        rate_limit_backoff = 0.0
                    if rate_limited:
                        rate_limit_backoff = min(
                            max(rate_limit_backoff * 2, _RATE_LIMIT_BACKOFF_BASE_S),
                            _RATE_LIMIT_BACKOFF_CAP_S,
                        )
                        wait_s = rate_limit_backoff * (1 + random.random()) / 2
                        if hint_s is not None:
                            # The hint is a floor: a repeated short hint still backs off.
                            wait_s = max(
                                wait_s,
                                min(hint_s, _RATE_LIMIT_MAX_HINT_S)
                                * (1 + random.random() * _RATE_LIMIT_HINT_JITTER),
                            )
                    elif woke:
                        wait_s = _RECONNECT_BASE_S
                    elif recycle:
                        wait_s = random.uniform(
                            _RECONNECT_BASE_S, _RECONNECT_BASE_S * _RECYCLE_SPREAD_FACTOR
                        )
                    else:
                        wait_s = backoff * (1 + random.random() * _RECONNECT_JITTER)
                    if (
                        self._ever_connected
                        and isinstance(exc, InvalidStatus)
                        and exc.response.status_code in (401, 403)
                    ):
                        # Retry the first refusal promptly, then back off for as long as the
                        # refusals last. A fresh host keeps its quick failure after a few.
                        auth_wait_s = tunnel_auth_retry_delay_s(self._auth_retry_streak)
                        if auth_wait_s is not None:
                            wait_s = auth_wait_s
                            self._print_sign_in_required(exc.response.status_code, wait_s)
                    log_level = logging.WARNING
                    if not recycle and self._refused_since is not None:
                        refused_window_s = (
                            _REFUSED_PROMPT_WINDOW_LOOPBACK_S
                            if _url_is_loopback(self._server_url)
                            else _REFUSED_PROMPT_WINDOW_REMOTE_S
                        )
                        refused_for_s = time.monotonic() - self._refused_since
                        if refused_for_s < refused_window_s:
                            wait_s = min(
                                wait_s,
                                _REFUSED_RETRY_S * (1 + random.random() * _RECONNECT_JITTER),
                            )
                            if not first_refusal:
                                # One warning per outage; the prompt retries would flood the log.
                                log_level = logging.DEBUG
                    if rate_limited:
                        suffix = " (rate limited by the server)"
                        if rate_limit_backoff == _RATE_LIMIT_BACKOFF_BASE_S:
                            # Once per limit, so a foreground `omnigent host` isn't silent.
                            _print_host_status(
                                "⚠ The server is rate limiting this host's connection. "
                                f"Retrying in {wait_s:.1f}s; this recovers automatically.",
                                stderr=True,
                            )
                    elif woke:
                        suffix = " (resumed from suspend — prompt reconnect)"
                    else:
                        suffix = " (recycle — prompt reconnect)" if recycle else ""
                    _logger.log(
                        log_level,
                        "Host tunnel disconnected: %s. Reconnecting in %.1fs%s",
                        exc,
                        wait_s,
                        suffix,
                    )
                    # Interruptible backoff: wake early if the lifecycle
                    # monitor loses ownership mid-backoff so the top-of-loop
                    # check breaks instead of reconnecting one more time.
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._lifecycle_lost.wait(), timeout=wait_s)
                    if recycle:
                        backoff = _RECONNECT_BASE_S
                    elif not rate_limited:
                        backoff = min(backoff * 2, _RECONNECT_CAP_S)
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            # Stop the warm-up first so it cannot start a prewarm during teardown.
            if self._deferred_warmup_task is not None:
                self._deferred_warmup_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._deferred_warmup_task
                self._deferred_warmup_task = None
            model_options_prewarm_task = self._model_options_prewarm_task
            if model_options_prewarm_task is not None:
                model_options_prewarm_task.cancel()
            # Stop accepting lifecycle work before draining teardown tasks.
            # Cancelling an in-flight launch retains its shielded spawn in
            # _runner_stop_tasks, so quiescing frame handlers first closes the
            # race where shutdown took an incomplete snapshot of those tasks.
            try:
                await self._quiesce_frame_tasks()
                await self._drain_runner_stop_tasks()
                if self._maintenance_janitor is not None:
                    await self._maintenance_janitor.shutdown()
                    self._maintenance_janitor = None
            finally:
                if model_options_prewarm_task is not None:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await model_options_prewarm_task
                self._model_options_prewarm_task = None
                from omnigent.models.model_catalog_store import shutdown_catalog_probes

                await shutdown_catalog_probes()
            if self._reaper_task is not None:
                self._reaper_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._reaper_task
                self._reaper_task = None
            if self._suspend_task is not None:
                self._suspend_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._suspend_task
                self._suspend_task = None
            if self._workspace_socket_task is not None:
                self._workspace_socket_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._workspace_socket_task
                self._workspace_socket_task = None
            if self._workspace_socket is not None:
                await self._workspace_socket.stop()
                self._workspace_socket = None
            elif self._workspace_binding is not None:
                self._workspace_binding.discard()
            self._workspace_binding = None
            # After the socket stops, so no request is left to ask for the stores again.
            await _close_working_copy_snapshots()
            if self._lifecycle_task is not None:
                self._lifecycle_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._lifecycle_task
                self._lifecycle_task = None
            if self._capability_init_task is not None:
                self._capability_init_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._capability_init_task
                self._capability_init_task = None
            if self._owner_lookup_task is not None:
                self._owner_lookup_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._owner_lookup_task
                self._owner_lookup_task = None
            if self._zygote_prestart_task is not None:
                self._zygote_prestart_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._zygote_prestart_task
                self._zygote_prestart_task = None
            for watcher in list(self._watcher_tasks):
                watcher.cancel()
            for watcher in list(self._watcher_tasks):
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await watcher
            self._cleanup_runners()
            if self._chrome_profile_setup is not None:
                with contextlib.suppress(Exception):
                    await self._chrome_profile_setup.close()
            if self._chrome_browser is not None:
                with contextlib.suppress(Exception):
                    await self._chrome_browser.stop()
            # Final drain: _cleanup_runners has just reaped the tracked
            # runners via Popen, so any of their still-orphaned tool
            # grandchildren are now reapable and no tracked pid can be stolen.
            self._reap_orphans_once()
            await self._stop_host_extension()
            # Stop the runner zygote last: its forked children were just
            # terminated above, and closing its control socket lets it exit.
            if self._zygote is not None:
                with contextlib.suppress(Exception):
                    self._zygote.stop()
                self._zygote = None
            # Release ownership only after runner termination. A replacement
            # daemon starts its cleanup after acquiring this lock, making the
            # old-host/new-host handoff a deterministic startup-sweep barrier.
            if self._lifecycle_lock is not None:
                self._lifecycle_lock.release()

    def _on_resume_from_suspend(self, gap_s: float) -> None:
        """Force-drop the tunnel after a detected wake from system suspend.

        On laptop sleep the WebSocket becomes a half-open socket the server
        already dropped; without this the reconnect loop waits out the ~90s
        keepalive ping timeout (:data:`TUNNEL_KEEPALIVE_PING_TIMEOUT_S`),
        leaving the host — and every session it owns — offline that whole
        time. Aborting the transport makes :meth:`_serve_frames`' ``recv``
        raise ``ConnectionClosed`` now, and the flag makes :meth:`run` skip the
        backoff so the reconnect is prompt.

        No-op when no connection is live (e.g. the wake landed during a
        reconnect backoff): there is nothing to abort, and the pending backoff
        sleep's deadline is already past so it reconnects immediately anyway.
        The flag is only set when a live tunnel was actually aborted, so a
        wake-during-backoff never triggers a spurious prompt reconnect.

        Runs synchronously on the event loop (invoked by the suspend watcher),
        so reading ``self._ws`` and aborting is atomic w.r.t. ``_serve_frames``
        — no lock needed.

        :param gap_s: Approximate seconds the machine was asleep (for logging).
        :returns: None.
        """
        ws = self._ws
        if ws is None:
            return
        self._woke_from_suspend = True
        _logger.info(
            "Resumed from suspend (~%.0fs); dropping stale host tunnel to reconnect",
            gap_s,
        )
        transport = getattr(ws, "transport", None)
        if transport is not None:
            with contextlib.suppress(Exception):
                transport.abort()

    def _cleanup_runners(self) -> None:
        """Terminate all live runners on shutdown.

        :returns: None.
        """
        for runner_id, handle in self._runners.items():
            if handle.proc.poll() is None:
                _logger.info("Terminating runner %s on shutdown", runner_id)
                handle.proc.terminate()
        for handle in self._runners.values():
            try:
                handle.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                handle.proc.kill()
        self._runners.clear()

    async def _connect_and_serve(self) -> None:
        """Single connection attempt: connect, hello, serve.

        :returns: None.
        :raises Exception: On WebSocket disconnect or error.
        """
        # Fresh per-connection markers for the silent-connect streak.
        self._conn_upgrade_accepted = False
        self._conn_frame_received = False
        # The listener check reads /proc or runs psutil, so keep it off the event loop.
        if self._server_still_ours is not None and not await asyncio.to_thread(
            self._server_still_ours
        ):
            # Our local server exited, or its listener is not ours; another data dir's or
            # user's server may now own the port, and registering there steals that host's
            # same-name row or hands it the token.
            raise ConnectionRefusedError(
                errno.ECONNREFUSED,
                f"the local server at {self._server_url} is no longer running or its listener "
                "is not verifiably ours",
            )
        url = self._tunnel_url()
        # Credential discovery may invoke the Databricks CLI. Keep it off the
        # event loop so startup capability discovery can make progress at the
        # same time instead of starting only after authentication completes.
        headers = await self._run_host_subprocess_in_thread(self._build_connect_headers)

        # Build a verifying SSL context from a real CA bundle for wss:// — a bare
        # default context loads zero roots on uv / python-build-standalone Pythons
        # (no OpenSSL default cert path), which fails handshake verification.
        # ``ssl=None`` for ws:// is the library default (no TLS).
        ssl_ctx = client_ssl_context() if url.startswith("wss://") else None
        # websockets adds its own User-Agent on top of additional_headers; send only ours.
        ws_headers = dict(headers)
        from omnigent.telemetry.request_headers import pop_client_user_agent

        user_agent = pop_client_user_agent(ws_headers)
        open_timeout = self._open_timeout_s
        # Open the CONNECT tunnel (see omnigent.util.ws_proxy) immediately before
        # handing its socket to websockets, so nothing in between can leak it.
        proxy_url = ws_env_proxy_url(url)
        proxy_sock: socket.socket | None = None
        if proxy_url is None:
            _logger.info("Connecting to %s", url)
        else:
            _logger.info("Connecting to %s via CONNECT proxy %s", url, redact_proxy_url(proxy_url))
            # The CONNECT phase and the upgrade each get a full open_timeout on
            # purpose: deducting dial time would starve TLS + upgrade behind a
            # slow proxy and turn one slow attempt into a guaranteed retry.
            try:
                proxy_sock = await open_proxy_connect_socket(proxy_url, url, timeout=open_timeout)
            except OSError as exc:
                if isinstance(exc, TimeoutError):
                    # A slow proxy gets a longer budget on the next attempt.
                    self._open_timeout_s = min(open_timeout * 2, _OPEN_TIMEOUT_CAP_S)
                # Fall back to a direct dial when the proxy cannot reach the server.
                _logger.warning("CONNECT proxy failed (%s); connecting to %s directly", exc, url)
        try:
            ws_cm = websockets.asyncio.client.connect(
                url,
                additional_headers=ws_headers,
                user_agent_header=user_agent,
                max_size=100 * 1024 * 1024,
                ssl=ssl_ctx,
                # Pre-connected through the mandatory egress proxy (None dials
                # direct); TLS for wss:// is layered on top by connect().
                sock=proxy_sock,
                open_timeout=open_timeout,
                # Align the host->server tunnel's protocol keepalive to the same
                # 90 s app-level budget as the runner tunnel (not the 20 s library
                # default that drops a busy-but-healthy tunnel with 1011 — #1116).
                # Symmetric with serve.py's runner-side connect().
                ping_interval=TUNNEL_KEEPALIVE_PING_INTERVAL_S,
                ping_timeout=TUNNEL_KEEPALIVE_PING_TIMEOUT_S,
            )
            ws = await ws_cm.__aenter__()
        except BaseException as exc:
            # Close the proxied socket on any connect failure; closing it again
            # after the event loop has adopted it is harmless.
            if proxy_sock is not None:
                with contextlib.suppress(OSError):
                    proxy_sock.close()
            if isinstance(exc, TimeoutError):
                self._open_timeout_s = min(open_timeout * 2, _OPEN_TIMEOUT_CAP_S)
            elif isinstance(exc, InvalidURI | InvalidStatus):
                if isinstance(exc, InvalidURI) or exc.response.status_code in (401, 403):
                    # Rediscover repaired credentials instead of reusing a rejected SDK cache.
                    self._auth_token_factory = None
                    self._auth_token_factory_resolved = False
                # The upgrade itself was rejected. Fail loud on permanent
                # failures (auth / authorization / outdated server); let the
                # reconnect loop retry transient ones.
                fatal = self._fatal_upgrade_error(exc)
                if fatal is not None:
                    raise fatal from exc
            raise
        upgrade_response = getattr(ws, "response", None)
        self._server_capabilities = parse_server_capabilities(
            upgrade_response.headers.get(SERVER_CAPABILITIES_HEADER)
            if upgrade_response is not None
            else None
        )
        # An accepted upgrade proves the credentials work: login redirects
        # from here on are server restarts, not an unauthenticated host.
        reconnect = self._ever_connected
        self._ever_connected = True
        self._login_redirect_streak = 0
        self._auth_retry_streak = 0
        self._refused_streak = 0
        self._refused_since = None
        self._transient_404_streak = 0
        self._conn_upgrade_accepted = True
        # A completed upgrade proves the endpoint healthy — the next drop's
        # prompt reconnect is wanted again.
        self._recycle_streak = 0
        self._open_timeout_s = _RECONNECT_OPEN_TIMEOUT_S
        record_websocket_connected("host", reconnect=reconnect)
        connection_id = uuid.uuid4().hex
        connected_at = time.monotonic()
        diagnostics = TunnelDiagnostics()
        diagnostics.settings.update(
            tunnel_side="host",
            protocol_ping_interval_s=getattr(ws, "ping_interval", None),
            protocol_ping_timeout_s=getattr(ws, "ping_timeout", None),
            protocol_keepalive_source="websockets_connection",
        )
        self._tunnel_diagnostics = (ws, diagnostics)

        def report_diagnostics() -> None:
            _logger.warning(
                "Host tunnel scheduling or send delay",
                extra=debug_event(
                    "host_tunnel_health",
                    host_id=self._identity.host_id,
                    connection_id=connection_id,
                    connection_age_s=round(time.monotonic() - connected_at, 3),
                    **diagnostics.snapshot(),
                ),
            )

        disconnect_error: BaseException | None = None
        try:
            async with diagnostics.monitoring(report_diagnostics, connection_id=connection_id):
                self._start_owner_lookup(headers)
                _logger.info(
                    "Host tunnel connected",
                    extra=debug_event(
                        "host_tunnel",
                        phase="connected",
                        host_id=self._identity.host_id,
                        connection_id=connection_id,
                        reconnect=reconnect,
                        pid=os.getpid(),
                        **diagnostics.snapshot(),
                    ),
                )
                await self._serve_frames(ws, connection_id=connection_id)
        except BaseException as exc:
            disconnect_error = exc
            raise
        finally:
            protocol = getattr(ws, "protocol", None)
            received_close = (
                disconnect_error.rcvd
                if isinstance(disconnect_error, ConnectionClosed)
                else getattr(protocol, "close_rcvd", None)
            )
            sent_close = (
                disconnect_error.sent
                if isinstance(disconnect_error, ConnectionClosed)
                else getattr(protocol, "close_sent", None)
            )
            local_shutdown = (
                isinstance(disconnect_error, asyncio.CancelledError | KeyboardInterrupt)
                or self._lifecycle_lost.is_set()
            )
            _logger.info(
                "Host tunnel disconnected",
                extra=debug_event(
                    "host_tunnel",
                    phase="disconnected",
                    host_id=self._identity.host_id,
                    connection_id=connection_id,
                    pid=os.getpid(),
                    connection_age_s=round(time.monotonic() - connected_at, 3),
                    error_type=type(disconnect_error).__name__ if disconnect_error else None,
                    disconnect_reason=classify_disconnect_reason(
                        disconnect_error,
                        local_shutdown=local_shutdown,
                        resumed_from_suspend=self._woke_from_suspend,
                    ),
                    close_code=websocket_close_code(disconnect_error),
                    close_reason=websocket_close_reason(disconnect_error),
                    close_rcvd_code=getattr(received_close, "code", None),
                    close_rcvd_reason=getattr(received_close, "reason", None),
                    close_sent_code=getattr(sent_close, "code", None),
                    close_sent_reason=getattr(sent_close, "reason", None),
                    transport_close_code=getattr(ws, "close_code", None),
                    **diagnostics.snapshot(),
                ),
            )
            self._tunnel_diagnostics = None
            record_websocket_disconnected(
                "host",
                disconnect_error,
                local_shutdown=local_shutdown,
                resumed_from_suspend=self._woke_from_suspend,
            )
            # Drop the watcher tasks' send target — exit reports raised
            # between connections park in _unreported_exits instead of
            # racing a half-closed socket.
            self._ws = None
            # Close the tunnel context whether the serve loop returned
            # normally or raised (disconnect → reconnect). Mirrors the
            # ``async with`` this replaced; the manual enter is only so the
            # upgrade-time exception can be classified above.
            await ws_cm.__aexit__(*sys.exc_info())

    def _start_owner_lookup(self, headers: dict[str, str]) -> None:
        """Resolve the owner off the registration path; one lookup is shared across reconnects."""
        if self._owner_user_id is not None:
            return
        if self._owner_lookup_task is None or self._owner_lookup_task.done():
            self._owner_lookup_task = asyncio.create_task(
                self._ensure_owner_user_id(headers=headers), name="host-owner-lookup"
            )

    async def _ensure_owner_user_id(self, *, headers: dict[str, str] | None = None) -> None:
        """Resolve this host's owning user once and publish it for attribution.

        Best-effort ``GET /v1/me`` (the same call the CLI resume picker uses),
        run after the tunnel upgrade is accepted so credentials are known to
        work. On success, store it on the handler (injected into every runner
        this host spawns) and in ``OMNIGENT_USER_ID`` (so the host's own
        debug-log rows carry it). A single-user server / managed host answers no
        owner, and any failure is swallowed -- attribution must never disrupt the
        host, and those rows simply ship ``user_id = NULL``. The accepted
        tunnel's request headers may be supplied so this lookup reuses the
        same credential resolution rather than probing authentication twice.

        :param headers: Auth and routing headers already built for the tunnel.
        """
        if self._owner_user_id is not None:
            return
        try:
            from omnigent.resume_dispatch import _resolve_current_user_id

            request_headers = headers
            if request_headers is None:
                request_headers = await self._run_host_subprocess_in_thread(
                    self._build_connect_headers
                )
            owner = await asyncio.to_thread(
                _resolve_current_user_id,
                base_url=self._server_url,
                headers=request_headers,
            )
        except Exception:  # noqa: BLE001 — attribution is best-effort
            return
        if owner:
            self._owner_user_id = owner
            os.environ[USER_ID_ENV_VAR] = owner

    def _build_connect_headers(self) -> dict[str, str]:
        """Build the WebSocket upgrade headers for the tunnel connection.

        Server-managed sandbox hosts authenticate with the launch token
        the server injected at spawn (:data:`HOST_TOKEN_ENV_VAR`); when
        present it is sent on its dedicated header and the user-token
        path is skipped entirely (a sandbox has no user credentials).

        Otherwise mints a fresh Databricks bearer token via the runner's
        auth factory (refreshed every reconnect so long-lived hosts
        survive token expiry). Token acquisition failures are swallowed —
        the upgrade proceeds unauthenticated and the server/proxy
        decides.

        :returns: Header mapping for the WS upgrade; carries either the
            managed-host token header or — only when a token could be
            minted — ``{"Authorization": "Bearer <token>"}``.
        """
        from omnigent.host.identity import HOST_TOKEN_ENV_VAR, MANAGED_HOST_TOKEN_HEADER
        from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN

        # Identify as a first-party client so the server's WebSocket origin
        # guard (CSWSH protection) allows the handshake — the host process
        # is not a browser. Seeded before either auth branch so it is sent
        # on both the managed-token and Bearer paths.
        headers: dict[str, str] = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}
        # Workspace routing: the tunnel handshake must name the workspace or
        # it routes to the account. Empty for single-workspace and managed
        # hosts (no recorded selector), so neither is affected.
        from omnigent.cli_auth import databricks_request_headers

        # Pin this host's tunnel to its replica via the host_id; the builder
        # emits the routing header only on a host-sharded deployment.
        headers.update(
            databricks_request_headers(self._server_url, host_id=self._identity.host_id)
        )

        managed_token = os.environ.get(HOST_TOKEN_ENV_VAR)
        if managed_token:
            headers[MANAGED_HOST_TOKEN_HEADER] = managed_token
            # Behind an authenticating front door (Databricks Apps OAuth proxy)
            # the launch token alone never reaches the server; the launcher-
            # provisioned proxy bearer gets the request through the proxy.
            from omnigent.util.proxy_bearer import read_proxy_bearer

            proxy_bearer = read_proxy_bearer(self._server_url)
            if proxy_bearer:
                headers["Authorization"] = f"Bearer {proxy_bearer}"
            return headers
        token = self._current_auth_token()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _current_auth_token(self, *, initialize: bool = True) -> str | None:
        """Return a bearer from the host's retained refreshable auth context.

        The first call builds the same factory the host tunnel already used.
        Later calls reuse its SDK ``Config`` and in-memory token cache, so a
        runner launch normally performs no CLI or network authentication.

        :param initialize: Build the factory when it has not been used yet.
            Runner launch passes ``False`` because it must only reuse the
            already-warm host context, never add auth work to the launch path.
        :returns: Current bearer token, or ``None`` when credentials are not
            available or this is a managed host authenticated by launch token.
        """
        from omnigent.host.identity import HOST_TOKEN_ENV_VAR

        if os.environ.get(HOST_TOKEN_ENV_VAR):
            from omnigent.util.proxy_bearer import read_proxy_bearer

            return read_proxy_bearer(self._server_url)
        try:
            if not self._auth_token_factory_resolved:
                if not initialize:
                    return None
                from omnigent.runner._entry import _make_auth_token_factory

                factory = _make_auth_token_factory(server_url=self._server_url)
                if factory is not None:
                    self._auth_token_factory = factory
                    self._auth_token_factory_resolved = True
            if self._auth_token_factory is not None:
                return self._auth_token_factory()
        except Exception:
            _logger.debug("Could not obtain auth token", exc_info=True)
        return None

    def _diagnostics_for(
        self, ws: websockets.asyncio.client.ClientConnection
    ) -> TunnelDiagnostics | None:
        # Detached handlers from a previous socket must not observe the new one.
        if self._tunnel_diagnostics is not None and self._tunnel_diagnostics[0] is ws:
            return self._tunnel_diagnostics[1]
        return None

    def _encode_frame(self, frame: HostFrame) -> str:
        """Encode *frame* in the readiness vocabulary the connected server accepts."""
        return encode_host_frame(frame_for_server(frame, self._server_capabilities))

    async def _send_text(self, ws: websockets.asyncio.client.ClientConnection, data: str) -> None:
        diagnostics = self._diagnostics_for(ws)
        if diagnostics is None:
            await ws.send(data)
        else:
            await diagnostics.send(ws.send, data)

    async def _serve_frames(
        self, ws: websockets.asyncio.client.ClientConnection, *, connection_id: str | None = None
    ) -> None:
        """Register at once, then service the connection.

        Startup capability discovery runs in the background, started only
        after the hello so its probes cannot delay registration; the readiness
        loop publishes its result as soon as it finishes.
        """
        _tel_opt_out = False
        try:
            from omnigent.telemetry.client import is_disabled as _tel_disabled

            _tel_opt_out = _tel_disabled()
        except Exception:  # noqa: BLE001 — telemetry errors must not abort hello
            pass
        _tel_install_id: str | None = None
        try:
            from omnigent.telemetry.installation_id import get_installation_id as _get_install_id

            if not _tel_opt_out:
                _tel_install_id = _get_install_id()
        except Exception:  # noqa: BLE001
            pass
        # A server that no longer sends the setting must not inherit the last one's.
        self._chrome_profile_setup_json = None
        hello = HostHelloFrame(
            version=VERSION,
            frame_protocol_version=1,
            name=self._identity.name,
            runners=self._alive_runner_ids(),
            configured_harnesses=self._configured_harnesses,
            harness_accounts=self._harness_accounts,
            gateway_inference=self._gateway_inference,
            interactive_shells=self._interactive_shells,
            telemetry_opt_out=_tel_opt_out,
            installation_id=_tel_install_id,
            capabilities=list(HOST_CAPABILITIES),
            connection_id=connection_id,
            workspace_socket=str(binding.path) if (binding := self._workspace_binding) else None,
            workspace_token_key=binding.token_key if binding else None,
            recover_interrupted_sessions=self._recover_interrupted_sessions,
            workspace_file_mentions=self._workspace_file_mentions,
            # First hello only: a reconnect's age says nothing about startup.
            process_age_ms=None if self._hello_sent else _proc.process_age_ms(),
        )
        try:
            encoded_hello = self._encode_frame(hello)
        except Exception as exc:
            raise HostConnectError(f"Could not encode host.hello: {exc}") from exc
        try:
            await self._send_text(ws, encoded_hello)
        except ConnectionClosed:
            # A server refusing this host can close before reading the hello; its reason
            # is still queued, and the receive loop below would never run to read it.
            await self._raise_queued_connection_error(ws)
            raise
        self._hello_sent = True
        self._first_dial_settled.set()
        self._start_capability_discovery()
        # A completed failed boot probe gets another best-effort chance only
        # after registration reaches the server. Keeping this out of the outer
        # connection-attempt loop avoids repeatedly spawning native probes while
        # the server is offline. Successful or in-flight work is retained.
        if self._model_options_prewarm_task is not None:
            self._ensure_model_options_prewarm()
        self._ws = ws
        disk_status_task = asyncio.create_task(self._disk_status_loop(ws))
        readiness_task = asyncio.create_task(
            self._harness_readiness_loop(
                ws, published=(hello.configured_harnesses, hello.gateway_inference)
            )
        )
        recovery_task = asyncio.create_task(self._session_recovery_loop(ws))
        credential_probe_task = asyncio.create_task(self._credential_probe_loop())
        try:
            # Reports raised while disconnected must wait until registration;
            # the server cannot route them before this connection owns the host.
            for runner_id, report in list(self._unreported_exits.items()):
                del self._unreported_exits[runner_id]
                await self._report_runner_exit(
                    runner_id, report.error, had_connected=report.had_connected
                )
            _print_host_status(
                f"✓ Connected as {self._identity.name!r} "
                f"({self._identity.host_id}), {len(hello.runners)} live runner(s). "
                "Listening for sessions — Ctrl-C to disconnect.",
            )

            # Readiness refresh runs in its own task, never on this receive loop:
            # a harness probe that blocks (a hung CLI ``--version`` / ``auth
            # status``) must not delay ``ws.recv()`` or the inline keepalive pong
            # the server's watchdog counts as liveness, or it closes the tunnel
            # with ``4003 ping timeout``.
            while True:
                raw = await ws.recv()
                if (diagnostics := self._diagnostics_for(ws)) is not None:
                    diagnostics.frame_received()
                self._conn_frame_received = True
                if isinstance(raw, str):
                    # Connection-control frames decide whether this receive
                    # loop exits or reconnects, so handle them inline. Ordinary
                    # request frames run concurrently below; exceptions raised
                    # on those detached tasks are intentionally contained.
                    self._raise_connection_error_from_raw(raw)
                    # Each request frame is handled on its own task so a slow
                    # handler (a model-options CLI exec, a long git walk) can't
                    # head-of-line block the frames behind it — measured
                    # 0.3-1.3s of added session-create latency when a launch
                    # or stat queued behind one. Responses correlate by
                    # request_id, so completion order doesn't matter; the one
                    # ordering that does (launch vs stop) is preserved by
                    # _runner_lifecycle_lock in _dispatch_host_frame.
                    self._start_frame_task(ws, raw)
        finally:
            if (diagnostics := self._diagnostics_for(ws)) is not None:
                diagnostics.freeze()
            disk_status_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await disk_status_task
            recovery_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await recovery_task
            readiness_task.cancel()
            credential_probe_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await readiness_task
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await credential_probe_task
            await self._cancel_all_harness_logins()

    def _remember_disk_path(self, path: Path) -> None:
        if (
            SERVER_CAP_DISK_STATUS in self._server_capabilities
            and len(self._disk_paths) < DISK_STATUS_MAX_VOLUMES
        ):
            self._disk_paths.add(path)

    async def _disk_status_loop(
        self,
        ws: websockets.asyncio.client.ClientConnection,
    ) -> None:
        """Report free disk space on connect and every few minutes, to a server that reads it."""
        from omnigent.host.disk_status import (
            DISK_STATUS_INTERVAL_S,
            host_disk_paths,
            read_disk_volumes,
        )

        if SERVER_CAP_DISK_STATUS not in self._server_capabilities:
            return
        while True:
            paths = list(self._disk_paths)
            try:
                volumes = await asyncio.to_thread(read_disk_volumes, [*host_disk_paths(), *paths])
                self._disk_paths.difference_update(paths)
                for volume in volumes:
                    self._remember_disk_path(Path(volume.path))
            except Exception:
                _logger.exception("Host disk status probe failed")
                volumes = []
            if volumes:
                await self._send_text(ws, self._encode_frame(HostDiskStatusFrame(volumes=volumes)))
            await asyncio.sleep(DISK_STATUS_INTERVAL_S)

    async def _session_recovery_loop(self, ws: websockets.asyncio.client.ClientConnection) -> None:
        """Only opted-in hosts request recovery after their local state is ready."""
        from omnigent.session_recovery import RECOVERY_RETRY_S

        if not self._recover_interrupted_sessions:
            return
        while True:
            await self._send_text(
                ws,
                encode_host_frame(
                    HostRecoverSessionsFrame(
                        runners=self._alive_runner_ids(),
                    )
                ),
            )
            await asyncio.sleep(RECOVERY_RETRY_S)

    async def _harness_readiness_loop(
        self,
        ws: websockets.asyncio.client.ClientConnection,
        *,
        published: tuple[dict[str, HarnessAvailability] | None, dict[str, bool] | None]
        | None = None,
    ) -> None:
        """Refresh advisory capabilities without endangering the tunnel.

        :param published: Readiness and gateway backing the hello already
            reported; defaults to the current snapshot.
        """
        published_configured, published_gateway = (
            published
            if published is not None
            else (self._configured_harnesses, self._gateway_inference)
        )
        loop = asyncio.get_running_loop()
        next_quick = loop.time() + HARNESS_READINESS_REFRESH_INTERVAL_S
        next_full = loop.time() + HARNESS_READINESS_FULL_REFRESH_INTERVAL_S
        # Publish startup discovery as soon as it lands rather than on the next tick.
        startup_task = self._capability_init_task
        while True:
            publish_startup = False
            if startup_task is not None:
                # Also covers discovery that finished while the hello was sent.
                publish_startup = True
                await asyncio.wait({startup_task})
            else:
                await asyncio.sleep(max(0.0, min(next_quick, next_full) - loop.time()))
            startup_task = None
            now = loop.time()
            generation = self._capability_generation
            configured = self._configured_harnesses
            gateway = self._gateway_inference
            refresh_full = not publish_startup and (configured is None or now >= next_full)
            if not publish_startup and now >= next_quick:
                next_quick = now + HARNESS_READINESS_REFRESH_INTERVAL_S
                if not refresh_full and configured is not None:
                    try:
                        refresh_full = await asyncio.to_thread(
                            _unavailable_harness_became_ready, configured
                        )
                    except Exception:
                        _logger.exception("Host harness quick readiness probe failed")
            if refresh_full:
                latest = await self._probe_configured_harnesses(startup=False)
                latest_gateway = await self._probe_gateway_inference(startup=False)
                next_full = now + HARNESS_READINESS_FULL_REFRESH_INTERVAL_S
                new_configured = latest if latest is not None else configured
                new_gateway = latest_gateway if latest_gateway is not None else gateway
                if self._capability_generation == generation and (
                    new_configured != configured or new_gateway != gateway
                ):
                    self._replace_capabilities(new_configured, new_gateway)
            configured = self._configured_harnesses
            gateway = self._gateway_inference
            # Gateway backing without readiness waits: the readiness frame needs
            # readiness, which the next refresh or the next hello supplies.
            if configured is not None and (
                configured != published_configured or gateway != published_gateway
            ):
                await self._send_text(
                    ws,
                    self._encode_frame(
                        HostHarnessReadinessFrame(
                            configured_harnesses=configured,
                            harness_accounts=self._harness_accounts,
                            gateway_inference=gateway,
                        )
                    ),
                )
                published_configured = configured
                published_gateway = gateway

    def _raise_connection_error(self, frame: HostConnectionErrorFrame) -> None:
        """Raise the lifecycle exception requested by a server error frame."""
        message = f"Host connection failed during {frame.stage}: {frame.error}"
        if frame.retryable:
            raise HostRetryableConnectionError(message)
        raise HostConnectError(message)

    def _raise_connection_error_from_raw(self, raw: str) -> None:
        """Handle connection-level frames before request-task dispatch."""
        try:
            frame = decode_host_frame(raw)
        except ValueError:
            return
        if isinstance(frame, HostConnectionErrorFrame):
            self._raise_connection_error(frame)

    async def _raise_queued_connection_error(
        self, ws: websockets.asyncio.client.ClientConnection
    ) -> None:
        """Raise for a connection-error frame the server sent before closing *ws*, if any."""
        with contextlib.suppress(ConnectionClosed):
            while True:
                raw = await ws.recv()
                if isinstance(raw, str):
                    self._raise_connection_error_from_raw(raw)

    async def _serve_workspace_call(
        self, ws: websockets.asyncio.client.ClientConnection, frame: HostWorkspaceCallFrame
    ) -> None:
        """Answer a workspace call, kept findable by its request id until it ends."""
        from omnigent.host.workspace_service import serve_tunnel_call

        key = (id(ws), frame.request_id)
        task = asyncio.current_task()
        if task is not None:
            self._workspace_calls[key] = (frame.method, task)
        try:
            # Closed on cancel too, so a stopped read releases what it holds.
            async with contextlib.aclosing(
                serve_tunnel_call(self._workspace_reader, frame)
            ) as replies:
                # Reply per message so a long ReadFile stays within the per-reply timeout.
                async for reply in replies:
                    await self._send_text(ws, self._encode_frame(reply))
        finally:
            if self._workspace_calls.get(key, (None, None))[1] is task:
                del self._workspace_calls[key]

    def _cancel_workspace_call(
        self, ws: websockets.asyncio.client.ClientConnection, frame: HostWorkspaceCancelFrame
    ) -> None:
        """Stop a streaming read whose caller left; anything else runs on to its end."""
        from omnigent.host.workspace_methods import CANCELLABLE_STREAMS

        call = self._workspace_calls.get((id(ws), frame.request_id))
        if call is None:
            _logger.debug("No workspace call %s to cancel", frame.request_id)
            return
        method, task = call
        if method not in CANCELLABLE_STREAMS:
            _logger.debug("Workspace call %s (%s) can't be cancelled", frame.request_id, method)
            return
        task.cancel()

    def _start_frame_task(self, ws: websockets.asyncio.client.ClientConnection, raw: str) -> None:
        """Handle one inbound frame on its own task, off the receive loop.

        :param ws: The open tunnel connection, passed through to the handler.
        :param raw: The raw text frame received off the socket.
        :returns: None.
        """
        task = asyncio.create_task(self._run_frame_handler(ws, raw), name="host-frame")
        self._frame_tasks.add(task)
        task.add_done_callback(self._frame_tasks.discard)

    async def _quiesce_frame_tasks(self) -> None:
        """Cancel and await every in-flight host frame handler."""
        tasks = list(self._frame_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _drain_runner_stop_tasks(self) -> None:
        """Await retained runner teardown tasks until no producer remains."""
        while self._runner_stop_tasks:
            tasks = list(self._runner_stop_tasks)
            for task in tasks:
                try:
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                finally:
                    self._runner_stop_tasks.discard(task)

    async def _run_frame_handler(
        self, ws: websockets.asyncio.client.ClientConnection, raw: str
    ) -> None:
        """Run one frame handler, containing its failures.

        A handler failure must not tear down the tunnel — every queued frame
        (and the reconnect churn) would pay for one bad request. The server
        side times out or retries its unanswered request.

        :param ws: The open tunnel connection the handler replies on.
        :param raw: The raw text frame received off the socket.
        :returns: None.
        """
        started_at = time.monotonic()
        try:
            await self._handle_raw_message(ws, raw)
        except ConnectionClosed:
            # The tunnel died while this frame was in flight; the reconnect
            # loop owns recovery.
            _logger.debug("dropped frame result: tunnel closed mid-handling")
        except Exception as exc:
            failure_context = _host_frame_failure_context(raw)
            with runner_log_scope(failure_context.session_id, failure_context.runner_id):
                # Rebind the frame's IDs after the dispatch scope has unwound.
                _logger.exception(
                    "host frame handler failed",
                    extra=debug_event(
                        "host_frame_handler_failed",
                        session_id=failure_context.session_id,
                        host_id=getattr(getattr(self, "_identity", None), "host_id", None),
                        request_id=failure_context.request_id,
                        frame_kind=failure_context.frame_kind,
                        runner_id=failure_context.runner_id,
                        error_type=type(exc).__name__,
                        elapsed_ms=int((time.monotonic() - started_at) * 1000),
                    ),
                )

    async def _handle_raw_message(
        self, ws: websockets.asyncio.client.ClientConnection, raw: str
    ) -> None:
        """Decode one inbound text frame and route it to a handler.

        Host frames go to :meth:`_dispatch_host_frame`; a runner
        ``ping`` is answered with a ``pong`` inline; anything that
        decodes as neither is ignored (forward-compatible with frame
        types this host version doesn't know).

        :param ws: The open tunnel connection, used to send replies.
        :param raw: The raw text frame received off the socket.
        :returns: None.
        """
        try:
            frame = decode_host_frame(raw)
        except ValueError:
            # Not a host frame — it may be a runner ping (the tunnel
            # multiplexes both frame families over one socket).
            try:
                runner_frame = decode_frame(raw)
            except ValueError:
                return
            if isinstance(runner_frame, PingFrame):
                diagnostics = self._diagnostics_for(ws)
                if diagnostics is not None:
                    diagnostics.app_ping_received()
                await self._send_text(ws, encode_frame(PongFrame(ts=runner_frame.ts)))
                if diagnostics is not None:
                    diagnostics.app_pong_sent()
            return
        # Handle the frame inside a CONSUMER span parented on the trace
        # context the server stamped into the frame envelope, so the
        # host's work (and the result frame it sends back) nests under
        # the server request that triggered it.
        from omnigent.runtime import telemetry

        try:
            carrier = json.loads(raw)
        except ValueError:
            carrier = {}
        if not isinstance(carrier, dict):
            carrier = {}
        raw_kind = carrier.get("kind")
        kind = raw_kind if isinstance(raw_kind, str) else type(frame).__name__
        with telemetry.consume_frame_span(kind, carrier):
            await self._dispatch_host_frame(ws, frame)

    async def _dispatch_host_frame(
        self,
        ws: websockets.asyncio.client.ClientConnection,
        frame: object,
    ) -> None:
        """Handle a decoded host frame and send its result back.

        :param ws: The open tunnel connection, used to send the result.
        :param frame: A decoded host frame (one of the
            ``Host*Frame`` request types); unrecognized frame types are
            ignored.
        :returns: None.
        """
        if isinstance(frame, HostConnectionErrorFrame):
            # Defensive for direct callers; production handles this inline in
            # _serve_frames so detached request tasks cannot swallow it.
            self._raise_connection_error(frame)
        if not isinstance(frame, HostLaunchRunnerFrame | HostStopRunnerFrame):
            await self._wait_for_credential_setup()
        if isinstance(frame, HostLaunchRunnerFrame):
            completion: asyncio.Future[None] = asyncio.get_running_loop().create_future()
            if frame.binding_token.strip():
                self._track_pending_runner_launch(
                    token_bound_runner_id(frame.binding_token), completion
                )
            # Register before queuing; keep the lifecycle lock as the first
            # await so launch/stop frames still acquire it in arrival order.
            launch_fault: BaseException | None = None
            launch_result: HostLaunchRunnerResultFrame | None = None
            try:
                async with self._runner_lifecycle_lock:
                    launch_result = await self._handle_launch(frame)
            except Exception as exc:  # noqa: BLE001 — a pre-spawn fault still owes a result
                launch_fault = exc
                # Do not report failure after spawn: servers may terminate the
                # launch or revoke its binding before the runner connects.
                # Before the spawn no runner can connect, and staying silent
                # would make the server wait out its result timeout as if the
                # host were merely slow.
                if frame.request_id not in self._spawned_launch_requests:
                    launch_result = self._launch_failed(
                        frame,
                        f"host failed to handle the launch request: {exc}",
                        error_code=LAUNCH_HANDLER_FAILED_ERROR_CODE,
                    )
            finally:
                self._spawned_launch_requests.discard(frame.request_id)
                completion.set_result(None)
            if launch_result is not None:
                try:
                    await self._send_text(ws, self._encode_frame(launch_result))
                except ConnectionClosed:
                    if launch_fault is None:
                        raise
                    # The answer was lost with the tunnel; the fault (re-raised
                    # below, chain intact) is still the diagnostic to record.
            if launch_fault is not None:
                # Answered, but still unexplained: re-raise so the frame task
                # records the traceback, which is the only diagnostic an
                # unexpected fault leaves behind.
                raise launch_fault
        elif isinstance(frame, HostStopRunnerFrame):
            async with self._runner_lifecycle_lock:
                stopping_handle = self._claim_runner_for_stop(frame)
            stop_result = await self._finish_stop(frame, stopping_handle)
            await self._send_text(ws, self._encode_frame(stop_result))
        elif isinstance(frame, HostSessionStopStatusFrame):
            result = HostSessionStopStatusResultFrame(
                request_id=frame.request_id,
                session_id=frame.session_id,
                runner_id=frame.runner_id,
                status=await self._session_stop_status(frame.session_id, frame.runner_id),
            )
            await self._send_text(ws, self._encode_frame(result))
        elif isinstance(frame, HostRunnerStatusFrame):
            await self._send_text(ws, self._encode_frame(await self._handle_runner_status(frame)))
        elif isinstance(frame, HostStatFrame):
            # Even a single metadata lookup can block on a mounted filesystem.
            stat_result = await asyncio.to_thread(self._handle_stat, frame)
            await self._send_text(ws, self._encode_frame(stat_result))
        elif isinstance(frame, HostListDirFrame):
            # Stat-ing every entry can be slow on large or network-backed
            # directories; keep the tunnel's event loop free meanwhile.
            list_result = await asyncio.to_thread(self._handle_list_dir, frame)
            await self._send_text(ws, self._encode_frame(list_result))
        elif isinstance(frame, HostCreateDirFrame):
            create_dir_result = await asyncio.to_thread(self._handle_create_dir, frame)
            await self._send_text(ws, self._encode_frame(create_dir_result))
        elif isinstance(frame, HostCloneRepositoryFrame):
            # git runs for minutes; the owned-subprocess guard keeps the orphan
            # reaper from collecting its exit status.
            clone_result = await self._run_host_subprocess_in_thread(
                lambda: clone_repository(frame)
            )
            await self._send_text(ws, self._encode_frame(clone_result))
        elif isinstance(frame, HostInstallHarnessFrame):
            # The installer shells out (npm) and can run for minutes, so run
            # it off the event loop and reply when it completes.
            install_result = await self._run_host_subprocess_in_thread(
                lambda: self._handle_install_harness(frame)
            )
            if install_result.status == "ok":
                self._replace_capabilities(
                    install_result.configured_harnesses,
                    install_result.gateway_inference,
                )
            await self._send_text(ws, self._encode_frame(install_result))
        elif isinstance(frame, HostProbeAccountsFrame):
            await self._send_text(
                ws,
                self._encode_frame(await self._handle_probe_harness_accounts(frame)),
            )
        elif isinstance(frame, HostChromeProfileSetupSettingsFrame):
            self._chrome_profile_setup_json = json.dumps(frame.profile_setup)
        elif isinstance(frame, HostChromeProfileSetupConfigFrame):
            await self._send_text(
                ws, self._encode_frame(await self._handle_chrome_profile_setup_config(frame))
            )
        elif isinstance(frame, HostChromeCopySignInsFrame):
            await self._send_text(
                ws, self._encode_frame(await self._handle_chrome_copy_sign_ins(frame))
            )
        elif isinstance(frame, HostChromeBrowserConfigFrame):
            await self._send_text(
                ws, self._encode_frame(await self._handle_chrome_browser_config(frame))
            )
        elif isinstance(
            frame,
            HostChromeProfileSetupFrame
            | HostChromeProfileSetupCancelFrame
            | HostChromeProfileSetupStatusFrame
            | HostChromeProfileResetFrame,
        ):
            await self._send_text(
                ws, self._encode_frame(await self._handle_chrome_profile_frame(frame))
            )
        elif isinstance(frame, HostRefreshHarnessesFrame):
            refresh_result = await self._handle_refresh_harnesses(frame)
            if refresh_result.status == "ok":
                self._replace_capabilities(
                    refresh_result.configured_harnesses,
                    refresh_result.gateway_inference,
                )
            await self._send_text(ws, self._encode_frame(refresh_result))
        elif isinstance(frame, HostHarnessLoginFrame):
            await self._send_text(
                ws,
                self._encode_frame(await self._handle_harness_login(ws, frame)),
            )
        elif isinstance(frame, HostHarnessLoginCancelFrame):
            await self._send_text(
                ws,
                self._encode_frame(await self._handle_harness_login_cancel(frame)),
            )
        elif isinstance(frame, HostHarnessLogoutFrame):
            await self._send_text(
                ws,
                self._encode_frame(await self._handle_harness_logout(frame)),
            )
        elif isinstance(frame, HostStoreSecretFrame):
            # The credential write touches the OS keychain / config file, so run
            # it off the event loop and reply when it completes.
            secret_result = await self._run_host_subprocess_in_thread(
                lambda: self._handle_store_secret(frame)
            )
            if secret_result.status == "ok":
                self._replace_capabilities(
                    secret_result.configured_harnesses,
                    secret_result.gateway_inference,
                )
            await self._send_text(ws, self._encode_frame(secret_result))
        elif isinstance(frame, HostDetectCredentialsFrame):
            # Ambient detection may probe files / a localhost socket, so run it
            # off the event loop.
            credentials_result = await asyncio.to_thread(self._handle_detect_credentials, frame)
            await self._send_text(ws, self._encode_frame(credentials_result))
        elif isinstance(frame, HostCreateWorktreeFrame):
            self._remember_disk_path(Path(frame.repo_path).expanduser().parent)
            await self._send_text(
                ws, self._encode_frame(await self._handle_create_worktree(frame))
            )
        elif isinstance(frame, HostRemoveWorktreeFrame):
            await self._send_text(
                ws, self._encode_frame(await self._handle_remove_worktree(frame))
            )
        elif isinstance(frame, HostListWorktreesFrame):
            await self._send_text(ws, self._encode_frame(await self._handle_list_worktrees(frame)))
        elif isinstance(frame, HostWorkspaceCallFrame):
            await self._serve_workspace_call(ws, frame)
        elif isinstance(frame, HostWorkspaceCancelFrame):
            self._cancel_workspace_call(ws, frame)
        elif isinstance(frame, HostFsRequestFrame):
            # Git status and directory walks can block, so run the read
            # off the event loop and reply when it completes.
            fs_result = await asyncio.to_thread(self._handle_fs_request, frame)
            await self._send_text(ws, self._encode_frame(fs_result))
        elif isinstance(frame, HostFsWriteFrame):
            # gh/git writes can block; run off the event loop and reply back.
            fs_write_result = await asyncio.to_thread(self._handle_fs_write, frame)
            await self._send_text(ws, self._encode_frame(fs_write_result))
        elif isinstance(frame, HostSkillsFrame):
            skills_result = await asyncio.to_thread(self._handle_skills, frame)
            await self._send_text(ws, self._encode_frame(skills_result))
        elif isinstance(frame, HostPluginsFrame):
            plugins_result = await asyncio.to_thread(self._handle_plugins, frame)
            await self._send_text(ws, self._encode_frame(plugins_result))
        elif isinstance(frame, HostSkillContentFrame):
            content_result = await asyncio.to_thread(self._handle_skill_content, frame)
            await self._send_text(ws, self._encode_frame(content_result))
        elif isinstance(frame, HostSetMcpServerEnabledFrame):
            enabled_result = await asyncio.to_thread(self._handle_set_mcp_server_enabled, frame)
            await self._send_text(ws, self._encode_frame(enabled_result))
        elif isinstance(frame, HostMcpToolsFrame):
            tools_result = await self._handle_mcp_tools(frame)
            await self._send_text(ws, self._encode_frame(tools_result))
        elif isinstance(frame, HostHarnessStartupFrame):
            startup_result = await asyncio.to_thread(self._handle_harness_startup, frame)
            await self._send_text(ws, self._encode_frame(startup_result))
        elif isinstance(frame, HostMcpServersFrame):
            mcp_result = await asyncio.to_thread(self._handle_mcp_servers, frame)
            await self._send_text(ws, self._encode_frame(mcp_result))
        elif isinstance(frame, HostModelOptionsFrame):
            # Every dispatched frame already runs on its own task (see
            # _start_frame_task), so a cold harness probe here cannot stall
            # the receive loop — answer inline, with a crash converted to an
            # honest failed frame so the server's request future settles.
            try:
                options_result = await self._handle_model_options(frame)
            except Exception:
                _logger.exception("Model options resolution crashed for %r", frame.harness)
                options_result = HostModelOptionsResultFrame(
                    request_id=frame.request_id,
                    status="failed",
                    error=f"model options resolution crashed for {frame.harness!r}",
                )
            await self._send_text(ws, self._encode_frame(options_result))
        elif isinstance(frame, (HostImportLocalFrame, HostImportLocalByIdFrame)):
            # Streams one host.import_local_session per session (reads run off the
            # event loop inside), then a terminal host.import_local_done.
            await self._handle_import_local(ws, frame)
        elif isinstance(frame, HostImportLocalCancelFrame):
            import_task = self._import_tasks.get(frame.request_id)
            if import_task is not None:
                import_task.cancel()
        elif isinstance(frame, HostImportLocalProgressStopFrame):
            # The import keeps reading; only its heartbeat and progress frames stop.
            heartbeat = self._import_heartbeats.pop(frame.request_id, None)
            if heartbeat is not None:
                heartbeat.cancel()


def _generate_ucode_configs() -> None:
    """At host boot, have ucode generate the harnesses' gateway config (OSS connect).

    The OSS managed-connect gate: only when the host-only ``[omnigent]`` profile +
    broker sidecar are present (the owner linked Databricks via the connect flow)
    do we drive ucode, passing the broker command in the configure env so ucode
    mints per request and nothing lands on disk. The reusable run lives in
    :func:`omnigent.onboarding.ucode_setup.configure_ucode_for_sandbox` (a
    background, best-effort populate of ``~/.ucode/state.json``), which the
    managed lakebox launcher shares with ``use_pat=True`` against its injected PAT.

    Configures opencode too (alongside claude/codex/pi), overlapping host boot, so
    the runner never has to fall back to a synchronous on-demand ``ucode
    configure`` when opencode first launches — the slow path for opencode startup.
    """
    import configparser

    from omnigent.host.databricks_credential import (
        HOST_DATABRICKS_PROFILE,
        broker_token_command,
    )
    from omnigent.inference_config import binding_for_harness
    from omnigent.inner.databricks_executor import _read_databrickscfg_host
    from omnigent.onboarding.provider_config import load_config
    from omnigent.onboarding.ucode_setup import configure_ucode_for_sandbox

    try:
        workspace = _read_databrickscfg_host(HOST_DATABRICKS_PROFILE)
    except (configparser.Error, OSError, UnicodeError):
        _logger.warning(
            "Skipping managed gateway configuration: repair the Databricks profile file, "
            "then run omni setup."
        )
        return
    if not workspace:
        return
    bearer_command = broker_token_command(workspace)
    if not bearer_command:
        return  # no broker sidecar → not a managed connect host
    config = load_config()
    providers = config.get("providers")
    identities = {
        "claude": ("claude-native", "claude-sdk"),
        "codex": ("codex-native", "codex"),
        "pi": ("pi-native", "pi"),
        "opencode": ("opencode-native",),
    }
    agents: list[str] = []
    for agent, harnesses in identities.items():
        for harness in harnesses:
            binding = binding_for_harness(config, harness)
            provider = (
                providers.get(binding.provider)
                if binding and isinstance(providers, dict)
                else None
            )
            if binding is None or (
                isinstance(provider, dict)
                and provider.get("kind") == "databricks"
                and provider.get("connection") == "databricks"
            ):
                agents.append(agent)
                break
    if not agents:
        return
    # opencode is included here (unlike lakebox's claude/codex/pi ``--use-pat``
    # wrappers) so its config is ready at first launch instead of forcing a
    # synchronous on-demand ``ucode configure`` on the runner.
    configure_ucode_for_sandbox(
        HOST_DATABRICKS_PROFILE,
        agents=tuple(agents),
        extra_env={
            "DATABRICKS_BEARER_COMMAND": bearer_command,
            "DATABRICKS_CONFIG_PROFILE": HOST_DATABRICKS_PROFILE,
        },
    )


def run_host_process(
    server_url: str,
    config_path: Path | None = None,
    *,
    daemon_target: str | None = None,
    lifecycle_lock: DaemonLifecycleLock | None = None,
    interactive_shells: list[str] | None = None,
    server_still_ours: Callable[[], bool] | None = None,
    chrome_browser: bool = False,
) -> None:
    """Entry point for ``omnigent host``.

    Loads (or creates) the host identity from the ``host`` section
    of ``~/.omnigent/config.yaml``, then runs the host process.

    :param server_url: Server URL to connect to, e.g.
        ``"https://omnigent-app.databricksapps.com"``.
    :param config_path: Optional path to ``config.yaml``.
        Defaults to ``~/.omnigent/config.yaml``.
    :param daemon_target: Normalized registry target this process owns, e.g.
        ``"local"`` or a server URL. When given, the daemon binds its lifetime
        to that record (flock + self-terminate on delete/reassign). ``None``
        (the historical default) runs without the lifecycle guard.
    :param lifecycle_lock: A lock already acquired by an auto-launched daemon
        before it claimed the registry record. When provided, it is retained
        for the host process lifetime instead of acquiring another handle.
    :param interactive_shells: Optional shell inventory override for tests.
        By default the host discovers its installed shells once at startup.
    :param server_still_ours: Local-mode ownership check; see :class:`HostProcess`.
    :param chrome_browser: Run a host-owned Chrome for the Chrome browser tab
        (``--chrome-browser``), as the ``host.chrome_browser: host`` setting does.
    :raises SystemExit: With :data:`HOST_FATAL_EXIT_CODE` when the tunnel
        fails permanently (auth / authorization / outdated server, or a
        loopback server that is gone). The actionable cause is printed
        to stderr first.
    """
    from omnigent.cli_auth import pin_databricks_org_id
    from omnigent.telemetry.request_headers import set_client_component
    from omnigent.util.server_url import ServerUrl, is_workspace_hosted_url

    # Foreground (`omnigent host`) and daemon hosts both identify as the host.
    set_client_component("host")
    if is_workspace_hosted_url(server_url):
        # Foreground hosts need the same snapshot as auto-launched daemons.
        # Pinning absence prevents later login metadata retargeting runners.
        pin_databricks_org_id(server_url, ServerUrl.from_api_base(server_url).org_id)
    # Before any startup work logs, so its earliest debug-log rows are attributed.
    publish_origin_identity(server_url)
    # The loop prints and logs to the terminal; one that stops reading must not stall it.
    restore_terminal_stdio = nonblocking_terminal_stdio()
    try:
        host_log_path = configure_process_logging(
            "host",
            log_to_stderr=should_log_to_stderr() or sys.stderr.isatty(),
        )
        from omnigent.host import crash_reporting

        crash_reporting.install_host_crash_hooks()
        crash_reporting.set_host_exit_context(daemon_target=daemon_target)
        # Installed before any startup work, so a stop signal during e.g. the git
        # credential setup is still reported and drained.
        restore_signal_handlers = crash_reporting.install_host_signal_handlers()
    except BaseException:
        restore_terminal_stdio()
        raise
    # Report here rather than relying on sys.excepthook: the foreground CLI
    # catches crashes itself, so the hook never sees them.
    try:
        lifecycle_lost = _serve_host_until_exit(
            server_url,
            config_path,
            host_log_path=host_log_path,
            daemon_target=daemon_target,
            lifecycle_lock=lifecycle_lock,
            interactive_shells=interactive_shells,
            server_still_ours=server_still_ours,
            chrome_browser=chrome_browser,
        )
    except BaseException as exc:
        # A stop signal already being handled owns the exit: never returns then.
        crash_reporting.await_signal_exit()
        if isinstance(exc, KeyboardInterrupt):
            crash_reporting.report_host_exit("interrupted")
        elif isinstance(exc, SystemExit):
            code = 0 if exc.code is None else exc.code if isinstance(exc.code, int) else 1
            crash_reporting.report_host_exit("clean" if code == 0 else "exit", exit_code=code)
        else:
            crash_reporting.report_host_exit(
                "uncaught", exit_code=1, exc_info=(type(exc), exc, exc.__traceback__)
            )
        _finish_host_exit(restore_signal_handlers, restore_terminal_stdio)
        raise
    crash_reporting.await_signal_exit()
    crash_reporting.report_host_exit("lifecycle_lost" if lifecycle_lost else "clean", exit_code=0)
    _finish_host_exit(restore_signal_handlers, restore_terminal_stdio)


def _finish_host_exit(
    restore_signal_handlers: Callable[[], None],
    restore_terminal_stdio: Callable[[], None],
) -> None:
    """Drain the reported exit while still protected, then hand signals back.

    A stop signal during the drain waits for it and then dies by the signal;
    one after the handlers are restored takes its default action, with the
    exit row already delivered. The terminal streams are restored last, even
    if an earlier step raises.
    """
    from omnigent.host import crash_reporting

    try:
        crash_reporting.drain_debug_sink()
        restore_signal_handlers()
        crash_reporting.await_signal_exit()
    finally:
        restore_terminal_stdio()


def _serve_host_until_exit(
    server_url: str,
    config_path: Path | None,
    *,
    host_log_path: Path,
    daemon_target: str | None,
    lifecycle_lock: DaemonLifecycleLock | None,
    interactive_shells: list[str] | None,
    server_still_ours: Callable[[], bool] | None = None,
    chrome_browser: bool = False,
) -> bool:
    """Run the host until it exits; see :func:`run_host_process`.

    :returns: Whether the daemon exited because it lost its registry record.
    """
    from omnigent.host import crash_reporting

    # Initialize tracing so the host daemon exports its own spans
    # (e.g. handling launch_runner / stat / list_dir frames) into the
    # same distributed trace as the server that requested them. The
    # daemon inherits OTEL_*/MLFLOW_* config from the launching CLI.
    from omnigent.runtime import telemetry

    telemetry.init("omni-host")

    from omnigent.host.identity import export_configured_slice_key, host_config_path

    path = host_config_path(config_path)
    export_configured_slice_key(path)
    try:
        identity = load_or_create_host_identity(path)
    except ValueError as exc:
        crash_reporting.report_host_exit(
            "identity_error", exit_code=HOST_FATAL_EXIT_CODE, error=str(exc)
        )
        _print_host_status(
            f"\n✗ Could not start host.\n{exc}",
            stderr=True,
        )
        raise SystemExit(HOST_FATAL_EXIT_CODE) from None
    crash_reporting.set_host_exit_context(host_id=identity.host_id)
    crash_reporting.log_host_started()
    if not path.exists():
        _print_host_status(f"Auto-generated {path} ({identity.host_id}, name: {identity.name})")
    # User-facing: the display form (workspace /omnigent URL with ?o= when
    # known) — the API mount is an implementation detail.
    from omnigent.util.server_url import display_server_url

    _print_host_status(
        f"Connecting to {display_server_url(server_url)} as {identity.name!r} ({identity.host_id})"
    )
    # Tell the user where logs land up front — `omnigent host` used to run
    # silently, so a stuck/quiet host gave no hint where to look. Session
    # work goes to per-runner files under the runner dir (the exact
    # file is printed when each runner launches). The host process's
    # own diagnostics go to the host destination.
    _print_host_status(f"Session logs: {display_log_path(_runner_log_dir())}/")
    _print_host_status(f"This host's log: {display_log_path(host_log_path)}")
    from omnigent.cli_diagnostics import current_cli_log_path

    _cli_log = current_cli_log_path()
    if _cli_log is not None and _cli_log != host_log_path:
        _print_host_status(f"CLI diagnostics: {display_log_path(_cli_log)}")

    return _serve_identified_host(
        server_url,
        identity,
        path,
        daemon_target=daemon_target,
        lifecycle_lock=lifecycle_lock,
        interactive_shells=interactive_shells,
        server_still_ours=server_still_ours,
        chrome_browser=chrome_browser,
    )


def _dial_gate_open() -> bool:
    """Return whether the launcher's dial gate is open, or it named none."""
    from omnigent.host.identity_env import HOST_DIAL_GATE_ENV_VAR

    gate = os.environ.get(HOST_DIAL_GATE_ENV_VAR, "").strip()
    return not gate or os.path.exists(gate)


def _dial_gate_abandoned() -> bool:
    """Return whether the launcher wrote that it gave up on this launch."""
    from omnigent.host.identity_env import HOST_DIAL_GATE_ABANDONED, HOST_DIAL_GATE_ENV_VAR

    gate = os.environ.get(HOST_DIAL_GATE_ENV_VAR, "").strip()
    if not gate:
        return False
    try:
        return Path(gate).read_text(encoding="utf-8").strip() == HOST_DIAL_GATE_ABANDONED
    except OSError:
        return False


def _block_until_dial_gate_opens() -> None:
    """Sleep on the calling thread until the dial gate opens or its wait runs out."""
    deadline = time.monotonic() + _DIAL_GATE_MAX_WAIT_S
    while not _dial_gate_open() and time.monotonic() < deadline:
        time.sleep(_DIAL_GATE_POLL_S)


def _set_up_owner_credentials(server_url: str, host_id: str) -> None:
    """Apply the owner's GitHub and Databricks credentials to this host.

    :param server_url: Server base URL, e.g. ``"https://omnigent.example.com"``.
    :param host_id: This host's id, e.g. ``"host_a1b2c3d4"``.
    """
    # Executor-agnostic owner credentials: the host runs in every executor and
    # holds the launch token, so no launcher injects anything provider-specific.
    # All of it is best-effort and a no-op outside a managed sandbox.
    from omnigent.git_credential_github import begin_host_github_setup, start_host_gh_refresh
    from omnigent.host.databricks_credential import configure_host_databricks

    # Both brokers must answer first, so the GitHub request is in flight while
    # the Databricks one runs here.
    finish_github_setup = begin_host_github_setup(server_url, host_id)
    # Databricks: write the owner's workspace as a ``~/.databrickscfg`` profile so
    # model serving and MCP route through their Databricks Unity Gateway.
    configure_host_databricks(server_url, host_id)
    _block_until_dial_gate_opens()
    # GitHub: make the broker git's credential helper, attribute commits to the
    # owner, and write their token into gh's hosts.yml (gh ignores git's helper).
    finish_github_setup()
    # gh reads a static hosts.yml, so a thread re-writes it before the token
    # expires (~8h). It runs even when the startup write failed.
    start_host_gh_refresh(server_url, host_id)

    _generate_ucode_configs()


def _begin_owner_credential_setup(server_url: str, host_id: str) -> threading.Event | None:
    """Apply the owner's credentials without holding up a launch-token host's dial.

    Only a host the server launched has credentials to fetch, and it fetches
    them from that server. It does so on a thread while the host dials and
    registers; :class:`HostProcess` serves no request until the event is set.
    Any other host has nothing to wait for, so setup runs here.

    :param server_url: Server base URL, e.g. ``"https://omnigent.example.com"``.
    :param host_id: This host's id, e.g. ``"host_a1b2c3d4"``.
    :returns: An event set when setup has finished, or ``None`` when it already has.
    """
    from omnigent.host.identity import HOST_TOKEN_ENV_VAR

    if not os.environ.get(HOST_TOKEN_ENV_VAR):
        _set_up_owner_credentials(server_url, host_id)
        return None
    finished = threading.Event()

    def run() -> None:
        try:
            _set_up_owner_credentials(server_url, host_id)
        except Exception:  # best-effort: the host serves without them
            _logger.exception("Owner credential setup failed")
        finally:
            finished.set()

    threading.Thread(target=run, name="host-credential-setup", daemon=True).start()
    return finished


def _serve_identified_host(
    server_url: str,
    identity: HostIdentity,
    path: Path,
    *,
    daemon_target: str | None,
    lifecycle_lock: DaemonLifecycleLock | None,
    interactive_shells: list[str] | None,
    server_still_ours: Callable[[], bool] | None,
    chrome_browser: bool,
) -> bool:
    """Connect the identified host and serve until it exits.

    :param path: The host's config file, e.g. ``~/.omnigent/config.yaml``.
    :returns: Whether the daemon exited because it lost its registry record.
    """
    from omnigent.host import crash_reporting
    from omnigent.util.server_url import display_server_url

    zygote = claim_prestarted_runner_zygote()
    credential_setup = _begin_owner_credential_setup(server_url, identity.host_id)

    from omnigent.host.chrome_browser_host import (
        ChromeProfileInUseError,
        configure_chrome_browser_host,
    )
    from omnigent.process_logging import data_dir

    chrome_browser_host: ChromeBrowserHost | None = None
    try:
        chrome_browser_host = configure_chrome_browser_host(
            data_dir(), config_path=path, requested=chrome_browser
        )
    except ChromeProfileInUseError as exc:
        # Launching would kill the other host's Chrome and wipe its tab records.
        _print_host_status(f"✗ Chrome browser: {exc}", stderr=True)
    if chrome_browser_host is not None:
        _print_host_status(f"Chrome browser: host-owned Chrome on {chrome_browser_host.cdp_url}")

    if lifecycle_lock is None and daemon_target is not None:
        lifecycle_lock = DaemonLifecycleLock.for_target(daemon_target)
    host = HostProcess(
        identity,
        server_url,
        lifecycle_lock=lifecycle_lock,
        interactive_shells=interactive_shells,
        host_extension=load_host_extension(),
        server_still_ours=server_still_ours,
        chrome_browser=chrome_browser_host,
        chrome_browser_requested=chrome_browser,
        config_path=path,
        zygote=zygote,
        credential_setup=credential_setup,
    )
    crash_reporting.set_hangup_callback(host.signal_runners_finish_work)
    try:
        asyncio.run(host.run())
    except HostConnectError as exc:
        # Fail loud: a permanent connection failure must not look like the
        # process is still working. Print the cause + fix, then exit non-zero
        # instead of the old behavior of reconnecting silently forever.
        # The dedicated code (not a bare 1) tells a supervisor this can never
        # succeed, so it stops retrying instead of looping on a bad credential.
        crash_reporting.report_host_exit(
            "fatal_connect", exit_code=HOST_FATAL_EXIT_CODE, error=str(exc)
        )
        _print_host_status(
            f"\n✗ Could not connect to {display_server_url(server_url)}.\n{exc}",
            stderr=True,
        )
        raise SystemExit(HOST_FATAL_EXIT_CODE) from exc
    finally:
        # Serving is over: drop the callback so a hangup during the exit-drain
        # window cannot signal runners through a torn-down host.
        crash_reporting.set_hangup_callback(None)
        crash_reporting.set_signal_exit_callback(None)
    return host.lifecycle_lost
