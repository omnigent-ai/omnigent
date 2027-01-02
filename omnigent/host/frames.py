"""Host tunnel frame schema for ``omnigent host``.

Host-specific frame kinds, all JSON (see :class:`HostFrameKind`),
plus reuse of ``PingFrame``/``PongFrame`` from the runner tunnel
for keepalive.

Host frames carry only control messages (launch/stop runner
requests and their results). They do NOT carry HTTP
request/response traffic — runners connect directly to the server
with their own tunnels.

This module is intentionally separate from the runner tunnel's
``frames.py`` to keep the two protocols partitioned. The runner
module has a closed ``FrameKind`` enum and ``decode_frame`` match
statement that handles all runner frame kinds. Adding host kinds
there would force runner-side decoders to handle frames they never
see.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import math
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from enum import Enum
from os import PathLike
from typing import Any, NoReturn
from urllib.parse import urlsplit

from pydantic import ValidationError

from omnigent.entities.scheduled_task import ScheduledRunLogContext
from omnigent.harness_accounts import HarnessAccounts, normalize_harness_accounts
from omnigent.harness_availability import (
    HARNESS_CLI_UNRESPONSIVE,
    HARNESS_TMUX_UNAVAILABLE,
    HARNESS_VERSION_TOO_LOW,
    HarnessAvailability,
    is_harness_availability,
)
from omnigent.host.harness_startup import HarnessStartup
from omnigent.inner.native_attachments import (
    CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
    CAP_FILESYSTEM_ATTACHMENTS,
)
from omnigent.scheduled_context import parse_scheduled_run
from omnigent.util.json_types import JsonObject as _JsonObject
from omnigent.util.tunnel_limits import RUNNER_TUNNEL_MAX_MESSAGE_BYTES

# Structured error code carried in ``HostLaunchRunnerResultFrame.error_code``
# when the host refuses a launch because the session's harness is not
# configured on that machine (CLI missing or no default credential). Shared
# by the daemon (producer), server (maps it to
# ``ErrorCode.HARNESS_NOT_CONFIGURED``), and tests.
HARNESS_NOT_CONFIGURED_ERROR_CODE = "harness_not_configured"

# when the host refuses a launch because the session's workspace directory
# does not exist on the host and could not be recreated. Shared by the daemon
# (producer) and server (consumer) so both can handle it structurally.
WORKSPACE_MISSING_ERROR_CODE = "workspace_missing"

# when the host's launch handler raised before any runner process was spawned
# (a post-spawn fault is not reported as a failure). Unlike the codes above
# this is not a categorical refusal: the server cannot describe the cause from
# its own state, so it stays a generic failure.
LAUNCH_HANDLER_FAILED_ERROR_CODE = "launch_handler_failed"

# Separates the summary of ``HostRunnerExitedFrame.error`` from the runner's log
# tail, whose last line the server keeps when it shortens the report for storage.
RUNNER_LOG_TAIL_HEADING = "--- runner log tail ---"

# Capability tokens a host advertises in ``HostHelloFrame.capabilities``. A token
# is present only in builds that have the feature, so the server gates on
# presence — no host-version table to maintain, and a build that lacks the
# feature simply omits the token (older hosts send no ``capabilities`` at all).
# The runner intercepts codex ``/side`` and forks an ephemeral side-chat thread:
CAP_CODEX_SIDE_CHAT = "codex_side_chat"
CAP_CODEX_SIDE_CHAT_RESUME = "codex_side_chat_resume"
# The runner starts a codex-native session whose collaboration-mode label is
# ``plan`` (armed on the New Session screen) in Codex Plan mode:
CAP_CODEX_PLAN_AT_LAUNCH = "codex_plan_at_launch"
# The host answers ``host.mcp_servers`` with its user-level MCP inventory:
CAP_MCP_INVENTORY = "mcp_inventory"
# Exact session and generation teardown evidence, retained after process exit.
CAP_SESSION_STOP_STATUS = "session_stop_status"
CAP_HARNESS_STARTUP = "harness_startup"
CAP_PLUGINS = "plugins"
CAP_SKILL_CONTENT = "skill_content"
CAP_WORKFLOWS = "workflows"
CAP_MCP_TOOLS = "mcp_tools"
CAP_MCP_SERVER_ENABLED = "mcp_server_enabled"
CAP_REFRESH_HARNESSES = "refresh_harnesses"
CAP_HARNESS_ACCOUNTS = "harness_accounts"
CAP_HARNESS_LOGIN = "harness_login"
# Host answers harness-report reads and runs verified harness CLI updates.
CAP_HARNESS_REPORT = "harness_report"
CAP_MCP_REGISTRY = "mcp_registry"
CAP_TCP_EGRESS = "tcp_egress"
# The host bounds a whole worktree create by ``HostCreateWorktreeFrame.timeout_s``:
CAP_WORKTREE_CREATE_BUDGET = "worktree_create_budget"
# The host clones a git repository into a new directory (``host.clone_repository``):
CAP_CLONE_REPOSITORY = "clone_repository"
# The host answers ``host.workspace_call`` (the workspace API through the server).
CAP_WORKSPACE_API = "workspace_api"
# The host's runners accept session messages up to ``SESSION_MESSAGE_MAX_CHARS``
# (32,000) instead of 8,000, so automations can send long instructions:
CAP_LONG_SESSION_MESSAGES = "long_session_messages"
# The host's runners ship the ``import-memory`` framework skill, so the server may
# list it; an older runner cannot load its content:
CAP_MEMORY_IMPORT_SKILL = "memory_import_skill"
# The host's runners ship the ``orchestrator`` framework skill and the
# ``sys_trigger_subscription_update`` tool, so the server may list the skill:
CAP_ORCHESTRATOR_SKILL = "orchestrator_skill"
# The host's runners keep the framework skills a session-init offers its session,
# such as ``setup-project``, so the server may list them for that session:
CAP_SESSION_SKILLS = "session_skills"
# The host accepts ``host.chrome_profile_setup_settings`` and passes the setting
# to its runners' Chrome browser tab:
CAP_CHROME_PROFILE_SETUP = "chrome_profile_setup"
# The host runs ``host.chrome_profile_setup*`` and ``host.chrome_profile_reset``
# for its host-owned Chrome:
CAP_CHROME_PROFILE_SETUP_FLOW = "chrome_profile_setup_flow"
# The host's setup takes a ``start_url`` and runs without a profile setup
# setting, and its setup status says whether it can open the sign-in window:
CAP_CHROME_MANUAL_SIGN_IN = "chrome_manual_sign_in"
# The host reads and saves its own profile setup setting
# (``host.chrome_profile_setup_config``), which its runners use when the server sends none:
CAP_CHROME_PROFILE_SETUP_CONFIG = "chrome_profile_setup_config"
# The host copies the owner's cookies for chosen sites from their everyday
# Google Chrome into its running host-owned Chrome (``host.chrome_copy_sign_ins``):
CAP_CHROME_COPY_SIGN_INS = "chrome_copy_sign_ins"
# The copy also takes ``all_sites``: every site in the owner's everyday Chrome.
CAP_CHROME_COPY_ALL_SIGN_INS = "chrome_copy_all_sign_ins"
# A copy result names at most this many sites per list; one of every site gives totals too.
MAX_REPORTED_COPY_SITES = 50
# The host turns its host-owned Chrome on or off without a restart and saves it as
# ``host.chrome_browser`` (``host.chrome_browser_config``):
CAP_CHROME_BROWSER_CONFIG = "chrome_browser_config"
# The host leaves unread the sessions a re-run lists in ``skip_external_session_ids``
# (``host.import_local``), and counts them as skipped on its done frame:
CAP_IMPORT_SKIP_KNOWN = "import_skip_known"

# Every capability THIS build supports; reported verbatim in the hello frame.
HOST_CAPABILITIES: list[str] = [
    CAP_CODEX_SIDE_CHAT,
    CAP_CODEX_SIDE_CHAT_RESUME,
    CAP_CODEX_PLAN_AT_LAUNCH,
    CAP_FILESYSTEM_ATTACHMENTS,
    CAP_FILESYSTEM_ATTACHMENT_DELIVERY,
    CAP_PLUGINS,
    CAP_SKILL_CONTENT,
    CAP_WORKFLOWS,
    CAP_MCP_TOOLS,
    CAP_MCP_SERVER_ENABLED,
    CAP_MCP_REGISTRY,
    CAP_TCP_EGRESS,
    CAP_MCP_INVENTORY,
    CAP_SESSION_STOP_STATUS,
    CAP_HARNESS_STARTUP,
    CAP_REFRESH_HARNESSES,
    CAP_WORKTREE_CREATE_BUDGET,
    CAP_HARNESS_ACCOUNTS,
    CAP_HARNESS_LOGIN,
    CAP_HARNESS_REPORT,
    CAP_CLONE_REPOSITORY,
    CAP_LONG_SESSION_MESSAGES,
    CAP_MEMORY_IMPORT_SKILL,
    CAP_ORCHESTRATOR_SKILL,
    CAP_SESSION_SKILLS,
    CAP_CHROME_PROFILE_SETUP,
    CAP_CHROME_PROFILE_SETUP_FLOW,
    CAP_CHROME_MANUAL_SIGN_IN,
    CAP_CHROME_PROFILE_SETUP_CONFIG,
    CAP_CHROME_BROWSER_CONFIG,
    CAP_IMPORT_SKIP_KNOWN,
]
# The copy reads Chrome's key from the macOS Keychain, so only Macs offer it.
if sys.platform == "darwin":
    HOST_CAPABILITIES.extend([CAP_CHROME_COPY_SIGN_INS, CAP_CHROME_COPY_ALL_SIGN_INS])
# The workspace API needs the optional `omnigent[workspace-api]` extra.
if importlib.util.find_spec("connectrpc") is not None:
    HOST_CAPABILITIES.append(CAP_WORKSPACE_API)

# Server capabilities, advertised on the tunnel's WebSocket upgrade response (the
# server sends no frame before the host's hello). Older servers send no header.
SERVER_CAPABILITIES_HEADER = "X-Omnigent-Server-Capabilities"
# The server accepts ``"tmux-unavailable"`` readiness. An older server's live
# readiness decoder rejects the whole frame for it, so hosts down-map it to True.
SERVER_CAP_TMUX_READINESS = "tmux_readiness"
SERVER_CAP_DISK_STATUS = "disk_status"
SERVER_CAPABILITIES: list[str] = [SERVER_CAP_TMUX_READINESS, SERVER_CAP_DISK_STATUS]


def parse_server_capabilities(header_value: str | None) -> frozenset[str]:
    """Parse the comma-separated :data:`SERVER_CAPABILITIES_HEADER` value.

    :param header_value: Raw header value, e.g. ``"tmux_readiness"``, or ``None``.
    :returns: The advertised capability tokens; empty for an older server.
    """
    if not header_value:
        return frozenset()
    return frozenset(token.strip() for token in header_value.split(",") if token.strip())


def frame_for_server(frame: HostFrame, server_capabilities: frozenset[str]) -> HostFrame:
    """Down-map readiness states the connected server can't decode.

    ``"tmux-unavailable"`` only replaces ``True``, so the older server gets the
    readiness it saw before tmux was checked. ``False`` would make it offer the
    CLI installer for a CLI that is already installed; with ``True`` the launch
    fails with the terminal's own "install tmux" error instead.

    :param frame: Any host frame; only frames with a readiness map change.
    :param server_capabilities: Tokens from :func:`parse_server_capabilities`.
    :returns: *frame*, or a copy whose ``"tmux-unavailable"`` entries read
        ``True`` for a server without :data:`SERVER_CAP_TMUX_READINESS`.
    """
    if not isinstance(
        frame,
        HostHelloFrame
        | HostHarnessReadinessFrame
        | HostInstallHarnessResultFrame
        | HostRefreshHarnessesResultFrame
        | HostHarnessLoginCompletedFrame
        | HostHarnessLogoutResultFrame
        | HostStoreSecretResultFrame,
    ):
        return frame
    configured = frame.configured_harnesses
    if (
        not configured
        or SERVER_CAP_TMUX_READINESS in server_capabilities
        or HARNESS_TMUX_UNAVAILABLE not in configured.values()
    ):
        return frame
    downgraded: dict[str, HarnessAvailability] = {
        harness: True if availability == HARNESS_TMUX_UNAVAILABLE else availability
        for harness, availability in configured.items()
    }
    return replace(frame, configured_harnesses=downgraded)


def workspace_missing_message(workspace: str | PathLike[str] | None) -> str:
    """Build the canonical text of a workspace-missing launch refusal.

    Single source for both the host that emits the refusal and the server
    that rebuilds the client-facing message from its own authorized
    workspace, so the two spellings cannot drift apart.

    :param workspace: Session workspace path, e.g. ``"/home/me/proj"``.
    :returns: The refusal reason, e.g.
        ``"workspace path does not exist: /home/me/proj"``.
    """
    return f"workspace path does not exist: {workspace}"


def classify_launch_refusal(
    error_code: str | None,
    error: str | None,
    workspace: str | PathLike[str] | None,
) -> str | None:
    """Categorize a launch failure as one of the safe refusal codes.

    A refusal is safe to surface when no runner can ever connect and the
    server can describe the cause from its own state. Callers must treat
    every other failure as generic and must not echo the host's text.

    :param error_code: ``HostLaunchRunnerResultFrame.error_code``; ``None``
        for uncategorized failures and from hosts too old to send it.
    :param error: The host's human-readable failure text.
    :param workspace: The server's authorized workspace for the session.
    :returns: :data:`HARNESS_NOT_CONFIGURED_ERROR_CODE`,
        :data:`WORKSPACE_MISSING_ERROR_CODE`, or ``None`` when the failure
        is not a safe categorical refusal.
    """
    if error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE:
        return HARNESS_NOT_CONFIGURED_ERROR_CODE
    if error_code == WORKSPACE_MISSING_ERROR_CODE:
        return WORKSPACE_MISSING_ERROR_CODE
    # Rolling upgrade: an older host sends this exact categorical reason
    # with no error_code.
    if error_code is None and error == workspace_missing_message(workspace):
        return WORKSPACE_MISSING_ERROR_CODE
    return None


class HostFrameKind(str, Enum):
    """All host frame kinds; the value is the JSON wire string."""

    RECOVER_SESSIONS = "host.recover_sessions"
    HELLO = "host.hello"
    CONNECTION_ERROR = "host.connection_error"
    HARNESS_READINESS = "host.harness_readiness"
    DISK_STATUS = "host.disk_status"
    LAUNCH_RUNNER = "host.launch_runner"
    LAUNCH_RUNNER_RESULT = "host.launch_runner_result"
    STOP_RUNNER = "host.stop_runner"
    STOP_RUNNER_RESULT = "host.stop_runner_result"
    RUNNER_EXITED = "host.runner_exited"
    SESSION_STOP_STATUS = "host.session_stop_status"
    SESSION_STOP_STATUS_RESULT = "host.session_stop_status_result"
    RUNNER_STATUS = "host.runner_status"
    RUNNER_STATUS_RESULT = "host.runner_status_result"
    STAT = "host.stat"
    STAT_RESULT = "host.stat_result"
    LIST_DIR = "host.list_dir"
    LIST_DIR_RESULT = "host.list_dir_result"
    CREATE_WORKTREE = "host.create_worktree"
    CREATE_WORKTREE_RESULT = "host.create_worktree_result"
    REMOVE_WORKTREE = "host.remove_worktree"
    REMOVE_WORKTREE_RESULT = "host.remove_worktree_result"
    LIST_WORKTREES = "host.list_worktrees"
    LIST_WORKTREES_RESULT = "host.list_worktrees_result"
    CREATE_DIR = "host.create_dir"
    CREATE_DIR_RESULT = "host.create_dir_result"
    CLONE_REPOSITORY = "host.clone_repository"
    CLONE_REPOSITORY_RESULT = "host.clone_repository_result"
    INSTALL_HARNESS = "host.install_harness"
    INSTALL_HARNESS_RESULT = "host.install_harness_result"
    REFRESH_HARNESSES = "host.refresh_harnesses"
    REFRESH_HARNESSES_RESULT = "host.refresh_harnesses_result"
    HARNESS_REPORT = "host.harness_report"
    HARNESS_REPORT_RESULT = "host.harness_report_result"
    UPDATE_HARNESS = "host.update_harness"
    UPDATE_HARNESS_RESULT = "host.update_harness_result"
    PROBE_HARNESS_ACCOUNTS = "host.probe_harness_accounts"
    PROBE_HARNESS_ACCOUNTS_RESULT = "host.probe_harness_accounts_result"
    HARNESS_LOGIN = "host.harness_login"
    HARNESS_LOGIN_RESULT = "host.harness_login_result"
    HARNESS_LOGIN_CANCEL = "host.harness_login_cancel"
    HARNESS_LOGIN_CANCEL_RESULT = "host.harness_login_cancel_result"
    HARNESS_LOGIN_COMPLETED = "host.harness_login_completed"
    HARNESS_LOGOUT = "host.harness_logout"
    HARNESS_LOGOUT_RESULT = "host.harness_logout_result"
    STORE_SECRET = "host.store_secret"
    STORE_SECRET_RESULT = "host.store_secret_result"
    DETECT_CREDENTIALS = "host.detect_credentials"
    DETECT_CREDENTIALS_RESULT = "host.detect_credentials_result"
    FS_REQUEST = "host.fs_request"
    FS_RESULT = "host.fs_result"
    WORKSPACE_CALL = "host.workspace_call"
    WORKSPACE_REPLY = "host.workspace_reply"
    WORKSPACE_CANCEL = "host.workspace_cancel"
    FS_WRITE_REQUEST = "host.fs_write_request"
    MODEL_OPTIONS = "host.model_options"
    MODEL_OPTIONS_RESULT = "host.model_options_result"
    SKILLS = "host.skills"
    SKILLS_RESULT = "host.skills_result"
    PLUGINS = "host.plugins"
    PLUGINS_RESULT = "host.plugins_result"
    SKILL_CONTENT = "host.skill_content"
    SKILL_CONTENT_RESULT = "host.skill_content_result"
    SET_MCP_SERVER_ENABLED = "host.set_mcp_server_enabled"
    SET_MCP_SERVER_ENABLED_RESULT = "host.set_mcp_server_enabled_result"
    MCP_TOOLS = "host.mcp_tools"
    MCP_TOOLS_RESULT = "host.mcp_tools_result"
    HARNESS_STARTUP = "host.harness_startup"
    HARNESS_STARTUP_RESULT = "host.harness_startup_result"
    MCP_SERVERS = "host.mcp_servers"
    MCP_SERVERS_RESULT = "host.mcp_servers_result"
    IMPORT_LOCAL = "host.import_local"
    IMPORT_LOCAL_BY_ID = "host.import_local_by_id"
    IMPORT_LOCAL_SESSION = "host.import_local_session"
    IMPORT_LOCAL_SESSION_CHUNK = "host.import_local_session_chunk"
    IMPORT_LOCAL_DONE = "host.import_local_done"
    IMPORT_LOCAL_PROGRESS = "host.import_local_progress"
    IMPORT_LOCAL_CANCEL = "host.import_local_cancel"
    IMPORT_LOCAL_PROGRESS_STOP = "host.import_local_progress_stop"
    CHROME_PROFILE_SETUP_SETTINGS = "host.chrome_profile_setup_settings"
    CHROME_PROFILE_SETUP = "host.chrome_profile_setup"
    CHROME_PROFILE_SETUP_RESULT = "host.chrome_profile_setup_result"
    CHROME_PROFILE_SETUP_CANCEL = "host.chrome_profile_setup_cancel"
    CHROME_PROFILE_SETUP_CANCEL_RESULT = "host.chrome_profile_setup_cancel_result"
    CHROME_PROFILE_SETUP_COMPLETED = "host.chrome_profile_setup_completed"
    CHROME_PROFILE_SETUP_STATUS = "host.chrome_profile_setup_status"
    CHROME_PROFILE_SETUP_STATUS_RESULT = "host.chrome_profile_setup_status_result"
    CHROME_PROFILE_RESET = "host.chrome_profile_reset"
    CHROME_PROFILE_RESET_RESULT = "host.chrome_profile_reset_result"
    CHROME_PROFILE_SETUP_CONFIG = "host.chrome_profile_setup_config"
    CHROME_PROFILE_SETUP_CONFIG_RESULT = "host.chrome_profile_setup_config_result"
    CHROME_COPY_SIGN_INS = "host.chrome_copy_sign_ins"
    CHROME_COPY_SIGN_INS_RESULT = "host.chrome_copy_sign_ins_result"
    CHROME_BROWSER_CONFIG = "host.chrome_browser_config"
    CHROME_BROWSER_CONFIG_RESULT = "host.chrome_browser_config_result"


# ── Frame dataclasses ────────────────────────────────────


@dataclass
class HostHelloFrame:
    """Host's first frame on a fresh tunnel.

    :param version: Host software version, e.g. ``"0.1.0"``.
    :param frame_protocol_version: Wire-protocol major. Server
        refuses on major mismatch.
    :param name: Human-readable host name from ``config.yaml``,
        e.g. ``"corey-laptop"``.
    :param runners: Runner IDs currently alive on this host.
        Enables state reconciliation on reconnect — the server
        diffs this against sessions in the DB.
    :param configured_harnesses: Per-harness readiness on this
        machine, e.g. ``{"claude-sdk": True, "codex": False}``
        (see ``omnigent.onboarding.harness_readiness``). Keys
        cover every accepted harness spelling. ``None`` means
        unknown (an older host, or a startup probe that failed) — never
        treat ``None`` as "nothing is configured". Changes arrive in
        :class:`HostHarnessReadinessFrame`; launch-time checks remain
        authoritative.
    :param gateway_inference: Per-harness flag for whether that family's
        launch on this host resolves AI-Gateway-backed inference, e.g.
        ``{"claude-native": True, "codex": False}`` (see
        ``omnigent.gateway_inference``). A family that could not be evaluated
        is omitted. ``None`` means unknown (an older host, or a startup probe
        that failed) — never treat it as "nothing is gateway-backed".
    :param interactive_shells: Ordered interactive shells installed on this
        machine, with its login shell first. ``None`` means an older host did
        not report an inventory.
    :param capabilities: Optional build-capability tokens this host advertises
        (see ``HOST_CAPABILITIES`` / ``CAP_*``). Empty from an older host that
        predates a given capability, so the server treats absence as "not
        supported" without a version check.
    :param connection_id: Host-minted identifier for this socket, shared with
        server diagnostics. Absent from older hosts.
    :param workspace_socket: Path of the host's workspace API socket, e.g.
        ``"/tmp/omnigent-workspace-ab12/workspace.sock"``. ``None`` when the host
        serves no direct workspace access.
    :param workspace_token_key: Key the server signs direct-access tokens with
        (see :mod:`omnigent.host.workspace_tokens`). Sent with
        ``workspace_socket``; never logged.
    :param process_age_ms: Age of the host process at its first hello, e.g.
        ``850``. ``None`` on a reconnect, or from an older host.
    """

    version: str
    frame_protocol_version: int
    name: str
    runners: list[str] = field(default_factory=list)
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    harness_accounts: HarnessAccounts | None = None
    gateway_inference: dict[str, bool] | None = None
    interactive_shells: list[str] | None = None
    telemetry_opt_out: bool = False
    installation_id: str | None = None
    capabilities: list[str] = field(default_factory=list)
    connection_id: str | None = None
    workspace_socket: str | None = None
    workspace_token_key: str | None = field(default=None, repr=False)
    recover_interrupted_sessions: bool = False
    workspace_file_mentions: dict[str, bool] | None = None
    process_age_ms: int | None = None


@dataclass
class HostRecoverSessionsFrame:
    """Host requests reconciliation after its provider has restored local state."""

    runners: list[str] = field(default_factory=list)


@dataclass
class HostConnectionErrorFrame:
    """Server-side channel failure sent before the WebSocket closes.

    :param stage: Connection stage that failed, e.g. ``"registration"``.
    :param error: Exception message from the server.
    :param retryable: Whether reconnecting may recover.
    """

    stage: str
    error: str
    retryable: bool


@dataclass
class HostHarnessReadinessFrame:
    """Host's refreshed per-harness readiness while the tunnel stays open.

    :param configured_harnesses: Current launch readiness keyed by every
        accepted harness spelling. Sent only when the map changes.
    :param gateway_inference: Per-harness flag for whether that family's
        launch on this host resolves AI-Gateway-backed inference, e.g.
        ``{"claude-native": True, "codex": False}`` (see
        ``omnigent.gateway_inference``). A family that could not be evaluated
        is omitted. ``None`` means unknown (an older host that doesn't report
        it) — never treat it as "nothing is gateway-backed".
    """

    configured_harnesses: dict[str, HarnessAvailability]
    harness_accounts: HarnessAccounts | None = None
    gateway_inference: dict[str, bool] | None = None


@dataclass
class HostDiskVolume:
    """Free space on one filesystem the host writes to.

    :param path: The filesystem's mount point, e.g. ``"/home"``.
    :param free_bytes: Bytes the host's user can still write.
    :param total_bytes: The filesystem's size in bytes.
    """

    path: str
    free_bytes: int
    total_bytes: int


@dataclass
class HostDiskStatusFrame:
    """Host → server: free space on the filesystems holding its home, data and temp dirs.

    Sent on connect and every few minutes, only to a server advertising
    :data:`SERVER_CAP_DISK_STATUS`.
    """

    volumes: list[HostDiskVolume]


@dataclass
class HostLaunchRunnerFrame:
    """Server → host: spawn a new runner process.

    :param request_id: Unique ID for correlating the result,
        e.g. ``"req_abc123"``.
    :param binding_token: Secret token the runner must present
        when connecting. The server derives ``runner_id`` from
        this via ``token_bound_runner_id()``.
    :param workspace: Absolute path on the host machine to use
        as the runner's working directory, e.g.
        ``"/Users/corey/projects/frontend"``.
    :param session_id: Conversation/session ID the runner is being
        launched for, e.g. ``"conv_abc123"``. ``None`` means an older
        server did not include it.
    :param harness: Canonical harness the session will run, e.g.
        ``"claude-sdk"``. The host checks it is configured before
        spawning and refuses with
        :data:`HARNESS_NOT_CONFIGURED_ERROR_CODE` when not.
        ``None`` (older server, or no resolvable harness) skips
        the check — fail open.
    :param mcp_disabled_servers_active_harnesses: Harness families whose MCP preferences
        apply to this launch. Absent on older servers or while the feature is disabled.
    :param superseded_runner_ids: Runners this launch replaces, which the
        host stops once the new runner is alive. ``None`` (an older server)
        falls back to stopping every runner launched for ``session_id``; an
        empty tuple stops none, e.g. after /clear moved the old runner to
        another session.
    :param stop_evidence: Hold persistent runner exit evidence for this launch.
        Absent or false preserves startup without a lifetime lock.
    :param session_env_handoff_id: Opaque ID of the launching CLI's local
        forwarded-environment handoff, e.g. ``"3qA0x_7Kp2..."``. ``None`` when
        no CLI handed values to this launch, as for a server-driven restart.
    """

    request_id: str
    binding_token: str
    workspace: str
    session_id: str | None = None
    harness: str | None = None
    inference_config: dict[str, Any] | None = None
    superseded_runner_ids: tuple[str, ...] | None = None
    scheduled_run: ScheduledRunLogContext | None = None
    mcp_disabled_servers_active_harnesses: list[str] | None = None
    session_env_handoff_id: str | None = None
    recovery: bool = False
    stop_evidence: bool = False


@dataclass
class HostLaunchRunnerResultFrame:
    """Host → server: outcome of a launch request.

    :param request_id: Correlates to the
        :class:`HostLaunchRunnerFrame`, e.g. ``"req_abc123"``.
    :param status: ``"launched"`` or ``"failed"``.
    :param runner_id: Runner ID derived from the binding token.
        Confirms the host spawned the expected runner. ``None``
        when ``status`` is ``"failed"``.
    :param error: Error message when ``status`` is ``"failed"``,
        e.g. ``"workspace path does not exist"``. ``None`` on
        success.
    :param error_code: Machine-readable failure category when
        ``status`` is ``"failed"``, e.g.
        :data:`HARNESS_NOT_CONFIGURED_ERROR_CODE` or
        :data:`WORKSPACE_MISSING_ERROR_CODE`. ``None`` for uncategorized
        failures and on success (and always from older hosts that don't
        send it).
    :param workspace_recreated: ``True`` when the host found the session
        workspace missing and recreated it as an empty directory before
        spawning the runner, so the server can tell the user. ``False`` on
        failure and from older hosts that don't send it.
    """

    request_id: str
    status: str
    runner_id: str | None = None
    error: str | None = None
    error_code: str | None = None
    workspace_recreated: bool = False


@dataclass
class HostStopRunnerFrame:
    """Server → host: terminate a runner process.

    :param request_id: Unique ID for correlating the result,
        e.g. ``"req_def456"``.
    :param runner_id: Runner to stop, e.g.
        ``"runner_token_abc123..."``.
    :param stop_evidence: Include exact-generation exit confirmation for cleanup.
    """

    request_id: str
    runner_id: str
    stop_evidence: bool = False


@dataclass
class HostStopRunnerResultFrame:
    """Host → server: outcome of a stop request.

    :param request_id: Correlates to the
        :class:`HostStopRunnerFrame`, e.g. ``"req_def456"``.
    :param status: ``"stopped"`` or ``"failed"``.
    :param error: Error message when ``status`` is ``"failed"``.
        ``None`` on success.
    :param exit_confirmed: The runner process for this launch generation has exited;
        omitted for legacy stop callers. This covers only this runner process. Harnesses
        and their tool children may still be running; the host doesn't observe their exit.
    """

    request_id: str
    status: str
    error: str | None = None
    exit_confirmed: bool | None = None


@dataclass
class HostRunnerExitedFrame:
    """Host → server: a spawned runner process died unexpectedly.

    One-way report (no result frame). The host daemon watches every
    runner it spawns; when one exits without a ``host.stop_runner``
    request, the daemon composes a human-readable error — exit code
    plus the tail of the runner's captured log — and reports it here.
    The server stashes it so the runner status endpoint can answer
    "offline, and here is why" — a client waiting for the runner to
    connect fails fast with the actual cause instead of polling to a
    timeout and pointing the user at a log directory on the host.

    :param runner_id: The runner that died, e.g.
        ``"runner_abc123..."``.
    :param error: Human-readable cause, e.g.
        ``"runner process exited with code 1 (log: ~/...) ..."``,
        followed by :data:`RUNNER_LOG_TAIL_HEADING` and the trailing
        lines of the runner's log.
    :param had_connected: Whether the runner touched its first-connect marker.
        ``None`` when unavailable or reported by an older host.
    """

    runner_id: str
    error: str
    had_connected: bool | None = None


@dataclass
class HostRunnerStatusFrame:
    """Server → host: is this runner's process alive, dead, or unknown?

    The host is the authoritative owner of runner-process liveness — it
    holds each runner's :class:`subprocess.Popen`. The runner tunnel
    only tells the server "connected right now"; it cannot distinguish a
    runner that is still booting (will connect) from one that was stopped
    or died when the host restarted (never will). The message-dispatch
    path asks this before its connect grace so it waits for a runner that
    is coming and relaunches immediately for one that is not.

    :param request_id: Unique id for correlating the result, e.g.
        ``"req_rs_1"``.
    :param runner_id: Runner to query, e.g. ``"runner_abc123..."``.
    """

    request_id: str
    runner_id: str


@dataclass
class HostRunnerStatusResultFrame:
    """Host → server: liveness of a queried runner.

    :param request_id: Correlates to the :class:`HostRunnerStatusFrame`,
        e.g. ``"req_rs_1"``.
    :param status: One of:

        * ``"alive"`` — the host has this runner and its process is
          running (booting or serving). The runner is coming; wait.
        * ``"sign_in_pending"`` — this live, unconnected runner is waiting
          within its bounded host sign-in window. Keep the original input.
        * ``"dead"`` — the host has this runner but its process has
          exited. It will never connect; relaunch now.
        * ``"unknown"`` — the host has no record of this runner (it was
          stopped, or a fresh post-restart host never spawned it).
          Relaunch now.
    """

    request_id: str
    status: str


@dataclass
class HostSessionStopStatusFrame:
    """Server → host: ask for teardown evidence for one session generation."""

    request_id: str
    session_id: str
    runner_id: str


@dataclass
class HostSessionStopStatusResultFrame:
    """Host → server: stopped, teardown_in_progress, running, or unknown.

    "stopped" means the runner process for this launch generation has exited. "stopped" covers
    only this runner process. Harnesses and their tool children may still be running; the host
    doesn't observe their exit.
    """

    request_id: str
    session_id: str
    runner_id: str
    status: str


@dataclass
class HostStatFrame:
    """Server → host: stat a path on the host's filesystem.

    Used by session-create validation to verify that a workspace
    path (or an agent's ``os_env.cwd`` boundary) exists and is a
    directory before storing the session row. Single round-trip;
    no directory walking.

    :param request_id: Unique ID for correlating the result,
        e.g. ``"req_stat_1"``.
    :param path: Absolute path on the host (e.g.
        ``"/Users/corey/universe"``) OR a tilde-prefixed path
        (``"~/foo"``). The host expands ``~`` against its own
        process owner's home directory before stating. Only the
        host knows its own ``HOME`` — the server never expands
        tildes itself.
    """

    request_id: str
    path: str


@dataclass
class HostStatResultFrame:
    """Host → server: outcome of a stat request.

    :param request_id: Correlates to the :class:`HostStatFrame`.
    :param status: ``"ok"`` or ``"failed"``. ``"failed"`` is
        reserved for unexpected I/O errors (e.g. EIO); EACCES and
        ENOENT both produce ``status: "ok", exists: false`` so the
        caller can treat them uniformly. Validation messages
        distinguishing missing-vs-unreadable can be added later if
        users find the collapse confusing — see
        designs/SESSION_WORKSPACE_SELECTION.md.
    :param exists: ``True`` when the path exists, is accessible to
        the host process, and (for symlinks) the target also
        exists. ``False`` for non-existent paths, dangling
        symlinks, and permission-denied paths.
    :param type: ``"directory"``, ``"file"``, or ``"other"``.
        Reflects the **target's** type after symlink resolution —
        a symlink to a directory returns ``"directory"``, never
        ``"symlink"``. ``None`` when ``exists`` is ``False``.
    :param canonical_path: Absolute, normalized realpath, e.g.
        ``"/Users/corey/universe"``. ``None`` when ``exists`` is
        ``False``. The server stores this on the session row
        instead of the user's input so symlinks cannot smuggle a
        workspace out of an agent's ``os_env.cwd`` boundary.
    :param error: Filesystem error message when ``status`` is
        ``"failed"``. ``None`` on success (including the
        ``exists: false`` case).
    """

    request_id: str
    status: str
    exists: bool = False
    type: str | None = None
    canonical_path: str | None = None
    error: str | None = None


@dataclass
class HostListDirEntry:
    """A single entry in a host.list_dir result.

    Mirrors the runner's ``FilesystemEntry`` shape so the Web UI's
    existing tree component can consume host browse results without
    a different mapping.

    :param name: Basename of the entry, e.g. ``"src"``.
    :param path: Absolute path on the host, e.g.
        ``"/Users/corey/universe/src"``. The host returns absolute
        paths so the Web UI can address each entry directly via
        the same REST endpoint without re-resolving relatives.
    :param type: ``"directory"``, ``"file"``, or ``"other"``.
        Reflects the target type after symlink resolution; symlinks
        themselves are not surfaced (consistent with
        ``host.stat_result``).
    :param bytes: File size for regular files; ``None`` for
        directories and other types. Lets the UI render sizes
        without an extra stat per entry.
    :param modified_at: Unix epoch seconds of last modification,
        e.g. ``1779980000``. Drives "modified" timestamps in the
        directory tree.
    """

    name: str
    path: str
    type: str
    bytes: int | None
    modified_at: int


@dataclass
class HostListDirFrame:
    """Server → host: list contents of a directory on the host.

    Used by ``GET /v1/hosts/{id}/filesystem/{path}`` to render the
    directory picker before any runner exists. The host owns ``~``
    resolution; the server passes whatever the user supplied (or
    ``~`` when the REST path is empty).

    :param request_id: Unique ID for correlating the result, e.g.
        ``"req_list_1"``.
    :param path: Absolute or tilde-prefixed directory path, e.g.
        ``"/Users/corey/projects"`` or ``"~/projects"``. Same rules
        as ``host.stat`` — the host expands ``~`` against its own
        process owner's home.
    :param limit: Maximum entries to return per page,
        e.g. ``20``. Pagination is in-memory at the host since
        most directories fit easily in one page.
    :param after: Optional cursor (entry ``path``) for forward
        pagination. ``None`` returns the first page.
    :param before: Optional cursor for backward pagination.
        ``None`` paginates forward only.
    """

    request_id: str
    path: str
    limit: int = 20
    after: str | None = None
    before: str | None = None


@dataclass
class HostListDirResultFrame:
    """Host → server: outcome of a list_dir request.

    :param request_id: Correlates to the
        :class:`HostListDirFrame`, e.g. ``"req_list_1"``.
    :param status: ``"ok"`` or ``"failed"``. ``"failed"`` is
        reserved for unexpected I/O errors; missing path collapses
        to a normal ``"ok"`` with an empty entries list and a
        descriptive error (the route layer maps these into 404).
    :param entries: Directory contents, possibly paginated. Empty
        list when the directory is empty or when the path doesn't
        exist (callers should check ``error`` to distinguish).
    :param has_more: ``True`` when more pages exist; ``False`` for
        the last page (or when entries are empty).
    :param error: Filesystem error, e.g.
        ``"path does not exist"`` or
        ``"permission denied"``. ``None`` on success. Populated
        even when ``status`` is ``"ok"`` so a missing path still
        carries a useful message into the REST response.
    """

    request_id: str
    status: str
    entries: list[HostListDirEntry] = field(default_factory=list)
    has_more: bool = False
    error: str | None = None


@dataclass
class HostCreateWorktreeFrame:
    """Server → host: create a git worktree for a new branch.

    See designs/SESSION_GIT_WORKTREE.md.

    :param request_id: Correlates the result, e.g. ``"req_wt_1"``.
    :param repo_path: Absolute path inside the source repo (the
        picked dir or a subdir), e.g. ``"/Users/alice/myrepo"``.
    :param branch_name: New branch to create, e.g. ``"feature/login"``.
    :param base_branch: Optional base ref, e.g. ``"main"``. ``None``
        branches from ``HEAD``.
    :param existing_branch: When ``True``, check out the pre-existing
        ``branch_name`` into a fresh worktree (the deleted-worktree
        recreate path) instead of creating a new branch.
    :param timeout_s: Seconds the host may spend on this create; the
        server waits a margin longer. ``None`` on frames from an older
        server, whose shorter deadline the host must then stay within.
    """

    request_id: str
    repo_path: str
    branch_name: str
    base_branch: str | None = None
    existing_branch: bool = False
    timeout_s: float | None = None


@dataclass
class HostCreateWorktreeResultFrame:
    """Host → server: outcome of a create-worktree request.

    :param request_id: Correlates to the
        :class:`HostCreateWorktreeFrame`, e.g. ``"req_wt_1"``.
    :param status: ``"ok"`` or ``"failed"``.
    :param worktree_path: Created worktree root directory, e.g.
        ``"/Users/alice/myrepo-worktrees/feature-login"``. ``None``
        on failure.
    :param branch: Branch checked out, e.g. ``"feature/login"``.
        ``None`` on failure.
    :param error: Error message when ``status`` is ``"failed"``,
        e.g. ``"not a git repository"``. ``None`` on success.
    :param workspace: Selected directory in the new worktree. Absent on older hosts.
    """

    request_id: str
    status: str
    worktree_path: str | None = None
    branch: str | None = None
    error: str | None = None
    workspace: str | None = None


@dataclass
class HostRemoveWorktreeFrame:
    """Server → host: remove a git worktree (opt-in session cleanup).

    The host derives the main repo from ``worktree_path`` itself, so
    no repo path is carried. See designs/SESSION_GIT_WORKTREE.md.

    :param request_id: Correlates the result, e.g. ``"req_wt_rm_1"``.
    :param worktree_path: Worktree directory to remove (the stored
        session ``workspace``), e.g.
        ``"/Users/alice/myrepo-worktrees/feature-login"``.
    :param branch: Branch to delete when ``delete_branch`` is
        ``True``, e.g. ``"feature/login"``. ``None`` skips deletion.
    :param delete_branch: When ``True``, ``git branch -D`` after
        removing the directory; when ``False``, remove only the
        directory.
    """

    request_id: str
    worktree_path: str
    branch: str | None = None
    delete_branch: bool = False


@dataclass
class HostRemoveWorktreeResultFrame:
    """Host → server: outcome of a remove-worktree request.

    :param request_id: Correlates to the
        :class:`HostRemoveWorktreeFrame`, e.g. ``"req_wt_rm_1"``.
    :param status: ``"ok"`` or ``"failed"``.
    :param error: Error message when ``status`` is ``"failed"``.
        ``None`` on success.
    """

    request_id: str
    status: str
    error: str | None = None


@dataclass
class HostListWorktreesFrame:
    """Server → host: list the git worktrees of a repository.

    Backs ``GET /v1/hosts/{id}/worktrees``, used by the Web UI's
    new-session worktree picker to show worktrees a session can start
    in directly. Read-only; the host derives the main work tree from
    ``repo_path`` (so a linked worktree resolves the same list).

    :param request_id: Correlates the result, e.g. ``"req_wt_ls_1"``.
    :param repo_path: Absolute path inside the repo (the picked dir or
        a subdir), e.g. ``"/Users/alice/myrepo"``.
    :param for_cleanup: Avoid replacement symlinks in a stored canonical workspace.
    """

    request_id: str
    repo_path: str
    for_cleanup: bool = False


@dataclass
class HostListWorktreesResultFrame:
    """Host → server: outcome of a list-worktrees request.

    :param request_id: Correlates to the
        :class:`HostListWorktreesFrame`, e.g. ``"req_wt_ls_1"``.
    :param status: ``"ok"`` or ``"failed"``.
    :param worktrees: One dict per worktree with keys ``path`` (str),
        ``branch`` (str | None), ``is_main`` (bool), ``detached``
        (bool), and optional ``updated_at`` (Unix epoch seconds or null),
        main first.
        Older hosts omit the optional metadata. ``None`` on failure.
    :param error: Error message when ``status`` is ``"failed"``, e.g.
        ``"not a git repository"``. ``None`` on success.
    """

    request_id: str
    status: str
    worktrees: list[_JsonObject] | None = None
    error: str | None = None


@dataclass
class HostCreateDirFrame:
    """Server → host: create a new directory on the host.

    Backs ``POST /v1/hosts/{id}/directories``, used by the Web UI's
    workspace picker so a user can make a fresh folder to start a
    session in without dropping to a terminal. The host owns ``~``
    resolution, same rules as ``host.list_dir`` / ``host.stat``.

    :param request_id: Correlates the result, e.g. ``"req_mkdir_1"``.
    :param path: Absolute or tilde-prefixed directory path to create,
        e.g. ``"/Users/corey/projects/new-app"`` or ``"~/scratch"``.
        Missing parent directories are created (``os.makedirs``).
    """

    request_id: str
    path: str


@dataclass
class HostCreateDirResultFrame:
    """Host → server: outcome of a create-dir request.

    :param request_id: Correlates to the
        :class:`HostCreateDirFrame`, e.g. ``"req_mkdir_1"``.
    :param status: ``"ok"`` or ``"failed"``. ``"failed"`` is reserved
        for unexpected I/O errors; an expected filesystem error (the
        directory already exists, permission denied, a parent path
        component is a file) collapses to ``"ok"`` with a descriptive
        ``error`` so the route layer can map it to a 409 rather than a
        500 — same posture as ``host.list_dir`` for a missing path.
    :param path: Absolute path of the created directory, e.g.
        ``"/Users/corey/projects/new-app"``. ``None`` when the
        directory was not created.
    :param error: Filesystem error, e.g. ``"directory already
        exists"`` or ``"permission denied"``. ``None`` on success.
    """

    request_id: str
    status: str
    path: str | None = None
    error: str | None = None


@dataclass
class HostCloneRepositoryFrame:
    """Server → host: clone a git repository into a new directory.

    Backs ``POST /v1/hosts/{id}/repositories/clone``. The host refuses any
    existing path at ``path`` so a clone never overwrites user files.

    :param request_id: Correlates the result, e.g. ``"req_clone_1"``.
    :param url: Clone URL, e.g. ``"https://git.example.com/team/app.git"``.
    :param path: Absolute or tilde-prefixed destination, e.g.
        ``"~/code/app"``. Its parent must already exist.
    :param branch: Branch to check out, or ``None`` for the remote default.
    """

    request_id: str
    url: str
    path: str
    branch: str | None = None


@dataclass
class HostCloneRepositoryResultFrame:
    """Host → server: outcome of a clone-repository request.

    :param request_id: Correlates to the :class:`HostCloneRepositoryFrame`.
    :param status: ``"ok"`` or ``"failed"``.
    :param path: Absolute path of the new checkout on success.
    :param error: Human-readable failure message, ``None`` on success.
    :param error_code: Stable failure class: ``"invalid_input"``,
        ``"clone_destination_conflict"``, ``"clone_timeout"``, or
        ``"clone_failed"`` for any other git failure.
    """

    request_id: str
    status: str
    path: str | None = None
    error: str | None = None
    error_code: str | None = None


@dataclass
class HostInstallHarnessFrame:
    """Server → host: install a harness CLI on the host.

    Backs ``POST /v1/hosts/{id}/harnesses/{harness}/install``, used by
    the Web UI's New Chat dialog so a user can install a missing,
    npm-installable harness onto a connected host without dropping to a
    terminal. The host runs the same :func:`install_harness_cli` the
    ``omnigent setup`` wizard uses. Only allowlisted, npm-installable
    harnesses reach this frame — the server rejects curl/brew and
    interactive-auth harnesses before sending it.

    :param request_id: Correlates the result, e.g. ``"req_install_1"``.
    :param harness: Harness identifier to install, e.g. ``"claude"`` or
        ``"codex"``. The host maps it to its install-spec key.
    """

    request_id: str
    harness: str


@dataclass
class HostInstallHarnessResultFrame:
    """Host → server: outcome of an install request.

    Carries the freshly-recomputed readiness map so the server can
    update its view and the UI can flip the harness badge without
    waiting for a reconnect (the ``host.hello`` handshake is the only
    other readiness carrier, sent once per connect).

    :param request_id: Correlates to the
        :class:`HostInstallHarnessFrame`, e.g. ``"req_install_1"``.
    :param status: ``"ok"`` when the installer ran and the binary landed
        on ``PATH``, ``"failed"`` otherwise. A ``"failed"`` status pairs
        with a human-readable ``error`` (e.g. ``"npm not found"``).
    :param configured_harnesses: The host's readiness map recomputed
        after the install attempt, e.g. ``{"claude-native": True,
        "codex-native": "needs-auth"}``. ``None`` when the install could
        not run (the server keeps its prior readiness view).
    :param version: Installed CLI version after the operation, e.g.
        ``"1.18.4"``. ``None`` when an older host does not report it or the
        version could not be determined.
    :param gateway_inference: Per-harness flag for whether that family's
        launch on this host resolves AI-Gateway-backed inference, e.g.
        ``{"claude-native": True, "codex": False}`` (see
        ``omnigent.gateway_inference``). A family that could not be evaluated
        is omitted. ``None`` means unknown (an older host that doesn't report
        it) — never treat it as "nothing is gateway-backed".
    :param error: Why the install failed, e.g. ``"npm not found"`` or
        ``"install timed out"``. ``None`` on success.
    """

    request_id: str
    status: str
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    harness_accounts: HarnessAccounts | None = None
    version: str | None = None
    gateway_inference: dict[str, bool] | None = None
    error: str | None = None


@dataclass
class HostHarnessReportFrame:
    """Server → host: read every harness's installed version, and optionally its latest.

    Backs ``GET /v1/hosts/{id}/harnesses/report``. The host always reads installed
    versions locally; it contacts a registry only when ``check_latest`` is set.
    An older host ignores the unknown field.

    :param check_latest: Look up each harness's newest published version.
    """

    request_id: str
    check_latest: bool = False


@dataclass
class HostHarnessReportResultFrame:
    """Host → server: the per-harness version report.

    :param harnesses: One mapping per harness with ``harness``, ``display``,
        ``installed_version``, ``minimum_version``, ``latest_version``,
        ``latest_source``, ``latest_error``, ``status``, and ``can_update``.
        ``None`` when the report could not be built.
    """

    request_id: str
    status: str
    harnesses: list[dict[str, Any]] | None = None
    error: str | None = None


@dataclass
class HostUpdateHarnessFrame:
    """Server → host: upgrade one harness CLI and verify the new version.

    :param harness: Report identifier to update, e.g. ``"claude"``.
    :param force: Run the update even while sessions are running on the host.
    """

    request_id: str
    harness: str
    force: bool = False


@dataclass
class HostUpdateHarnessResultFrame:
    """Host → server: outcome of an update request.

    :param status: ``"ok"`` when the version advanced, ``"noop"`` when already
        current, ``"busy"`` when refused for running sessions, ``"unsupported"``
        when the harness cannot be updated from the UI, or ``"failed"``.
    :param version_before: Installed version before the run, or ``None``.
    :param version_after: Installed version after the run, or ``None``.
    :param running_sessions: Live runners counted when ``status`` is ``"busy"``.
    :param configured_harnesses: Readiness map recomputed after the run.
    """

    request_id: str
    status: str
    version_before: str | None = None
    version_after: str | None = None
    running_sessions: int | None = None
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    harness_accounts: HarnessAccounts | None = None
    gateway_inference: dict[str, bool] | None = None
    error: str | None = None


@dataclass
class HostRefreshHarnessesFrame:
    """Server → host: immediately re-probe all harness readiness."""

    request_id: str


@dataclass
class HostRefreshHarnessesResultFrame:
    """Host → server: result of a forced harness readiness re-probe."""

    request_id: str
    status: str
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    harness_accounts: HarnessAccounts | None = None
    gateway_inference: dict[str, bool] | None = None
    error: str | None = None


@dataclass
class HostProbeAccountsFrame:
    """Server → host: probe non-secret harness account metadata."""

    request_id: str
    refresh_codex: bool = False


@dataclass
class HostProbeAccountsResultFrame:
    """Host → server: result of an on-demand account probe."""

    request_id: str
    status: str
    harness_accounts: HarnessAccounts | None = None
    error: str | None = None


@dataclass
class HostHarnessLoginFrame:
    """Server → host: begin a Codex device-code login."""

    request_id: str
    harness: str
    login_id: str


@dataclass
class HostHarnessLoginResultFrame:
    """Host → server: device-code details for a newly started login."""

    request_id: str
    status: str
    login_id: str | None = None
    verification_url: str | None = None
    user_code: str | None = None
    expires_at: int | None = None
    error: str | None = None


@dataclass
class HostHarnessLoginCancelFrame:
    """Server → host: cancel an active device-code login."""

    request_id: str
    login_id: str


@dataclass
class HostHarnessLoginCancelResultFrame:
    """Host → server: acknowledgement of a login cancellation."""

    request_id: str
    status: str
    error: str | None = None


@dataclass
class HostHarnessLoginCompletedFrame:
    """Host → server: unsolicited completion of a device-code login."""

    login_id: str
    success: bool
    expired: bool = False
    error: str | None = None
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    harness_accounts: HarnessAccounts | None = None


@dataclass
class HostHarnessLogoutFrame:
    """Server → host: sign the selected harness out."""

    request_id: str
    harness: str


@dataclass
class HostHarnessLogoutResultFrame:
    """Host → server: logout result plus freshly probed readiness."""

    request_id: str
    status: str
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    harness_accounts: HarnessAccounts | None = None
    error: str | None = None


@dataclass
class HostStoreSecretFrame:
    """Server → host: write a harness provider credential on the host.

    Backs ``POST /v1/hosts/{id}/harnesses/{harness}/credential``, used by the
    Web UI's setup dialog so a user can configure a Claude / Codex / Pi
    credential on a connected host without a terminal. The host writes it with
    the same non-interactive core (:func:`store_harness_credential`) the
    ``omnigent setup`` wizard's "add a key / gateway" path uses: the secret goes
    to the OS keychain (else ``~/.omnigent/secrets.json``), and ``config.yaml``
    gets a ``providers:`` entry referencing it by ``keychain:<name>`` — never
    the raw secret.

    Security: ``secret_value`` is the only credential-bearing field and is named
    so telemetry redaction masks it on spans (see ``_REDACT_KEY_SUBSTRINGS``).
    The server is an authz'd pass-through — it validates ownership + the
    allowlist, forwards this frame over the (TLS) tunnel, and never persists the
    secret. The daemon writes it on the runner.

    :param request_id: Correlates the result, e.g. ``"req_cred_1"``.
    :param harness: Harness identifier being configured, e.g. ``"claude"`` /
        ``"codex"`` / ``"pi"``. The host maps it to its provider family.
    :param kind: ``"key"`` (a vendor API key) or ``"gateway"`` (a compatible
        proxy at ``base_url``) or ``"adopt"`` (reference an existing host env
        var by name — carries ``env_var``, not ``secret_value``).
    :param secret_value: The API key / gateway token for ``key`` / ``gateway``;
        ``None`` for ``adopt`` (which references ``env_var`` instead).
    :param base_url: The gateway base URL for ``kind="gateway"``; ``None``
        otherwise.
    :param default_model: Optional family default model id to pin.
    :param wire_api: Optional OpenAI wire protocol (``"chat"`` / ``"responses"``).
    :param env_var: For ``kind="adopt"``, the host env var to reference
        (``api_key_ref: env:<env_var>``); ``None`` otherwise.
    """

    request_id: str
    harness: str
    kind: str
    secret_value: str | None = None
    base_url: str | None = None
    default_model: str | None = None
    wire_api: str | None = None
    env_var: str | None = None


@dataclass
class HostStoreSecretResultFrame:
    """Host → server: outcome of a store-secret request.

    Carries the freshly-recomputed readiness map so the UI can flip the harness
    badge (yellow → green) without waiting for a reconnect. Never echoes the
    secret or the provider name's credential — only the outcome + readiness.

    :param request_id: Correlates to the :class:`HostStoreSecretFrame`.
    :param status: ``"ok"`` when the credential was written, ``"failed"``
        otherwise (paired with a non-secret ``error``).
    :param configured_harnesses: Readiness recomputed after the write, e.g.
        ``{"claude-native": True}``. ``None`` when the write could not run.
    :param gateway_inference: Per-harness flag for whether that family's
        launch on this host resolves AI-Gateway-backed inference, e.g.
        ``{"claude-native": True, "codex": False}`` (see
        ``omnigent.gateway_inference``). A family that could not be evaluated
        is omitted. ``None`` means unknown (an older host that doesn't report
        it) — never treat it as "nothing is gateway-backed".
    :param error: Non-secret failure reason, e.g. ``"a gateway requires a
        base_url"``. ``None`` on success.
    """

    request_id: str
    status: str
    configured_harnesses: dict[str, HarnessAvailability] | None = None
    harness_accounts: HarnessAccounts | None = None
    gateway_inference: dict[str, bool] | None = None
    error: str | None = None


@dataclass
class HostDetectCredentialsFrame:
    """Server → host: list adoptable credentials already present on the host.

    Backs the setup dialog's "adopt an existing credential" affordance: the host
    reports which UI-auth-family credentials it already has (env vars, a CLI
    login) so the UI can offer a one-click "Use it" instead of asking the user
    to paste a key they already have. Read-only; carries only a request id.

    :param request_id: Correlates the result, e.g. ``"req_detect_1"``.
    """

    request_id: str


@dataclass
class HostDetectCredentialsResultFrame:
    """Host → server: the adoptable credentials found, as NON-secret descriptors.

    Carries only metadata — the family and a source label / env var name — never
    a secret value. The UI shows "Use $ANTHROPIC_API_KEY" and adopts it by
    reference (``api_key_ref: env:<VAR>``); the value is never read or sent.

    :param request_id: Correlates to the :class:`HostDetectCredentialsFrame`.
    :param credentials: List of ``{"family": ..., "source": ..., "env_var": ...}``
        dicts (non-secret). Empty when nothing adoptable was found.
    """

    request_id: str
    credentials: list[dict[str, str | None]] = field(default_factory=list)


@dataclass
class HostFsRequestFrame:
    """Server → host: read-only workspace filesystem request.

    Serves the web UI's file panel (directory browse, changed files,
    diffs, search, file content) from the host when the session's runner
    is offline but the host still holds the workspace on disk. The host
    runs :class:`omnigent.workspace_fs.WorkspaceReader` against
    ``workspace`` and returns the same JSON the runner's filesystem
    endpoints would.

    :param request_id: Correlates the result, e.g. ``"req_fs_1"``.
    :param op: Operation name — one of ``"list_or_read"``, ``"changes"``,
        ``"diff"``, ``"search"``, or PR resources including ``"github_info"``,
        ``"github_review_threads"`` and ``"github_review_thread_comments"``.
    :param workspace: Absolute path to the session's workspace on the
        host, e.g. ``"/Users/alice/project"``.
    :param session_id: Session id, forwarded to the change registry.
    :param params: Operation-specific arguments (relative path, glob
        filters, pagination cursors), e.g.
        ``{"path": "src", "limit": 100, "order": "asc"}``.
    """

    request_id: str
    op: str
    workspace: str
    session_id: str
    params: _JsonObject = field(default_factory=dict)


@dataclass
class HostFsWriteFrame:
    """Server → host: a workspace-mutating operation, served host-side.

    The read counterpart (:class:`HostFsRequestFrame`) is read-only by design;
    this carries the small set of writes the host can serve when the session's
    runner is offline — currently the pull request panel's account/base
    preference (``op="github_set_preference"``), PR attach/remove
    (``op="github_prs_update"``), label edits (``op="github_labels_update"``),
    reviewer edits (``op="github_reviewers_update"``), title and description edits
    (``op="github_details_update"``), comments (``op="github_comment_create"``),
    review replies (``op="github_review_thread_reply"``), description attachment uploads
    (``op="github_attachment_upload"``, the file base64-encoded in
    ``content_base64``), merges (``op="github_merge"``, or ``op="github_merge_as"``
    with ``account``),
    and disabling auto-merge (``op="github_disable_auto_merge"``), for every git
    provider; the op names are
    stable wire ids. The host runs the mutation against
    ``workspace`` and replies with the same :class:`HostFsResultFrame` a read
    would, so the result transport and correlation are shared.

    :param request_id: Correlates the result, e.g. ``"req_fsw_1"``.
    :param op: Write op name — ``"github_set_preference"``,
        ``"github_prs_update"``, ``"github_labels_update"``,
        ``"github_reviewers_update"``, ``"github_details_update"``, ``"github_comment_create"``,
        ``"github_review_thread_reply"``, ``"github_review_thread_create"``,
        ``"github_attachment_upload"``, ``"github_merge"``, ``"github_merge_as"``, or
        ``"github_disable_auto_merge"``.
    :param workspace: Absolute path to the session's workspace on the host.
    :param session_id: Session id, for parity with the read frame.
    :param params: Operation-specific arguments, e.g.
        ``{"account": "octocat", "remote": "origin"}``.
    """

    request_id: str
    op: str
    workspace: str
    session_id: str
    params: _JsonObject = field(default_factory=dict)


@dataclass(frozen=True)
class PullRequestVouch:
    """The server's word for the pull request a call reads, from the PRs it stores.

    :param server_tracked: The server stores the session's PRs and the call's PR is one of
        them, so the host serves it even if it never recorded it.
    :param default_pr_url: The PR a call that names none reads, e.g.
        ``"https://github.com/example/app/pull/7"``.
    """

    server_tracked: bool = False
    default_pr_url: str | None = None


@dataclass
class HostWorkspaceCallFrame:
    """Server → host: one workspace API call (``omnigent.api.workspace.v1alpha1``).

    :param request_id: Correlates the call's replies.
    :param workspace: The session's workspace on the host, chosen by the server.
    :param method: Method name, e.g. ``"ReadFile"``.
    :param request: The serialized request message.
    :param session_id: The session the caller was authorized for, on pull request calls.
        Only the server sets it; a host serves no pull request call without it.
    :param vouch: The server's vouch for a pull request call's PR, or ``None`` when the
        server stores none of the session's PRs yet, so the host's own record decides.
    :param account_rights: Whether a review read may include what the host's account may do
        and did. The server asks only for the session's owner; an older one never asks.
    :param github_read_budget: The server's ``github_read_budget`` flag on a pull request
        call, or ``None`` from an older server, which counts as on.
    :param github_etag_reads: The server's ``github_etag_reads`` flag on a pull request call,
        or ``None`` from an older server, which counts as off.
    :param working_copy_snapshot: The server's ``working_copy_snapshot`` flag on a call that
        reads snapshots; ``True`` turns them on for the call, anything else leaves the
        host's own flag.
    """

    request_id: str
    workspace: str
    method: str
    request: bytes = b""
    session_id: str | None = None
    vouch: PullRequestVouch | None = None
    account_rights: bool = False
    github_read_budget: bool | None = None
    github_etag_reads: bool | None = None
    working_copy_snapshot: bool | None = None


@dataclass
class HostWorkspaceCancelFrame:
    """Server → host: the caller of a streaming read left, so its work can stop.

    Sent only for methods in ``CANCELLABLE_STREAMS``; an older host ignores the kind.

    :param request_id: The call to stop.
    """

    request_id: str


@dataclass
class HostWorkspaceReplyFrame:
    """Host → server: one response message of a workspace call, or its end.

    :param request_id: The call this answers.
    :param message: A serialized response message, or ``None``.
    :param done: Whether this is the call's last frame.
    :param error_code: On a failed call's last frame, its Connect code, e.g. ``"not_found"``.
    :param error_message: The failure's message.
    :param error_reason: A refused pull request call's machine-readable reason, e.g.
        ``"comment_changed"``; ``None`` otherwise, and from hosts that send none.
    """

    request_id: str
    message: bytes | None = None
    done: bool = False
    error_code: str | None = None
    error_message: str | None = None
    error_reason: str | None = None


@dataclass
class HostFsResultFrame:
    """Host → server: outcome of a workspace filesystem request (read or write).

    :param request_id: Correlates to the :class:`HostFsRequestFrame` or
        :class:`HostFsWriteFrame`.
    :param status: ``"ok"`` when ``payload`` carries the runner-shaped
        result, or ``"error"`` when the read failed.
    :param payload: The runner-shaped JSON result on success, ``None`` on
        error.
    :param error_status: HTTP status the runner would have returned on
        failure (e.g. ``404``), or ``None`` on success.
    :param error_code: Machine-readable error code on failure (e.g.
        ``"not_found"``), or ``None`` on success.
    :param error: Human-readable error detail on failure, or ``None``.
    """

    request_id: str
    status: str
    payload: _JsonObject | None = None
    error_status: int | None = None
    error_code: str | None = None
    error: str | None = None


@dataclass
class HostModelOptionsFrame:
    """Server → host: resolve pre-launch model choices for a harness."""

    request_id: str
    harness: str


@dataclass
class HostModelOptionsResultFrame:
    """Host → server: pre-launch model choices resolved on that machine.

    :param models: Picker rows the harness can be launched/switched onto
        by name, e.g. ``[{"id": "opus", "model": "…-opus-5"}]``.
    :param routable_models: Every model id the harness's endpoint serves,
        including generations no picker row names — launchable exactly
        (``--model``) even without a row, so a router may pick one.
        Empty when the harness cannot enumerate its endpoint.
    """

    request_id: str
    status: str
    models: list[_JsonObject] = field(default_factory=list)
    error: str | None = None
    routable_models: list[str] = field(default_factory=list)


@dataclass
class HostSkillsFrame:
    """Server → host: discover skills, optionally using a session's agent bundle."""

    request_id: str
    harness: str
    path: str
    session_id: str | None = None
    agent_id: str | None = None
    agent_version: str | None = None
    sub_agent_name: str | None = None
    skills_filter: str | list[str] = "all"
    workflows_enabled: bool = False
    session_triggers_enabled: bool = False
    # Framework skills the server offers this session, e.g. ["setup-project"]; sent only
    # to a host with CAP_SESSION_SKILLS.
    session_skills: list[str] = field(default_factory=list)


@dataclass
class HostSkillsResultFrame:
    """Host → server: skill metadata, excluding content and filesystem paths."""

    request_id: str
    status: str
    skills: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    session_id: str | None = None
    agent_id: str | None = None
    # Sources the host could not read; non-empty means ``skills`` is incomplete.
    warnings: list[str] = field(default_factory=list)


@dataclass
class HostHarnessStartupFrame:
    """Server → host: read host defaults for a native harness launch."""

    request_id: str
    harness: str


@dataclass
class HostHarnessStartupResultFrame:
    """Host → server: allow-listed launch metadata, or None on failure."""

    request_id: str
    startup: HarnessStartup | None = None


@dataclass
class HostMcpServersFrame:
    """Server → host: list the user-level MCP servers each harness loads."""

    request_id: str


@dataclass
class HostMcpServersResultFrame:
    """Host → server: MCP server metadata and account state; no env, args, or server URLs."""

    request_id: str
    status: str
    mcp_servers: list[dict[str, str]] = field(default_factory=list)
    error: str | None = None


@dataclass
class HostPluginsFrame:
    """Server → host: list installed Claude plugins."""

    request_id: str


@dataclass
class HostPluginsResultFrame:
    """Host → server: allow-listed plugin metadata."""

    request_id: str
    status: str
    plugins: list[dict[str, object]] | None = field(default_factory=list)
    error: str | None = None


@dataclass
class HostSkillContentFrame:
    """Server → host: read one skill from the home-scope inventory."""

    request_id: str
    harness: str
    name: str
    source_id: str | None = None


@dataclass
class HostSkillContentResultFrame:
    """Host → server: the requested SKILL.md body, without filesystem paths."""

    request_id: str
    status: str
    skill: dict[str, str | bool] | None = None
    error: str | None = None


@dataclass
class HostSetMcpServerEnabledFrame:
    """Server → host: save an Omnigent-only MCP launch preference."""

    request_id: str
    harness: str
    server: str
    enabled: bool
    plugin: str | None = None
    source_id: str | None = None


@dataclass
class HostSetMcpServerEnabledResultFrame:
    """Host → server: saved server summary or a stable failure code."""

    request_id: str
    status: str
    server: dict[str, str] | None = None
    error: str | None = None
    error_code: str | None = None


@dataclass
class HostMcpToolsFrame:
    """Server → host: probe one configured MCP server, only on demand."""

    request_id: str
    harness: str
    server: str
    plugin: str | None = None
    source_id: str | None = None


@dataclass
class HostMcpToolsResultFrame:
    """Host → server: tool names/descriptions and connection status, without config."""

    request_id: str
    status: str
    tools: list[dict[str, str | None]] = field(default_factory=list)
    connection: str = "unsupported"
    truncated: bool = False
    error: str | None = None


@dataclass
class HostImportedLocalSession:
    """One local transcript the host read, normalized for import.

    :param external_session_id: Harness-native session id on the host.
    :param workspace: The session's recorded working directory, or ``None``.
    :param items: Items in ``/v1/imports`` wire shape —
        ``{"type", "response_id", "data"}`` — ready to persist server-side.
    :param title: The harness's own session title, or ``None`` to let the
        server synthesize one from the first user message.
    :param source: Harness this session came from, e.g. ``"claude"``. Carried
        per session so an "all harnesses" request can mix sources in one batch.
    :param archived: Whether the harness had archived this session; the server
        archives the imported conversation too. Absent from older hosts.
    """

    external_session_id: str
    workspace: str | None
    items: list[_JsonObject]
    title: str | None = None
    source: str = ""
    archived: bool = False


@dataclass
class HostImportLocalFrame:
    """Server → host: read the host's recent local transcripts for a harness.

    The host owns the transcripts (``~/.claude`` etc.); the server can't see
    them, so it asks the host to enumerate + normalize the most recent ones.

    :param request_id: Unique id for correlating the result.
    :param source: Harness whose local sessions to read, e.g. ``"claude"``, or
        ``"all"`` to read every supported harness on the host in one batch.
    :param limit: Maximum number of most-recent sessions to return per harness.
    :param allow_session_chunks: Whether the requesting server understands
        ``host.import_local_session_chunk``. Missing from older servers, so the
        safe default is legacy whole-session framing.
    :param progress: Whether the requesting server understands
        :class:`HostImportLocalProgressFrame`. A host sends heartbeats only when it is
        set, so an older server never sees a frame it would log as malformed.
    :param skip_external_session_ids: Sessions the server already has. A host that
        advertises :data:`CAP_IMPORT_SKIP_KNOWN` leaves them unread and counts them as
        skipped; capped at :data:`MAX_IMPORT_SKIP_IDS` on the wire.
    """

    request_id: str
    source: str
    limit: int = 10
    allow_session_chunks: bool = False
    progress: bool = False
    skip_external_session_ids: list[str] = field(default_factory=list)


@dataclass
class HostImportLocalByIdFrame:
    """Server → host: read one known local transcript without listing.

    :param request_id: Unique id for correlating the result.
    :param source: Harness namespace containing the session.
    :param session_id: Exact harness-native session id to load.
    :param allow_session_chunks: Whether the requesting server understands
        ``host.import_local_session_chunk``. Missing from older servers.
    :param progress: As on :class:`HostImportLocalFrame`.
    """

    request_id: str
    source: str
    session_id: str
    allow_session_chunks: bool = False
    progress: bool = False


@dataclass
class HostImportLocalSessionFrame:
    """Host → server: one normalized local session, streamed as it's read.

    Sent once per session so a large batch never rides in a single frame (the
    server persists each on arrival). ``total`` is the number of sessions the
    host expects to stream for this request, so the server can report progress.

    :param request_id: Correlates to the :class:`HostImportLocalFrame`.
    :param total: Total sessions the host will stream for this request.
    :param session: The normalized session to persist.
    """

    request_id: str
    total: int
    session: HostImportedLocalSession


@dataclass
class HostImportLocalSessionChunkFrame:
    """Host → server: one ordered slice of an oversized streamed session.

    A session whose single ``host.import_local_session`` frame would exceed
    the tunnel's WebSocket message cap rides as consecutive slices of that
    frame's ``session`` object JSON instead; the server reassembles them and
    then treats the result exactly like a regular session frame. The host
    streams sessions one at a time, so one session's slices are contiguous.

    :param request_id: Correlates to the :class:`HostImportLocalFrame`.
    :param total: Total sessions the host will stream for this request.
    :param seq: 0-based position of this slice within its session.
    :param last: ``True`` on the session's final slice.
    :param data: This slice of the session-object JSON.
    """

    request_id: str
    total: int
    seq: int
    last: bool
    data: str


@dataclass
class HostImportLocalDoneFrame:
    """Host → server: the import stream for a request has ended.

    :param request_id: Correlates to the :class:`HostImportLocalFrame`.
    :param status: ``"ok"`` or ``"failed"``.
    :param error: Failure detail when ``status`` is ``"failed"``.
    :param failed: Count of enumerated sessions the host could not read/parse
        (skipped, no session frame sent). The server folds these into its own
        failed tally so the reported counts account for every target.
    :param failures: Per-session detail for the sessions counted in ``failed``,
        each ``{"external_session_id", "source", "reason"}``, so the UI can name
        each failed session and why. Empty from older hosts (only ``failed``).
    :param import_code: The import code for the failure when the host classified
        it (``host_read_failed``, ``host_python_missing_sqlite``). Only a classified
        ``error`` text is shown to the user; without a code, the text is logged.
    :param skipped: Sessions left unread because the request listed them in
        ``skip_external_session_ids``. ``0`` from older hosts.
    """

    request_id: str
    status: str
    error: str | None = None
    failed: int = 0
    failures: list[_JsonObject] = field(default_factory=list)
    import_code: str | None = None
    skipped: int = 0


@dataclass
class HostImportLocalProgressFrame:
    """Host → server: how far a local import got, sent only when the request asked.

    Sent every :data:`~omnigent.host.connect._IMPORT_PROGRESS_INTERVAL_S` seconds and
    before each session, so a long enumeration or a slow read still shows the server
    the host is working.

    :param request_id: Correlates to the :class:`HostImportLocalFrame`.
    :param done: Sessions finished so far (sent, failed, or skipped unread).
    :param total: Sessions the host will process for this request, once it knows.
    :param skipped: How many of ``done`` were skipped unread (see
        :attr:`HostImportLocalFrame.skip_external_session_ids`).
    """

    request_id: str
    done: int
    total: int | None = None
    skipped: int = 0


@dataclass
class HostImportLocalProgressStopFrame:
    """Server → host: stop an import's progress frames; the import keeps reading.

    Sent once, when the server's ``import_progress`` gate turns off during an import
    that asked for progress. Hosts that predate it drop the unknown kind.

    :param request_id: The import whose progress frames to stop.
    """

    request_id: str


@dataclass
class HostImportLocalCancelFrame:
    """Server → host: stop an import the server no longer reads.

    Sent when the server ends the stream before the host's done frame (the client went
    away, or the time limit passed), so the host doesn't keep reading transcripts nobody
    will persist. Hosts that predate it drop the unknown kind and finish the batch.

    :param request_id: The import to stop.
    """

    request_id: str


@dataclass
class HostChromeProfileSetupSettingsFrame:
    """Server → host, once on connect: the deployment's Chrome browser profile setup.

    Sent only to hosts advertising :data:`CAP_CHROME_PROFILE_SETUP`, and only
    when the server has a setting. It replaces any setting from the host's own
    environment for runners spawned afterwards.

    :param profile_setup: The ``ChromeBrowserProfileSetup`` fields, e.g.
        ``{"setup_start_url": "https://sso.example.com/", ...}``.
    """

    profile_setup: _JsonObject


@dataclass
class HostChromeProfileSetupFrame:
    """Server → host: start signing the host-owned Chrome's profile in.

    :param request_id: Correlates the result, e.g. ``"9f2c41d0a7b3e6c5"``.
    :param setup_id: Server-assigned id the completion frame carries back.
    :param session_id: The session whose owner asked, e.g. ``"conv_abc123"``.
    :param start_url: The http(s) page the sign-in window opens at, in place of
        the setting's ``setup_start_url``; with it, setup runs without a setting.
        Sent only to hosts advertising :data:`CAP_CHROME_MANUAL_SIGN_IN`.
    """

    request_id: str
    setup_id: str
    session_id: str
    start_url: str | None = None


@dataclass
class HostChromeProfileSetupResultFrame:
    """Host → server: whether setup started.

    :param status: ``"started"``, ``"already_running"`` (*setup_id* names the
        running one), ``"rate_limited"`` or ``"unavailable"``.
    :param error: A fixed, user-facing reason when it didn't start.
    :param close_when_done: The running setup ends when its window closes signed in.
    """

    request_id: str
    status: str
    setup_id: str | None = None
    error: str | None = None
    close_when_done: bool = False


@dataclass
class HostChromeProfileSetupCancelFrame:
    """Server → host: stop a running setup and relaunch Chrome as it was.

    :param setup_id: The setup to stop; ``None`` stops whichever is running.
    """

    request_id: str
    setup_id: str | None = None


@dataclass
class HostChromeProfileSetupCancelResultFrame:
    """Host → server: ``"ok"`` or ``"not_found"``."""

    request_id: str
    status: str
    error: str | None = None


@dataclass
class HostChromeProfileSetupCompletedFrame:
    """Host → server, unsolicited: how a setup ended.

    :param reason: A fixed failure code when *success* is false, e.g.
        ``"window_closed"`` or ``"cancelled"``; never a page URL.
    :param message: The user-facing text for *reason*.
    """

    setup_id: str
    success: bool
    reason: str | None = None
    message: str | None = None


@dataclass
class HostChromeProfileSetupStatusFrame:
    """Server → host: report the host's current setup state."""

    request_id: str


@dataclass
class HostChromeProfileSetupStatusResultFrame:
    """Host → server: the running setup, if any, and the host's state file's setup state.

    :param state: ``"idle"``, ``"setting_up"`` or ``"setup_failed"``.
    :param message: The fixed, user-facing text for *state*, if any.
    :param setup_completed_at: ISO-8601 UTC time setup last finished.
    :param sign_in_available: Whether the host can open a sign-in window, so the tab
        may offer one; always false from a host without :data:`CAP_CHROME_MANUAL_SIGN_IN`.
    """

    request_id: str
    status: str
    setup_id: str | None = None
    state: str | None = None
    started_by_session: str | None = None
    message: str | None = None
    setup_completed_at: str | None = None
    error: str | None = None
    sign_in_available: bool = False


@dataclass
class HostChromeProfileResetFrame:
    """Server → host: delete the host-owned Chrome's profile and relaunch it signed out."""

    request_id: str
    session_id: str


@dataclass
class HostChromeProfileResetResultFrame:
    """Host → server: ``"ok"``, ``"busy"`` (setup is running) or ``"unavailable"``."""

    request_id: str
    status: str
    error: str | None = None


@dataclass
class HostChromeProfileSetupConfigFrame:
    """Server → host: read the host's saved profile setup setting, or save one.

    :param save: Replace the saved setting with *profile_setup*; read it otherwise.
    :param profile_setup: The ``ChromeBrowserProfileSetup`` fields to save, or
        ``None`` to remove the saved setting.
    """

    request_id: str
    save: bool = False
    profile_setup: _JsonObject | None = None


@dataclass
class HostChromeProfileSetupConfigResultFrame:
    """Host → server: the saved setting after the read or save.

    :param status: ``"ok"``, ``"invalid"`` (the setting to save was rejected) or ``"failed"``.
    :param profile_setup: The saved setting, or ``None`` when there is none.
    :param environment: The setting from the host's own environment variable, which
        applies when nothing is saved, or ``None``.
    """

    request_id: str
    status: str
    profile_setup: _JsonObject | None = None
    error: str | None = None
    environment: _JsonObject | None = None


@dataclass
class HostChromeBrowserConfigFrame:
    """Server → host: read whether the host runs its own Chrome, or turn it on or off.

    :param save: Turn host-owned Chrome to *enabled* and save it; read it otherwise.
    """

    request_id: str
    save: bool = False
    enabled: bool = False


@dataclass
class HostChromeBrowserConfigResultFrame:
    """Host → server: host-owned Chrome's state after the read or change.

    :param status: ``"ok"``, ``"busy"`` (setup or a copy holds Chrome), ``"unavailable"``
        (Chrome isn't installed, or another host owns the profile) or ``"failed"`` (the host
        couldn't record that Chrome is off, so left it on, or couldn't save config.yaml).
    :param enabled: Whether the host runs its own Chrome now.
    :param saved: Whether ``host.chrome_browser: host`` is in its config.yaml.
    :param requested_by_flag: The host was started with ``--chrome-browser``.
    :param external: ``OMNIGENT_CHROME_BROWSER_CDP_URL`` points runners at another Chrome.
    """

    request_id: str
    status: str
    enabled: bool = False
    saved: bool = False
    requested_by_flag: bool = False
    external: bool = False
    error: str | None = None


@dataclass
class HostChromeCopySignInsFrame:
    """Server → host: copy the owner's cookies from their everyday Chrome, or preview it.

    :param session_id: The session whose owner asked, e.g. ``"conv_abc123"``.
    :param preview: Only say what a copy would use (profile, the setting's
        domains) or why it can't run; nothing is read beyond Chrome's ``Local State``.
    :param domains: Bare domains to copy, e.g. ``["example.com"]``; the host's
        setting's ``copy_sign_in_domains`` when ``None``.
    :param all_sites: Copy every site the everyday Chrome has; ``domains`` is then
        ignored. Sent only to a host with :data:`CAP_CHROME_COPY_ALL_SIGN_INS`.
    """

    request_id: str
    session_id: str
    preview: bool = False
    domains: list[str] | None = None
    all_sites: bool = False


@dataclass
class HostChromeCopySignInsResultFrame:
    """Host → server: how the copy went.

    :param status: ``"ok"``, ``"refused"``, ``"busy"``, ``"invalid"``,
        ``"unavailable"`` or ``"failed"``.
    :param reason: For ``refused``, a fixed code such as ``"keychain_denied"``.
    :param copied: Cookies the host's Chrome holds after the copy.
    :param domains: Domains copied, or for a preview, the setting's domains.
    :param domains_copied: Listed domains with a cookie the host's Chrome now holds.
    :param domains_without_cookies: Listed domains the everyday Chrome had none for.
    :param domains_rejected: Listed domains with a cookie the host's Chrome didn't keep.
    :param skipped: Cookies that couldn't be decrypted.
    :param source_profile: The everyday Chrome profile's name, as Chrome shows it.
    :param sites_total: For a copy of every site, how many sites it had; each list
        names at most :data:`MAX_REPORTED_COPY_SITES`.
    :param sites_copied_total: For a copy of every site, how many have a cookie kept.
    """

    request_id: str
    status: str
    error: str | None = None
    reason: str | None = None
    copied: int = 0
    domains: list[str] = field(default_factory=list)
    domains_copied: list[str] = field(default_factory=list)
    domains_without_cookies: list[str] = field(default_factory=list)
    domains_rejected: list[str] = field(default_factory=list)
    skipped: int = 0
    source_profile: str | None = None
    sites_total: int | None = None
    sites_copied_total: int | None = None


HostFrame = (
    HostRecoverSessionsFrame
    | HostHelloFrame
    | HostConnectionErrorFrame
    | HostHarnessReadinessFrame
    | HostDiskStatusFrame
    | HostLaunchRunnerFrame
    | HostLaunchRunnerResultFrame
    | HostStopRunnerFrame
    | HostStopRunnerResultFrame
    | HostRunnerExitedFrame
    | HostSessionStopStatusFrame
    | HostSessionStopStatusResultFrame
    | HostRunnerStatusFrame
    | HostRunnerStatusResultFrame
    | HostStatFrame
    | HostStatResultFrame
    | HostListDirFrame
    | HostListDirResultFrame
    | HostCreateWorktreeFrame
    | HostCreateWorktreeResultFrame
    | HostRemoveWorktreeFrame
    | HostRemoveWorktreeResultFrame
    | HostListWorktreesFrame
    | HostListWorktreesResultFrame
    | HostCreateDirFrame
    | HostCreateDirResultFrame
    | HostCloneRepositoryFrame
    | HostCloneRepositoryResultFrame
    | HostInstallHarnessFrame
    | HostInstallHarnessResultFrame
    | HostRefreshHarnessesFrame
    | HostRefreshHarnessesResultFrame
    | HostHarnessReportFrame
    | HostHarnessReportResultFrame
    | HostUpdateHarnessFrame
    | HostUpdateHarnessResultFrame
    | HostProbeAccountsFrame
    | HostProbeAccountsResultFrame
    | HostHarnessLoginFrame
    | HostHarnessLoginResultFrame
    | HostHarnessLoginCancelFrame
    | HostHarnessLoginCancelResultFrame
    | HostHarnessLoginCompletedFrame
    | HostHarnessLogoutFrame
    | HostHarnessLogoutResultFrame
    | HostStoreSecretFrame
    | HostStoreSecretResultFrame
    | HostDetectCredentialsFrame
    | HostDetectCredentialsResultFrame
    | HostFsRequestFrame
    | HostFsResultFrame
    | HostWorkspaceCallFrame
    | HostWorkspaceCancelFrame
    | HostWorkspaceReplyFrame
    | HostFsWriteFrame
    | HostModelOptionsFrame
    | HostModelOptionsResultFrame
    | HostSkillsFrame
    | HostSkillsResultFrame
    | HostPluginsFrame
    | HostPluginsResultFrame
    | HostSkillContentFrame
    | HostSkillContentResultFrame
    | HostSetMcpServerEnabledFrame
    | HostSetMcpServerEnabledResultFrame
    | HostMcpToolsFrame
    | HostMcpToolsResultFrame
    | HostHarnessStartupFrame
    | HostHarnessStartupResultFrame
    | HostMcpServersFrame
    | HostMcpServersResultFrame
    | HostImportLocalFrame
    | HostImportLocalByIdFrame
    | HostImportLocalSessionFrame
    | HostImportLocalSessionChunkFrame
    | HostImportLocalDoneFrame
    | HostImportLocalProgressFrame
    | HostImportLocalProgressStopFrame
    | HostImportLocalCancelFrame
    | HostChromeProfileSetupSettingsFrame
    | HostChromeProfileSetupFrame
    | HostChromeProfileSetupResultFrame
    | HostChromeProfileSetupCancelFrame
    | HostChromeProfileSetupCancelResultFrame
    | HostChromeProfileSetupCompletedFrame
    | HostChromeProfileSetupStatusFrame
    | HostChromeProfileSetupStatusResultFrame
    | HostChromeProfileResetFrame
    | HostChromeProfileResetResultFrame
    | HostChromeProfileSetupConfigFrame
    | HostChromeProfileSetupConfigResultFrame
    | HostChromeCopySignInsFrame
    | HostChromeCopySignInsResultFrame
    | HostChromeBrowserConfigFrame
    | HostChromeBrowserConfigResultFrame
)


# ── Encode / decode ──────────────────────────────────────


# Older servers reject a readiness frame holding a state they don't know, so an
# unresponsive CLI travels as "version-too-low" plus this list for newer servers.
_CLI_UNRESPONSIVE_HARNESSES_KEY = "cli_unresponsive_harnesses"


def _encode_configured_harnesses(
    configured_harnesses: dict[str, HarnessAvailability] | None,
) -> _JsonObject:
    """Return the wire fields for a readiness map that older servers accept.

    :param configured_harnesses: Readiness keyed by harness, or ``None``.
    :returns: ``configured_harnesses`` limited to states older servers decode,
        plus ``cli_unresponsive_harnesses`` when any harness is in that state.
    """
    if configured_harnesses is None:
        return {"configured_harnesses": None}
    unresponsive = [
        harness
        for harness, availability in configured_harnesses.items()
        if availability == HARNESS_CLI_UNRESPONSIVE
    ]
    if not unresponsive:
        return {"configured_harnesses": configured_harnesses}
    return {
        "configured_harnesses": {
            harness: HARNESS_VERSION_TOO_LOW if harness in unresponsive else availability
            for harness, availability in configured_harnesses.items()
        },
        _CLI_UNRESPONSIVE_HARNESSES_KEY: unresponsive,
    }


def _encode_payload(payload: _JsonObject) -> str:
    """Serialize a frame payload, injecting the active trace context.

    Centralized so every host frame carries a W3C ``traceparent`` (and
    ``tracestate`` when set) whenever it is encoded inside an active
    span — the host tunnel is a JSON-frame transport no OTel
    auto-instrumentor can see, so this is how the Host Daemon ↔ Server
    boundary joins the distributed trace. When no span is active the
    payload is unchanged. Decoders ignore the extra envelope keys, so
    this stays wire-compatible with peers that do not read them.

    :param payload: The frame fields about to be serialized.
    :returns: The JSON wire string.
    """
    from omnigent.runtime import telemetry

    # Record the outbound body on the active span (redacted, gated by
    # content capture) before injecting propagation keys, so the span
    # shows exactly what this side sent.
    telemetry.record_message_payload(payload)
    trace_context: dict[str, str] = {}
    telemetry.inject_trace_context(trace_context)
    payload.update(trace_context)
    return json.dumps(payload)


def encode_host_frame(frame: HostFrame) -> str:
    """Serialize a host frame to its JSON wire form.

    :param frame: The host frame dataclass to encode.
    :returns: JSON string for the WebSocket text message.
    :raises TypeError: If ``frame`` is not a known host frame type.
    """
    if isinstance(frame, HostRecoverSessionsFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.RECOVER_SESSIONS.value,
                "runners": list(frame.runners),
            }
        )
    if isinstance(frame, HostHelloFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HELLO.value,
                "version": frame.version,
                "frame_protocol_version": frame.frame_protocol_version,
                "name": frame.name,
                "runners": list(frame.runners),
                **_encode_configured_harnesses(frame.configured_harnesses),
                "harness_accounts": frame.harness_accounts,
                "gateway_inference": frame.gateway_inference,
                "interactive_shells": frame.interactive_shells,
                "workspace_file_mentions": frame.workspace_file_mentions,
                "telemetry_opt_out": frame.telemetry_opt_out,
                "installation_id": frame.installation_id,
                "capabilities": list(frame.capabilities),
                "connection_id": frame.connection_id,
                "workspace_socket": frame.workspace_socket,
                "workspace_token_key": frame.workspace_token_key,
                "recover_interrupted_sessions": frame.recover_interrupted_sessions,
                # Omitted when unset, as on the runner hello.
                **(
                    {"process_age_ms": frame.process_age_ms}
                    if frame.process_age_ms is not None
                    else {}
                ),
            }
        )
    if isinstance(frame, HostConnectionErrorFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CONNECTION_ERROR.value,
                "stage": frame.stage,
                "error": frame.error,
                "retryable": frame.retryable,
            }
        )
    if isinstance(frame, HostHarnessReadinessFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_READINESS.value,
                **_encode_configured_harnesses(frame.configured_harnesses),
                "harness_accounts": frame.harness_accounts,
                "gateway_inference": frame.gateway_inference,
            }
        )
    if isinstance(frame, HostDiskStatusFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.DISK_STATUS.value,
                "volumes": [
                    {"path": v.path, "free_bytes": v.free_bytes, "total_bytes": v.total_bytes}
                    for v in frame.volumes
                ],
            }
        )
    if isinstance(frame, HostLaunchRunnerFrame):
        payload: dict[str, Any] = {
            "kind": HostFrameKind.LAUNCH_RUNNER.value,
            "request_id": frame.request_id,
            "binding_token": frame.binding_token,
            "workspace": frame.workspace,
            "session_id": frame.session_id,
            "harness": frame.harness,
            "inference_config": frame.inference_config,
            "session_env_handoff_id": frame.session_env_handoff_id,
        }
        if frame.mcp_disabled_servers_active_harnesses is not None:
            payload["mcp_disabled_servers_active_harnesses"] = (
                frame.mcp_disabled_servers_active_harnesses
            )
        if frame.scheduled_run is not None:
            payload["scheduled_run"] = frame.scheduled_run.model_dump()
        if frame.stop_evidence:
            payload["stop_evidence"] = True
        if frame.recovery:
            payload["recovery"] = True
        if frame.superseded_runner_ids is not None:
            payload["superseded_runner_ids"] = list(frame.superseded_runner_ids)
        return _encode_payload(payload)
    if isinstance(frame, HostLaunchRunnerResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.LAUNCH_RUNNER_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "runner_id": frame.runner_id,
                "error": frame.error,
                "error_code": frame.error_code,
                "workspace_recreated": frame.workspace_recreated,
            }
        )
    if isinstance(frame, HostStopRunnerFrame):
        payload = {
            "kind": HostFrameKind.STOP_RUNNER.value,
            "request_id": frame.request_id,
            "runner_id": frame.runner_id,
        }
        if frame.stop_evidence:
            payload["stop_evidence"] = True
        return _encode_payload(payload)
    if isinstance(frame, HostStopRunnerResultFrame):
        payload = {
            "kind": HostFrameKind.STOP_RUNNER_RESULT.value,
            "request_id": frame.request_id,
            "status": frame.status,
            "error": frame.error,
        }
        if frame.exit_confirmed is not None:
            payload["exit_confirmed"] = frame.exit_confirmed
        return _encode_payload(payload)
    if isinstance(frame, HostRunnerExitedFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.RUNNER_EXITED.value,
                "runner_id": frame.runner_id,
                "error": frame.error,
                "had_connected": frame.had_connected,
            }
        )
    if isinstance(frame, HostRunnerStatusFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.RUNNER_STATUS.value,
                "request_id": frame.request_id,
                "runner_id": frame.runner_id,
            }
        )
    if isinstance(frame, HostRunnerStatusResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.RUNNER_STATUS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
            }
        )
    if isinstance(frame, HostSessionStopStatusFrame | HostSessionStopStatusResultFrame):
        stop_status_payload: _JsonObject = {
            "kind": (
                HostFrameKind.SESSION_STOP_STATUS_RESULT.value
                if isinstance(frame, HostSessionStopStatusResultFrame)
                else HostFrameKind.SESSION_STOP_STATUS.value
            ),
            "request_id": frame.request_id,
            "session_id": frame.session_id,
            "runner_id": frame.runner_id,
        }
        if isinstance(frame, HostSessionStopStatusResultFrame):
            stop_status_payload["status"] = frame.status
        return _encode_payload(stop_status_payload)
    if isinstance(frame, HostStatFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.STAT.value,
                "request_id": frame.request_id,
                "path": frame.path,
            }
        )
    if isinstance(frame, HostStatResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.STAT_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "exists": frame.exists,
                "type": frame.type,
                "canonical_path": frame.canonical_path,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostListDirFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.LIST_DIR.value,
                "request_id": frame.request_id,
                "path": frame.path,
                "limit": frame.limit,
                "after": frame.after,
                "before": frame.before,
            }
        )
    if isinstance(frame, HostListDirResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.LIST_DIR_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "entries": [
                    {
                        "name": entry.name,
                        "path": entry.path,
                        "type": entry.type,
                        "bytes": entry.bytes,
                        "modified_at": entry.modified_at,
                    }
                    for entry in frame.entries
                ],
                "has_more": frame.has_more,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostCreateWorktreeFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CREATE_WORKTREE.value,
                "request_id": frame.request_id,
                "repo_path": frame.repo_path,
                "branch_name": frame.branch_name,
                "base_branch": frame.base_branch,
                "existing_branch": frame.existing_branch,
                "timeout_s": frame.timeout_s,
            }
        )
    if isinstance(frame, HostCreateWorktreeResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CREATE_WORKTREE_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "worktree_path": frame.worktree_path,
                "branch": frame.branch,
                "error": frame.error,
                "workspace": frame.workspace,
            }
        )
    if isinstance(frame, HostRemoveWorktreeFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.REMOVE_WORKTREE.value,
                "request_id": frame.request_id,
                "worktree_path": frame.worktree_path,
                "branch": frame.branch,
                "delete_branch": frame.delete_branch,
            }
        )
    if isinstance(frame, HostRemoveWorktreeResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.REMOVE_WORKTREE_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostListWorktreesFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.LIST_WORKTREES.value,
                "request_id": frame.request_id,
                "repo_path": frame.repo_path,
                "for_cleanup": frame.for_cleanup,
            }
        )
    if isinstance(frame, HostListWorktreesResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.LIST_WORKTREES_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "worktrees": frame.worktrees,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostCreateDirFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CREATE_DIR.value,
                "request_id": frame.request_id,
                "path": frame.path,
            }
        )
    if isinstance(frame, HostCreateDirResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CREATE_DIR_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "path": frame.path,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostCloneRepositoryFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CLONE_REPOSITORY.value,
                "request_id": frame.request_id,
                "url": frame.url,
                "path": frame.path,
                "branch": frame.branch,
            }
        )
    if isinstance(frame, HostCloneRepositoryResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CLONE_REPOSITORY_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "path": frame.path,
                "error": frame.error,
                "error_code": frame.error_code,
            }
        )
    if isinstance(frame, HostInstallHarnessFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.INSTALL_HARNESS.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
            }
        )
    if isinstance(frame, HostInstallHarnessResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.INSTALL_HARNESS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                **_encode_configured_harnesses(frame.configured_harnesses),
                "harness_accounts": frame.harness_accounts,
                "version": frame.version,
                "gateway_inference": frame.gateway_inference,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostHarnessReportFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_REPORT.value,
                "request_id": frame.request_id,
                "check_latest": frame.check_latest,
            }
        )
    if isinstance(frame, HostHarnessReportResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_REPORT_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "harnesses": frame.harnesses,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostUpdateHarnessFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.UPDATE_HARNESS.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
                "force": frame.force,
            }
        )
    if isinstance(frame, HostUpdateHarnessResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.UPDATE_HARNESS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "version_before": frame.version_before,
                "version_after": frame.version_after,
                "running_sessions": frame.running_sessions,
                **_encode_configured_harnesses(frame.configured_harnesses),
                "harness_accounts": frame.harness_accounts,
                "gateway_inference": frame.gateway_inference,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostRefreshHarnessesFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.REFRESH_HARNESSES.value,
                "request_id": frame.request_id,
            }
        )
    if isinstance(frame, HostRefreshHarnessesResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.REFRESH_HARNESSES_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                **_encode_configured_harnesses(frame.configured_harnesses),
                "harness_accounts": frame.harness_accounts,
                "gateway_inference": frame.gateway_inference,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostProbeAccountsFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.PROBE_HARNESS_ACCOUNTS.value,
                "request_id": frame.request_id,
                "refresh_codex": frame.refresh_codex,
            }
        )
    if isinstance(frame, HostProbeAccountsResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.PROBE_HARNESS_ACCOUNTS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "harness_accounts": frame.harness_accounts,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostHarnessLoginFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_LOGIN.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
                "login_id": frame.login_id,
            }
        )
    if isinstance(frame, HostHarnessLoginResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_LOGIN_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "login_id": frame.login_id,
                "verification_url": frame.verification_url,
                "user_code": frame.user_code,
                "expires_at": frame.expires_at,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostHarnessLoginCancelFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_LOGIN_CANCEL.value,
                "request_id": frame.request_id,
                "login_id": frame.login_id,
            }
        )
    if isinstance(frame, HostHarnessLoginCancelResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_LOGIN_CANCEL_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostHarnessLoginCompletedFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_LOGIN_COMPLETED.value,
                "login_id": frame.login_id,
                "success": frame.success,
                "expired": frame.expired,
                "error": frame.error,
                **_encode_configured_harnesses(frame.configured_harnesses),
                "harness_accounts": frame.harness_accounts,
            }
        )
    if isinstance(frame, HostHarnessLogoutFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_LOGOUT.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
            }
        )
    if isinstance(frame, HostHarnessLogoutResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_LOGOUT_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                **_encode_configured_harnesses(frame.configured_harnesses),
                "harness_accounts": frame.harness_accounts,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostStoreSecretFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.STORE_SECRET.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
                "kind_": frame.kind,
                "secret_value": frame.secret_value,
                "base_url": frame.base_url,
                "default_model": frame.default_model,
                "wire_api": frame.wire_api,
                "env_var": frame.env_var,
            }
        )
    if isinstance(frame, HostStoreSecretResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.STORE_SECRET_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                **_encode_configured_harnesses(frame.configured_harnesses),
                "harness_accounts": frame.harness_accounts,
                "gateway_inference": frame.gateway_inference,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostDetectCredentialsFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.DETECT_CREDENTIALS.value,
                "request_id": frame.request_id,
            }
        )
    if isinstance(frame, HostDetectCredentialsResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.DETECT_CREDENTIALS_RESULT.value,
                "request_id": frame.request_id,
                "credentials": frame.credentials,
            }
        )
    if isinstance(frame, HostFsRequestFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.FS_REQUEST.value,
                "request_id": frame.request_id,
                "op": frame.op,
                "workspace": frame.workspace,
                "session_id": frame.session_id,
                "params": frame.params,
            }
        )
    if isinstance(frame, HostFsWriteFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.FS_WRITE_REQUEST.value,
                "request_id": frame.request_id,
                "op": frame.op,
                "workspace": frame.workspace,
                "session_id": frame.session_id,
                "params": frame.params,
            }
        )
    if isinstance(frame, HostWorkspaceCallFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.WORKSPACE_CALL.value,
                "request_id": frame.request_id,
                "workspace": frame.workspace,
                "method": frame.method,
                "request": base64.b64encode(frame.request).decode(),
                # Older hosts ignore these keys, and serve no pull request call.
                **({"session_id": frame.session_id} if frame.session_id is not None else {}),
                **(
                    {
                        "vouch": {
                            "server_tracked": frame.vouch.server_tracked,
                            "default_pr_url": frame.vouch.default_pr_url,
                        }
                    }
                    if frame.vouch is not None
                    else {}
                ),
                **({"account_rights": True} if frame.account_rights else {}),
                **(
                    {"github_read_budget": frame.github_read_budget}
                    if frame.github_read_budget is not None
                    else {}
                ),
                **(
                    {"github_etag_reads": frame.github_etag_reads}
                    if frame.github_etag_reads is not None
                    else {}
                ),
                **(
                    {"working_copy_snapshot": frame.working_copy_snapshot}
                    if frame.working_copy_snapshot is not None
                    else {}
                ),
            }
        )
    if isinstance(frame, HostWorkspaceCancelFrame):
        return _encode_payload(
            {"kind": HostFrameKind.WORKSPACE_CANCEL.value, "request_id": frame.request_id}
        )
    if isinstance(frame, HostWorkspaceReplyFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.WORKSPACE_REPLY.value,
                "request_id": frame.request_id,
                "message": None
                if frame.message is None
                else base64.b64encode(frame.message).decode(),
                "done": frame.done,
                "error_code": frame.error_code,
                "error_message": frame.error_message,
                **({"error_reason": frame.error_reason} if frame.error_reason else {}),
            }
        )
    if isinstance(frame, HostFsResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.FS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "payload": frame.payload,
                "error_status": frame.error_status,
                "error_code": frame.error_code,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostModelOptionsFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.MODEL_OPTIONS.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
            }
        )
    if isinstance(frame, HostModelOptionsResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.MODEL_OPTIONS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "models": frame.models,
                "error": frame.error,
                "routable_models": frame.routable_models,
            }
        )
    if isinstance(frame, HostSkillsFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.SKILLS.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
                "path": frame.path,
                "session_id": frame.session_id,
                "agent_id": frame.agent_id,
                "agent_version": frame.agent_version,
                "sub_agent_name": frame.sub_agent_name,
                "skills_filter": frame.skills_filter,
                "workflows_enabled": frame.workflows_enabled,
                "session_triggers_enabled": frame.session_triggers_enabled,
                "session_skills": frame.session_skills,
            }
        )
    if isinstance(frame, HostSkillsResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.SKILLS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "skills": frame.skills,
                "error": frame.error,
                "error_code": frame.error_code,
                "session_id": frame.session_id,
                "agent_id": frame.agent_id,
                "warnings": frame.warnings,
            }
        )
    if isinstance(frame, HostPluginsFrame):
        return _encode_payload(
            {"kind": HostFrameKind.PLUGINS.value, "request_id": frame.request_id}
        )
    if isinstance(frame, HostPluginsResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.PLUGINS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "plugins": frame.plugins,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostSkillContentFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.SKILL_CONTENT.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
                "name": frame.name,
                "source_id": frame.source_id,
            }
        )
    if isinstance(frame, HostSkillContentResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.SKILL_CONTENT_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "skill": frame.skill,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostSetMcpServerEnabledFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.SET_MCP_SERVER_ENABLED.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
                "server": frame.server,
                "enabled": frame.enabled,
                "plugin": frame.plugin,
                "source_id": frame.source_id,
            }
        )
    if isinstance(frame, HostSetMcpServerEnabledResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.SET_MCP_SERVER_ENABLED_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "server": frame.server,
                "error": frame.error,
                "error_code": frame.error_code,
            }
        )
    if isinstance(frame, HostMcpToolsFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.MCP_TOOLS.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
                "server": frame.server,
                "plugin": frame.plugin,
                "source_id": frame.source_id,
            }
        )
    if isinstance(frame, HostMcpToolsResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.MCP_TOOLS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "tools": frame.tools,
                "connection": frame.connection,
                "truncated": frame.truncated,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostHarnessStartupFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_STARTUP.value,
                "request_id": frame.request_id,
                "harness": frame.harness,
            }
        )
    if isinstance(frame, HostHarnessStartupResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.HARNESS_STARTUP_RESULT.value,
                "request_id": frame.request_id,
                "startup": frame.startup.model_dump() if frame.startup is not None else None,
            }
        )
    if isinstance(frame, HostMcpServersFrame):
        return _encode_payload(
            {"kind": HostFrameKind.MCP_SERVERS.value, "request_id": frame.request_id}
        )
    if isinstance(frame, HostMcpServersResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.MCP_SERVERS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "mcp_servers": frame.mcp_servers,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostImportLocalFrame):
        request: _JsonObject = {
            "kind": HostFrameKind.IMPORT_LOCAL.value,
            "request_id": frame.request_id,
            "source": frame.source,
            "limit": frame.limit,
            "allow_session_chunks": frame.allow_session_chunks,
        }
        # Only the fields a request uses are sent, so a request without them is the same
        # frame an older server sends.
        if frame.progress:
            request["progress"] = True
        if frame.skip_external_session_ids:
            request["skip_external_session_ids"] = list(
                frame.skip_external_session_ids[:MAX_IMPORT_SKIP_IDS]
            )
        return _encode_payload(request)
    if isinstance(frame, HostImportLocalByIdFrame):
        by_id: _JsonObject = {
            "kind": HostFrameKind.IMPORT_LOCAL_BY_ID.value,
            "request_id": frame.request_id,
            "source": frame.source,
            "session_id": frame.session_id,
            "allow_session_chunks": frame.allow_session_chunks,
        }
        if frame.progress:
            by_id["progress"] = True
        return _encode_payload(by_id)
    if isinstance(frame, HostImportLocalSessionFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.IMPORT_LOCAL_SESSION.value,
                "request_id": frame.request_id,
                "total": frame.total,
                "session": _imported_local_session_payload(frame.session),
            }
        )
    if isinstance(frame, HostImportLocalSessionChunkFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.IMPORT_LOCAL_SESSION_CHUNK.value,
                "request_id": frame.request_id,
                "total": frame.total,
                "seq": frame.seq,
                "last": frame.last,
                "data": frame.data,
            }
        )
    if isinstance(frame, HostImportLocalDoneFrame):
        done_payload: _JsonObject = {
            "kind": HostFrameKind.IMPORT_LOCAL_DONE.value,
            "request_id": frame.request_id,
            "status": frame.status,
            "error": frame.error,
            "failed": frame.failed,
            "failures": frame.failures,
            "import_code": frame.import_code,
        }
        if frame.skipped:
            done_payload["skipped"] = frame.skipped
        return _encode_payload(done_payload)
    if isinstance(frame, HostImportLocalProgressFrame):
        progress_payload: _JsonObject = {
            "kind": HostFrameKind.IMPORT_LOCAL_PROGRESS.value,
            "request_id": frame.request_id,
            "done": frame.done,
            "total": frame.total,
        }
        if frame.skipped:
            progress_payload["skipped"] = frame.skipped
        return _encode_payload(progress_payload)
    if isinstance(frame, HostImportLocalCancelFrame):
        return _encode_payload(
            {"kind": HostFrameKind.IMPORT_LOCAL_CANCEL.value, "request_id": frame.request_id}
        )
    if isinstance(frame, HostImportLocalProgressStopFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.IMPORT_LOCAL_PROGRESS_STOP.value,
                "request_id": frame.request_id,
            }
        )
    if isinstance(frame, HostChromeProfileSetupSettingsFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_SETTINGS.value,
                "profile_setup": frame.profile_setup,
            }
        )
    if isinstance(frame, HostChromeProfileSetupFrame):
        setup_payload: _JsonObject = {
            "kind": HostFrameKind.CHROME_PROFILE_SETUP.value,
            "request_id": frame.request_id,
            "setup_id": frame.setup_id,
            "session_id": frame.session_id,
        }
        if frame.start_url is not None:
            setup_payload["start_url"] = frame.start_url
        return _encode_payload(setup_payload)
    if isinstance(frame, HostChromeProfileSetupResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "setup_id": frame.setup_id,
                "error": frame.error,
                "close_when_done": frame.close_when_done,
            }
        )
    if isinstance(frame, HostChromeProfileSetupCancelFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_CANCEL.value,
                "request_id": frame.request_id,
                "setup_id": frame.setup_id,
            }
        )
    if isinstance(frame, HostChromeProfileSetupCancelResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_CANCEL_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostChromeProfileSetupCompletedFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_COMPLETED.value,
                "setup_id": frame.setup_id,
                "success": frame.success,
                "reason": frame.reason,
                "message": frame.message,
            }
        )
    if isinstance(frame, HostChromeProfileSetupStatusFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_STATUS.value,
                "request_id": frame.request_id,
            }
        )
    if isinstance(frame, HostChromeProfileSetupStatusResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_STATUS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "setup_id": frame.setup_id,
                "state": frame.state,
                "started_by_session": frame.started_by_session,
                "message": frame.message,
                "setup_completed_at": frame.setup_completed_at,
                "error": frame.error,
                "sign_in_available": frame.sign_in_available,
            }
        )
    if isinstance(frame, HostChromeProfileResetFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_RESET.value,
                "request_id": frame.request_id,
                "session_id": frame.session_id,
            }
        )
    if isinstance(frame, HostChromeProfileResetResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_RESET_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostChromeProfileSetupConfigFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_CONFIG.value,
                "request_id": frame.request_id,
                "save": frame.save,
                "profile_setup": frame.profile_setup,
            }
        )
    if isinstance(frame, HostChromeProfileSetupConfigResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_PROFILE_SETUP_CONFIG_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "profile_setup": frame.profile_setup,
                "error": frame.error,
                "environment": frame.environment,
            }
        )
    if isinstance(frame, HostChromeBrowserConfigFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_BROWSER_CONFIG.value,
                "request_id": frame.request_id,
                "save": frame.save,
                "enabled": frame.enabled,
            }
        )
    if isinstance(frame, HostChromeBrowserConfigResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_BROWSER_CONFIG_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "enabled": frame.enabled,
                "saved": frame.saved,
                "requested_by_flag": frame.requested_by_flag,
                "external": frame.external,
                "error": frame.error,
            }
        )
    if isinstance(frame, HostChromeCopySignInsFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_COPY_SIGN_INS.value,
                "request_id": frame.request_id,
                "session_id": frame.session_id,
                "preview": frame.preview,
                "domains": frame.domains,
                # Absent when off, so the frame stays as an older host knows it.
                **({"all_sites": True} if frame.all_sites else {}),
            }
        )
    if isinstance(frame, HostChromeCopySignInsResultFrame):
        return _encode_payload(
            {
                "kind": HostFrameKind.CHROME_COPY_SIGN_INS_RESULT.value,
                "request_id": frame.request_id,
                "status": frame.status,
                "error": frame.error,
                "reason": frame.reason,
                "copied": frame.copied,
                "domains": frame.domains,
                "domains_copied": frame.domains_copied,
                "domains_without_cookies": frame.domains_without_cookies,
                "domains_rejected": frame.domains_rejected,
                "skipped": frame.skipped,
                "source_profile": frame.source_profile,
                # Only a copy of every site has totals; absent, the frame is as before.
                **(
                    {
                        "sites_total": frame.sites_total,
                        "sites_copied_total": frame.sites_copied_total,
                    }
                    if frame.sites_total is not None
                    else {}
                ),
            }
        )
    raise TypeError(f"unknown host frame type: {type(frame).__name__}")


def _imported_local_session_payload(session: HostImportedLocalSession) -> _JsonObject:
    """Build the wire ``session`` object shared by whole and chunked frames."""
    return {
        "external_session_id": session.external_session_id,
        "workspace": session.workspace,
        "items": session.items,
        "title": session.title,
        "source": session.source,
        "archived": session.archived,
    }


# Sessions whose JSON runs past this many characters are streamed as
# ``host.import_local_session_chunk`` slices of this size instead of one
# ``host.import_local_session`` frame, which would otherwise exceed the
# tunnel's WebSocket message cap (RUNNER_TUNNEL_MAX_MESSAGE_BYTES, 100 MiB)
# and drop the whole host connection. json.dumps output is ASCII, so an
# encoded slice frame stays under ~2x this size even with worst-case JSON
# string escaping.
IMPORT_SESSION_CHUNK_CHARS = 8 * 1024 * 1024

# Serialized reassembly cap for one chunked session, enforced server-side so a
# buggy or hostile host cannot retain unbounded chunk text. Decoding and the
# completed session object require additional transient memory.
IMPORT_SESSION_MAX_REASSEMBLED_CHARS = 512 * 1024 * 1024

# Bound all in-flight chunk buffers on one host connection. A host may serve
# several concurrent import requests, so the per-session cap alone is not an
# aggregate memory bound.
IMPORT_SESSION_MAX_CONNECTION_REASSEMBLED_CHARS = 512 * 1024 * 1024

# The most external session ids a server sends a host to skip. A re-run remembers at
# most this many, so the list stays a short frame.
MAX_IMPORT_SKIP_IDS = 200


class ImportSessionChunkingUnsupportedError(ValueError):
    """A legacy server cannot safely accept one oversized session frame."""


def encode_import_local_session_frames(
    request_id: str,
    total: int,
    session: HostImportedLocalSession,
    *,
    allow_chunks: bool,
) -> Iterator[str]:
    """Encode one streamed session, slicing it into chunks when oversized.

    Yields a single ``host.import_local_session`` frame when the session is
    small. When the server explicitly negotiated chunk support, larger
    sessions use consecutive ``host.import_local_session_chunk`` frames. An
    older server gets legacy whole-session framing up to its WebSocket limit;
    anything larger fails this session locally instead of dropping the tunnel.
    """
    session_json = json.dumps(_imported_local_session_payload(session))
    if len(session_json) <= IMPORT_SESSION_CHUNK_CHARS or not allow_chunks:
        whole_frame = encode_host_frame(
            HostImportLocalSessionFrame(request_id=request_id, total=total, session=session)
        )
        if len(whole_frame.encode("utf-8")) > RUNNER_TUNNEL_MAX_MESSAGE_BYTES:
            raise ImportSessionChunkingUnsupportedError(
                "session exceeds the legacy host-tunnel message limit"
            )
        yield whole_frame
        return
    end = len(session_json)
    for seq, start in enumerate(range(0, end, IMPORT_SESSION_CHUNK_CHARS)):
        stop = start + IMPORT_SESSION_CHUNK_CHARS
        yield encode_host_frame(
            HostImportLocalSessionChunkFrame(
                request_id=request_id,
                total=total,
                seq=seq,
                last=stop >= end,
                data=session_json[start:stop],
            )
        )


class ImportLocalSessionChunkAssembler:
    """Reassemble one import request's chunked sessions, in arrival order.

    The host streams sessions sequentially and one session's slices
    contiguously, so a single buffer per request suffices: ``seq == 0`` opens
    a session and its ``last`` slice completes it. A session that turns out
    unusable fails once, on the offending slice, and its remaining slices are
    skipped so the next session still assembles. A session whose final slice
    never arrives stays ``in_progress`` until the next session's first slice
    or the request's done frame, where the caller counts it as failed.
    """

    def __init__(self, max_chars: int = IMPORT_SESSION_MAX_REASSEMBLED_CHARS) -> None:
        self._max_chars = max_chars
        self._parts: list[str] = []
        self._chars = 0
        self._next_seq = 0
        # The current session already failed; ignore its remaining slices.
        self._skipping = False

    @property
    def buffered_chars(self) -> int:
        """Characters currently retained by this assembler."""
        return self._chars

    @property
    def in_progress(self) -> bool:
        """Whether a session started and has neither completed nor failed."""
        return self._next_seq > 0 and not self._skipping

    def opens_new_session(self, frame: HostImportLocalSessionChunkFrame) -> bool:
        """Whether *frame* starts a session while the previous one is still incomplete."""
        return frame.seq == 0 and self.in_progress

    def _reset(self) -> None:
        self._parts = []
        self._chars = 0
        self._next_seq = 0
        self._skipping = False

    def _fail(self, reason: str, frame: HostImportLocalSessionChunkFrame) -> NoReturn:
        # Free the buffer now; skip the rest of this session unless this was its final slice.
        if frame.last:
            self._reset()
        else:
            self._parts = []
            self._chars = 0
            self._skipping = True
        raise ValueError(reason)

    def add(
        self,
        frame: HostImportLocalSessionChunkFrame,
        *,
        budget: int | None = None,
    ) -> HostImportedLocalSession | None:
        """Fold in one slice; return the session on its final slice.

        :param budget: Characters this session may still buffer before the
            connection-wide cap is reached; ``None`` applies only the
            per-session cap.
        :raises ValueError: Once per unusable session: on the slice that is
            out of order, non-ASCII, or over a cap, or on the final slice when
            the slices do not reassemble into a valid session object. The
            caller counts one failed session and keeps the stream alive.
        """
        text = self.add_text(frame, budget=budget)
        return None if text is None else decode_imported_local_session_json(text)

    def add_text(
        self,
        frame: HostImportLocalSessionChunkFrame,
        *,
        budget: int | None = None,
    ) -> str | None:
        """Like :meth:`add`, but return the reassembled session JSON undecoded.

        For a caller that queues the session and decodes it later, so a large one
        waits as text and decodes off the event loop (:func:`decode_imported_local_session_json`).
        Raises like :meth:`add`, except that an invalid session object only decoding finds.
        """
        if frame.seq == 0:
            self._reset()
        elif self._skipping:
            if frame.last:
                self._reset()
            return None
        if frame.seq != self._next_seq:
            self._fail(f"slice out of order (got seq {frame.seq}, want {self._next_seq})", frame)
        # Slices are json.dumps output, so they are ASCII; anything else would let
        # the character counts below understate the bytes buffered by up to 4x.
        if not frame.data.isascii():
            self._fail("slice contains non-ASCII text", frame)
        limit = self._max_chars if budget is None else min(self._max_chars, budget)
        if self._chars + len(frame.data) > limit:
            self._fail(f"chunked session exceeds {limit} characters", frame)
        self._next_seq += 1
        self._chars += len(frame.data)
        self._parts.append(frame.data)
        if not frame.last:
            return None
        parts = self._parts
        self._reset()
        return "".join(parts)


def decode_imported_local_session_json(text: str) -> HostImportedLocalSession:
    """Decode a reassembled chunked session's JSON.

    :raises ValueError: If it is not valid JSON or not a valid session object.
    """
    try:
        raw = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError(f"chunked session is not valid JSON: {exc}") from exc
    return _decode_imported_local_session(raw)


def decode_host_frame(text: str) -> HostFrame:
    """Parse a JSON wire frame back into its host frame dataclass.

    :param text: Raw JSON frame text from the WebSocket.
    :returns: The typed host frame dataclass.
    :raises ValueError: On malformed JSON, missing ``kind``, unknown
        kind, or missing required fields.
    """
    msg = _parse_frame_object(text)
    kind = _parse_host_frame_kind(msg)
    return _decode_known_host_frame(kind, msg)


def _parse_frame_object(text: str) -> _JsonObject:
    """Parse a JSON frame object.

    :param text: Raw JSON frame text.
    :returns: Decoded frame object.
    :raises ValueError: If the payload is not a JSON object.
    """
    try:
        msg = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"frame is not valid JSON: {exc}") from exc
    if not isinstance(msg, dict):
        raise ValueError(f"frame must be a JSON object, got {type(msg).__name__}")
    return msg


def _parse_host_frame_kind(msg: _JsonObject) -> HostFrameKind:
    """Parse the host frame kind discriminator.

    :param msg: Decoded frame object.
    :returns: Host frame kind enum.
    :raises ValueError: If ``kind`` is missing or unknown.
    """
    kind = msg.get("kind")
    if not isinstance(kind, str):
        raise ValueError("frame missing 'kind' field")
    try:
        return HostFrameKind(kind)
    except ValueError as exc:
        raise ValueError(f"unknown host frame kind: {kind!r}") from exc


def _decode_known_host_frame(
    kind: HostFrameKind,
    msg: _JsonObject,
) -> HostFrame:
    """Decode a host frame with a validated kind.

    :param kind: Parsed host frame kind.
    :param msg: Decoded frame object.
    :returns: The typed host frame dataclass.
    :raises ValueError: If the kind is unexpectedly unhandled.
    """
    match kind:
        case HostFrameKind.RECOVER_SESSIONS:
            return HostRecoverSessionsFrame(
                runners=_optional_str_list(msg, "runners"),
            )
        case HostFrameKind.HELLO:
            return _decode_host_hello(msg)
        case HostFrameKind.CONNECTION_ERROR:
            return HostConnectionErrorFrame(
                stage=_required_str(msg, "stage"),
                error=_required_str(msg, "error"),
                retryable=_required_bool(msg, "retryable"),
            )
        case HostFrameKind.DISK_STATUS:
            return _decode_disk_status(msg)
        case HostFrameKind.HARNESS_READINESS:
            return _decode_harness_readiness(msg)
        case HostFrameKind.LAUNCH_RUNNER:
            return _decode_launch_runner(msg)
        case HostFrameKind.LAUNCH_RUNNER_RESULT:
            return _decode_launch_runner_result(msg)
        case HostFrameKind.STOP_RUNNER:
            return _decode_stop_runner(msg)
        case HostFrameKind.STOP_RUNNER_RESULT:
            return _decode_stop_runner_result(msg)
        case HostFrameKind.RUNNER_EXITED:
            return _decode_runner_exited(msg)
        case HostFrameKind.SESSION_STOP_STATUS:
            return HostSessionStopStatusFrame(
                request_id=_required_str(msg, "request_id"),
                session_id=_required_str(msg, "session_id"),
                runner_id=_required_str(msg, "runner_id"),
            )
        case HostFrameKind.SESSION_STOP_STATUS_RESULT:
            return HostSessionStopStatusResultFrame(
                request_id=_required_str(msg, "request_id"),
                session_id=_required_str(msg, "session_id"),
                runner_id=_required_str(msg, "runner_id"),
                status=_required_str(msg, "status"),
            )
        case HostFrameKind.RUNNER_STATUS:
            return _decode_runner_status(msg)
        case HostFrameKind.RUNNER_STATUS_RESULT:
            return _decode_runner_status_result(msg)
        case HostFrameKind.STAT:
            return _decode_stat(msg)
        case HostFrameKind.STAT_RESULT:
            return _decode_stat_result(msg)
        case HostFrameKind.LIST_DIR:
            return _decode_list_dir(msg)
        case HostFrameKind.LIST_DIR_RESULT:
            return _decode_list_dir_result(msg)
        case HostFrameKind.CREATE_WORKTREE:
            return _decode_create_worktree(msg)
        case HostFrameKind.CREATE_WORKTREE_RESULT:
            return _decode_create_worktree_result(msg)
        case HostFrameKind.REMOVE_WORKTREE:
            return _decode_remove_worktree(msg)
        case HostFrameKind.REMOVE_WORKTREE_RESULT:
            return _decode_remove_worktree_result(msg)
        case HostFrameKind.LIST_WORKTREES:
            return _decode_list_worktrees(msg)
        case HostFrameKind.LIST_WORKTREES_RESULT:
            return _decode_list_worktrees_result(msg)
        case HostFrameKind.CREATE_DIR:
            return _decode_create_dir(msg)
        case HostFrameKind.CREATE_DIR_RESULT:
            return _decode_create_dir_result(msg)
        case HostFrameKind.CLONE_REPOSITORY:
            return _decode_clone_repository(msg)
        case HostFrameKind.CLONE_REPOSITORY_RESULT:
            return _decode_clone_repository_result(msg)
        case HostFrameKind.INSTALL_HARNESS:
            return _decode_install_harness(msg)
        case HostFrameKind.INSTALL_HARNESS_RESULT:
            return _decode_install_harness_result(msg)
        case HostFrameKind.HARNESS_REPORT:
            return HostHarnessReportFrame(
                request_id=_required_str(msg, "request_id"),
                check_latest=bool(msg.get("check_latest", False)),
            )
        case HostFrameKind.HARNESS_REPORT_RESULT:
            return _decode_harness_report_result(msg)
        case HostFrameKind.UPDATE_HARNESS:
            return HostUpdateHarnessFrame(
                request_id=_required_str(msg, "request_id"),
                harness=_required_str(msg, "harness"),
                force=bool(msg.get("force", False)),
            )
        case HostFrameKind.UPDATE_HARNESS_RESULT:
            return _decode_update_harness_result(msg)
        case HostFrameKind.REFRESH_HARNESSES:
            return HostRefreshHarnessesFrame(request_id=_required_str(msg, "request_id"))
        case HostFrameKind.REFRESH_HARNESSES_RESULT:
            return _decode_refresh_harnesses_result(msg)
        case HostFrameKind.PROBE_HARNESS_ACCOUNTS:
            return HostProbeAccountsFrame(
                request_id=_required_str(msg, "request_id"),
                refresh_codex=(
                    _required_bool(msg, "refresh_codex") if "refresh_codex" in msg else False
                ),
            )
        case HostFrameKind.PROBE_HARNESS_ACCOUNTS_RESULT:
            return HostProbeAccountsResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
                error=_optional_nullable_str(msg, "error"),
            )
        case HostFrameKind.HARNESS_LOGIN:
            return HostHarnessLoginFrame(
                request_id=_required_str(msg, "request_id"),
                harness=_required_str(msg, "harness"),
                login_id=_required_str(msg, "login_id"),
            )
        case HostFrameKind.HARNESS_LOGIN_RESULT:
            return HostHarnessLoginResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                login_id=_optional_nullable_str(msg, "login_id"),
                verification_url=_optional_nullable_str(msg, "verification_url"),
                user_code=_optional_nullable_str(msg, "user_code"),
                expires_at=_optional_nullable_int(msg, "expires_at"),
                error=_optional_nullable_str(msg, "error"),
            )
        case HostFrameKind.HARNESS_LOGIN_CANCEL:
            return HostHarnessLoginCancelFrame(
                request_id=_required_str(msg, "request_id"),
                login_id=_required_str(msg, "login_id"),
            )
        case HostFrameKind.HARNESS_LOGIN_CANCEL_RESULT:
            return HostHarnessLoginCancelResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                error=_optional_nullable_str(msg, "error"),
            )
        case HostFrameKind.HARNESS_LOGIN_COMPLETED:
            return HostHarnessLoginCompletedFrame(
                login_id=_required_str(msg, "login_id"),
                success=_required_bool(msg, "success"),
                expired=_required_bool(msg, "expired") if "expired" in msg else False,
                error=_optional_nullable_str(msg, "error"),
                configured_harnesses=_decode_configured_harnesses(msg),
                harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
            )
        case HostFrameKind.HARNESS_LOGOUT:
            return HostHarnessLogoutFrame(
                request_id=_required_str(msg, "request_id"),
                harness=_required_str(msg, "harness"),
            )
        case HostFrameKind.HARNESS_LOGOUT_RESULT:
            return HostHarnessLogoutResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                configured_harnesses=_decode_configured_harnesses(msg),
                harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
                error=_optional_nullable_str(msg, "error"),
            )
        case HostFrameKind.STORE_SECRET:
            return _decode_store_secret(msg)
        case HostFrameKind.STORE_SECRET_RESULT:
            return _decode_store_secret_result(msg)
        case HostFrameKind.DETECT_CREDENTIALS:
            return HostDetectCredentialsFrame(request_id=_required_str(msg, "request_id"))
        case HostFrameKind.DETECT_CREDENTIALS_RESULT:
            return _decode_detect_credentials_result(msg)
        case HostFrameKind.FS_REQUEST:
            return _decode_fs_request(msg)
        case HostFrameKind.FS_RESULT:
            return _decode_fs_result(msg)
        case HostFrameKind.WORKSPACE_CALL:
            return HostWorkspaceCallFrame(
                request_id=_required_str(msg, "request_id"),
                workspace=_required_str(msg, "workspace"),
                method=_required_str(msg, "method"),
                request=base64.b64decode(_optional_nullable_str(msg, "request") or ""),
                session_id=_optional_nullable_str(msg, "session_id"),
                vouch=_optional_pull_request_vouch(msg, "vouch"),
                account_rights=_optional_bool(msg, "account_rights"),
                github_read_budget=(
                    _optional_bool(msg, "github_read_budget")
                    if msg.get("github_read_budget") is not None
                    else None
                ),
                github_etag_reads=(
                    _optional_bool(msg, "github_etag_reads")
                    if msg.get("github_etag_reads") is not None
                    else None
                ),
                working_copy_snapshot=(
                    _optional_bool(msg, "working_copy_snapshot")
                    if msg.get("working_copy_snapshot") is not None
                    else None
                ),
            )
        case HostFrameKind.WORKSPACE_CANCEL:
            return HostWorkspaceCancelFrame(request_id=_required_str(msg, "request_id"))
        case HostFrameKind.WORKSPACE_REPLY:
            message = _optional_nullable_str(msg, "message")
            return HostWorkspaceReplyFrame(
                request_id=_required_str(msg, "request_id"),
                message=None if message is None else base64.b64decode(message),
                done=_optional_bool(msg, "done"),
                error_code=_optional_nullable_str(msg, "error_code"),
                error_message=_optional_nullable_str(msg, "error_message"),
                error_reason=_optional_nullable_str(msg, "error_reason"),
            )
        case HostFrameKind.FS_WRITE_REQUEST:
            return _decode_fs_write_request(msg)
        case HostFrameKind.MODEL_OPTIONS:
            return _decode_model_options(msg)
        case HostFrameKind.MODEL_OPTIONS_RESULT:
            return _decode_model_options_result(msg)
        case HostFrameKind.SKILLS:
            raw_filter = msg.get("skills_filter", "all")
            skills_filter: str | list[str]
            if isinstance(raw_filter, list):
                skills_filter = _optional_str_list(msg, "skills_filter")
            elif isinstance(raw_filter, str) and raw_filter in ("all", "none"):
                skills_filter = raw_filter
            else:
                raise ValueError("skills_filter must be all, none, or a list of names")
            return HostSkillsFrame(
                request_id=_required_str(msg, "request_id"),
                harness=_required_str(msg, "harness"),
                path=_required_str(msg, "path"),
                session_id=_optional_nullable_str(msg, "session_id"),
                agent_id=_optional_nullable_str(msg, "agent_id"),
                agent_version=_optional_nullable_str(msg, "agent_version"),
                sub_agent_name=_optional_nullable_str(msg, "sub_agent_name"),
                skills_filter=skills_filter,
                workflows_enabled=msg.get("workflows_enabled") is True,
                session_triggers_enabled=msg.get("session_triggers_enabled") is True,
                session_skills=_optional_str_list(msg, "session_skills"),
            )
        case HostFrameKind.SKILLS_RESULT:
            return _decode_skills_result(msg)
        case HostFrameKind.HARNESS_STARTUP:
            return HostHarnessStartupFrame(
                request_id=_required_str(msg, "request_id"), harness=_required_str(msg, "harness")
            )
        case HostFrameKind.HARNESS_STARTUP_RESULT:
            request_id = _required_str(msg, "request_id")
            try:
                startup = HarnessStartup.model_validate(msg.get("startup"))
            except ValidationError:
                # Keep correlation so malformed replies fail promptly instead of timing out.
                startup = None
            return HostHarnessStartupResultFrame(request_id, startup)
        case HostFrameKind.MCP_SERVERS:
            return HostMcpServersFrame(request_id=_required_str(msg, "request_id"))
        case HostFrameKind.MCP_SERVERS_RESULT:
            return _decode_mcp_servers_result(msg)
        case HostFrameKind.PLUGINS:
            return HostPluginsFrame(request_id=_required_str(msg, "request_id"))
        case HostFrameKind.PLUGINS_RESULT:
            return _decode_plugins_result(msg)
        case HostFrameKind.SKILL_CONTENT:
            return HostSkillContentFrame(
                request_id=_required_str(msg, "request_id"),
                harness=_required_str(msg, "harness"),
                name=_required_str(msg, "name"),
                source_id=_optional_nullable_str(msg, "source_id"),
            )
        case HostFrameKind.SKILL_CONTENT_RESULT:
            return _decode_skill_content_result(msg)
        case HostFrameKind.SET_MCP_SERVER_ENABLED:
            return HostSetMcpServerEnabledFrame(
                request_id=_required_str(msg, "request_id"),
                harness=_required_str(msg, "harness"),
                server=_required_str(msg, "server"),
                enabled=_required_bool(msg, "enabled"),
                plugin=_optional_nullable_str(msg, "plugin"),
                source_id=_optional_nullable_str(msg, "source_id"),
            )
        case HostFrameKind.SET_MCP_SERVER_ENABLED_RESULT:
            raw_server = msg.get("server")
            servers = _decode_mcp_servers_result(
                {
                    **msg,
                    "mcp_servers": [raw_server] if raw_server is not None else [],
                }
            ).mcp_servers
            return HostSetMcpServerEnabledResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                server=servers[0] if servers else None,
                error=_optional_nullable_str(msg, "error"),
                error_code=_optional_nullable_str(msg, "error_code"),
            )
        case HostFrameKind.MCP_TOOLS:
            return HostMcpToolsFrame(
                request_id=_required_str(msg, "request_id"),
                harness=_required_str(msg, "harness"),
                server=_required_str(msg, "server"),
                plugin=_optional_nullable_str(msg, "plugin"),
                source_id=_optional_nullable_str(msg, "source_id"),
            )
        case HostFrameKind.MCP_TOOLS_RESULT:
            return _decode_mcp_tools_result(msg)
        case HostFrameKind.IMPORT_LOCAL:
            return _decode_import_local(msg)
        case HostFrameKind.IMPORT_LOCAL_BY_ID:
            return _decode_import_local_by_id(msg)
        case HostFrameKind.IMPORT_LOCAL_SESSION:
            return _decode_import_local_session(msg)
        case HostFrameKind.IMPORT_LOCAL_SESSION_CHUNK:
            return _decode_import_local_session_chunk(msg)
        case HostFrameKind.IMPORT_LOCAL_DONE:
            return _decode_import_local_done(msg)
        case HostFrameKind.IMPORT_LOCAL_PROGRESS:
            return _decode_import_local_progress(msg)
        case HostFrameKind.IMPORT_LOCAL_CANCEL:
            return HostImportLocalCancelFrame(request_id=_required_str(msg, "request_id"))
        case HostFrameKind.IMPORT_LOCAL_PROGRESS_STOP:
            return HostImportLocalProgressStopFrame(request_id=_required_str(msg, "request_id"))
        case HostFrameKind.CHROME_PROFILE_SETUP_SETTINGS:
            profile_setup = msg.get("profile_setup")
            if not isinstance(profile_setup, dict):
                raise ValueError("'profile_setup' must be an object")
            return HostChromeProfileSetupSettingsFrame(profile_setup=profile_setup)
        case HostFrameKind.CHROME_PROFILE_SETUP:
            return HostChromeProfileSetupFrame(
                request_id=_required_str(msg, "request_id"),
                setup_id=_required_str(msg, "setup_id"),
                session_id=_required_str(msg, "session_id"),
                start_url=_optional_nullable_str(msg, "start_url"),
            )
        case HostFrameKind.CHROME_PROFILE_SETUP_RESULT:
            return HostChromeProfileSetupResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                setup_id=_optional_nullable_str(msg, "setup_id"),
                error=_optional_nullable_str(msg, "error"),
                close_when_done=_optional_bool(msg, "close_when_done"),
            )
        case HostFrameKind.CHROME_PROFILE_SETUP_CANCEL:
            return HostChromeProfileSetupCancelFrame(
                request_id=_required_str(msg, "request_id"),
                setup_id=_optional_nullable_str(msg, "setup_id"),
            )
        case HostFrameKind.CHROME_PROFILE_SETUP_CANCEL_RESULT:
            return HostChromeProfileSetupCancelResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                error=_optional_nullable_str(msg, "error"),
            )
        case HostFrameKind.CHROME_PROFILE_SETUP_COMPLETED:
            return HostChromeProfileSetupCompletedFrame(
                setup_id=_required_str(msg, "setup_id"),
                success=_required_bool(msg, "success"),
                reason=_optional_nullable_str(msg, "reason"),
                message=_optional_nullable_str(msg, "message"),
            )
        case HostFrameKind.CHROME_PROFILE_SETUP_STATUS:
            return HostChromeProfileSetupStatusFrame(request_id=_required_str(msg, "request_id"))
        case HostFrameKind.CHROME_PROFILE_SETUP_STATUS_RESULT:
            return HostChromeProfileSetupStatusResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                setup_id=_optional_nullable_str(msg, "setup_id"),
                state=_optional_nullable_str(msg, "state"),
                started_by_session=_optional_nullable_str(msg, "started_by_session"),
                message=_optional_nullable_str(msg, "message"),
                setup_completed_at=_optional_nullable_str(msg, "setup_completed_at"),
                error=_optional_nullable_str(msg, "error"),
                sign_in_available=_optional_bool(msg, "sign_in_available"),
            )
        case HostFrameKind.CHROME_PROFILE_RESET:
            return HostChromeProfileResetFrame(
                request_id=_required_str(msg, "request_id"),
                session_id=_required_str(msg, "session_id"),
            )
        case HostFrameKind.CHROME_PROFILE_RESET_RESULT:
            return HostChromeProfileResetResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                error=_optional_nullable_str(msg, "error"),
            )
        case HostFrameKind.CHROME_PROFILE_SETUP_CONFIG:
            return HostChromeProfileSetupConfigFrame(
                request_id=_required_str(msg, "request_id"),
                save=_optional_bool(msg, "save"),
                profile_setup=_optional_profile_setup(msg),
            )
        case HostFrameKind.CHROME_PROFILE_SETUP_CONFIG_RESULT:
            return HostChromeProfileSetupConfigResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                profile_setup=_optional_profile_setup(msg),
                error=_optional_nullable_str(msg, "error"),
                environment=_optional_profile_setup(msg, "environment"),
            )
        case HostFrameKind.CHROME_BROWSER_CONFIG:
            return HostChromeBrowserConfigFrame(
                request_id=_required_str(msg, "request_id"),
                save=_optional_bool(msg, "save"),
                enabled=_optional_bool(msg, "enabled"),
            )
        case HostFrameKind.CHROME_BROWSER_CONFIG_RESULT:
            return HostChromeBrowserConfigResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                enabled=_optional_bool(msg, "enabled"),
                saved=_optional_bool(msg, "saved"),
                requested_by_flag=_optional_bool(msg, "requested_by_flag"),
                external=_optional_bool(msg, "external"),
                error=_optional_nullable_str(msg, "error"),
            )
        case HostFrameKind.CHROME_COPY_SIGN_INS:
            return HostChromeCopySignInsFrame(
                request_id=_required_str(msg, "request_id"),
                session_id=_required_str(msg, "session_id"),
                preview=_optional_bool(msg, "preview"),
                domains=(
                    None if msg.get("domains") is None else _optional_str_list(msg, "domains")
                ),
                all_sites=_optional_bool(msg, "all_sites"),
            )
        case HostFrameKind.CHROME_COPY_SIGN_INS_RESULT:
            copied = _optional_nullable_int(msg, "copied")
            skipped = _optional_nullable_int(msg, "skipped")
            return HostChromeCopySignInsResultFrame(
                request_id=_required_str(msg, "request_id"),
                status=_required_str(msg, "status"),
                error=_optional_nullable_str(msg, "error"),
                reason=_optional_nullable_str(msg, "reason"),
                copied=copied if copied is not None else 0,
                domains=_reported_sites(msg, "domains"),
                domains_copied=_reported_sites(msg, "domains_copied"),
                domains_without_cookies=_reported_sites(msg, "domains_without_cookies"),
                domains_rejected=_reported_sites(msg, "domains_rejected"),
                skipped=skipped if skipped is not None else 0,
                source_profile=_optional_nullable_str(msg, "source_profile"),
                sites_total=_optional_nullable_int(msg, "sites_total"),
                sites_copied_total=_optional_nullable_int(msg, "sites_copied_total"),
            )
    raise ValueError(f"unhandled host frame kind: {kind.value!r}")  # pragma: no cover


def _decode_host_hello(msg: _JsonObject) -> HostHelloFrame:
    """Decode a host hello frame.

    :param msg: Decoded frame object.
    :returns: Typed host hello frame.
    """
    return HostHelloFrame(
        version=_required_str(msg, "version"),
        frame_protocol_version=_required_int(msg, "frame_protocol_version"),
        name=_required_str(msg, "name"),
        runners=_optional_str_list(msg, "runners"),
        configured_harnesses=_decode_configured_harnesses(msg),
        harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
        gateway_inference=optional_str_bool_map(msg, "gateway_inference"),
        interactive_shells=(
            _optional_str_list(msg, "interactive_shells")
            if msg.get("interactive_shells") is not None
            else None
        ),
        workspace_file_mentions=optional_str_bool_map(msg, "workspace_file_mentions"),
        telemetry_opt_out=bool(msg.get("telemetry_opt_out", False)),
        installation_id=_optional_nullable_str(msg, "installation_id"),
        capabilities=_optional_str_list(msg, "capabilities"),
        connection_id=_optional_nullable_str(msg, "connection_id"),
        workspace_socket=_optional_nullable_str(msg, "workspace_socket"),
        workspace_token_key=_optional_nullable_str(msg, "workspace_token_key"),
        recover_interrupted_sessions=_optional_bool(msg, "recover_interrupted_sessions"),
        # Diagnostic only: a malformed value must not refuse the host.
        process_age_ms=age if type(age := msg.get("process_age_ms")) is int else None,
    )


def _decode_harness_readiness(msg: _JsonObject) -> HostHarnessReadinessFrame:
    """Decode a live harness-readiness refresh frame."""
    raw = msg.get("configured_harnesses")
    if not isinstance(raw, dict):
        raise ValueError("harness readiness frame requires a configured_harnesses object")
    # Unknown states from a newer host drop per entry (that harness reads as not
    # ready) so the frame's other readiness, account and gateway updates still apply.
    configured_harnesses = _decode_configured_harnesses(msg)
    if configured_harnesses is None:
        raise ValueError("harness readiness frame requires a configured_harnesses object")
    if not configured_harnesses:
        raise ValueError("harness readiness frame requires a non-empty configured_harnesses map")
    return HostHarnessReadinessFrame(
        configured_harnesses=configured_harnesses,
        harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
        gateway_inference=optional_str_bool_map(msg, "gateway_inference"),
    )


DISK_STATUS_MAX_VOLUMES = 64
_DISK_STATUS_MAX_PATH_CHARS = 4096
_DISK_STATUS_MAX_BYTES = 2**63 - 1


def _decode_disk_status(msg: _JsonObject) -> HostDiskStatusFrame:
    """Decode a host.disk_status frame."""
    raw = msg.get("volumes")
    if not isinstance(raw, list) or len(raw) > DISK_STATUS_MAX_VOLUMES:
        raise ValueError(f"disk status frame requires at most {DISK_STATUS_MAX_VOLUMES} volumes")
    volumes = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError("disk status volume must be an object")
        volume = HostDiskVolume(
            path=_required_str(entry, "path").encode("utf-8", errors="replace").decode("utf-8"),
            free_bytes=_required_int(entry, "free_bytes"),
            total_bytes=_required_int(entry, "total_bytes"),
        )
        if (
            not 0 <= volume.free_bytes <= volume.total_bytes <= _DISK_STATUS_MAX_BYTES
            or volume.total_bytes <= 0
        ):
            raise ValueError(
                "disk status volume sizes must fit signed int64 with a positive total"
            )
        if len(volume.path) > _DISK_STATUS_MAX_PATH_CHARS:
            raise ValueError("disk status volume path is too long")
        volumes.append(volume)
    return HostDiskStatusFrame(volumes=volumes)


def _decode_launch_runner(msg: _JsonObject) -> HostLaunchRunnerFrame:
    """Decode a launch-runner frame.

    :param msg: Decoded frame object.
    :returns: Typed launch-runner frame.
    """
    inference_config = msg.get("inference_config")
    if inference_config is not None and not isinstance(inference_config, dict):
        raise ValueError("inference_config must be an object or null")
    return HostLaunchRunnerFrame(
        request_id=_required_str(msg, "request_id"),
        recovery=_optional_bool(msg, "recovery"),
        stop_evidence=_optional_bool(msg, "stop_evidence"),
        binding_token=_required_str(msg, "binding_token"),
        workspace=_required_str(msg, "workspace"),
        session_id=_optional_nullable_str(msg, "session_id"),
        harness=_optional_nullable_str(msg, "harness"),
        inference_config=inference_config,
        scheduled_run=parse_scheduled_run(msg.get("scheduled_run")),
        mcp_disabled_servers_active_harnesses=(
            _optional_str_list(msg, "mcp_disabled_servers_active_harnesses")
            if "mcp_disabled_servers_active_harnesses" in msg
            else None
        ),
        # Absent (an older server) is distinct from an empty list.
        superseded_runner_ids=(
            tuple(_optional_str_list(msg, "superseded_runner_ids"))
            if "superseded_runner_ids" in msg
            else None
        ),
        session_env_handoff_id=_optional_nullable_str(msg, "session_env_handoff_id"),
    )


def _decode_launch_runner_result(
    msg: _JsonObject,
) -> HostLaunchRunnerResultFrame:
    """Decode a launch-runner-result frame.

    :param msg: Decoded frame object.
    :returns: Typed launch-runner-result frame.
    """
    return HostLaunchRunnerResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        runner_id=_optional_nullable_str(msg, "runner_id"),
        error=_optional_nullable_str(msg, "error"),
        error_code=_optional_nullable_str(msg, "error_code"),
        workspace_recreated=_optional_bool(msg, "workspace_recreated"),
    )


def _decode_stop_runner(msg: _JsonObject) -> HostStopRunnerFrame:
    """Decode a stop-runner frame.

    :param msg: Decoded frame object.
    :returns: Typed stop-runner frame.
    """
    return HostStopRunnerFrame(
        request_id=_required_str(msg, "request_id"),
        runner_id=_required_str(msg, "runner_id"),
        stop_evidence=_optional_bool(msg, "stop_evidence"),
    )


def _decode_stop_runner_result(
    msg: _JsonObject,
) -> HostStopRunnerResultFrame:
    """Decode a stop-runner-result frame.

    :param msg: Decoded frame object.
    :returns: Typed stop-runner-result frame.
    """
    return HostStopRunnerResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        error=_optional_nullable_str(msg, "error"),
        exit_confirmed=(
            _required_bool(msg, "exit_confirmed") if "exit_confirmed" in msg else None
        ),
    )


def _decode_runner_exited(msg: _JsonObject) -> HostRunnerExitedFrame:
    """Decode a host.runner_exited report frame.

    :param msg: Decoded frame object.
    :returns: Typed host.runner_exited frame.
    """
    return HostRunnerExitedFrame(
        runner_id=_required_str(msg, "runner_id"),
        error=_required_str(msg, "error"),
        had_connected=(
            _required_bool(msg, "had_connected") if msg.get("had_connected") is not None else None
        ),
    )


def _decode_runner_status(msg: _JsonObject) -> HostRunnerStatusFrame:
    """Decode a host.runner_status request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.runner_status frame.
    """
    return HostRunnerStatusFrame(
        request_id=_required_str(msg, "request_id"),
        runner_id=_required_str(msg, "runner_id"),
    )


def _decode_runner_status_result(
    msg: _JsonObject,
) -> HostRunnerStatusResultFrame:
    """Decode a host.runner_status_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.runner_status_result frame.
    """
    return HostRunnerStatusResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
    )


def _decode_stat(msg: _JsonObject) -> HostStatFrame:
    """Decode a host.stat request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.stat frame.
    """
    return HostStatFrame(
        request_id=_required_str(msg, "request_id"),
        path=_required_str(msg, "path"),
    )


def _decode_stat_result(msg: _JsonObject) -> HostStatResultFrame:
    """Decode a host.stat_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.stat_result frame.
    """
    return HostStatResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        exists=_required_bool(msg, "exists"),
        type=_optional_nullable_str(msg, "type"),
        canonical_path=_optional_nullable_str(msg, "canonical_path"),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_list_dir(msg: _JsonObject) -> HostListDirFrame:
    """Decode a host.list_dir request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.list_dir frame.
    """
    limit_value = msg.get("limit", 20)
    if not isinstance(limit_value, int) or isinstance(limit_value, bool):
        raise ValueError("frame field must be an int: 'limit'")
    return HostListDirFrame(
        request_id=_required_str(msg, "request_id"),
        path=_required_str(msg, "path"),
        limit=limit_value,
        after=_optional_nullable_str(msg, "after"),
        before=_optional_nullable_str(msg, "before"),
    )


def _decode_list_dir_result(msg: _JsonObject) -> HostListDirResultFrame:
    """Decode a host.list_dir_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.list_dir_result frame.
    """
    raw_entries = msg.get("entries", [])
    if not isinstance(raw_entries, list):
        raise ValueError("frame field must be a list: 'entries'")
    entries: list[HostListDirEntry] = []
    for raw in raw_entries:
        if not isinstance(raw, dict):
            raise ValueError("each entry in 'entries' must be a JSON object")
        entries.append(_decode_list_dir_entry(raw))
    has_more = msg.get("has_more", False)
    if not isinstance(has_more, bool):
        raise ValueError("frame field must be a bool: 'has_more'")
    return HostListDirResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        entries=entries,
        has_more=has_more,
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_list_dir_entry(msg: _JsonObject) -> HostListDirEntry:
    """Decode a single entry in a host.list_dir_result.

    :param msg: Decoded entry object.
    :returns: Typed entry.
    :raises ValueError: When required fields are missing or
        wrong type.
    """
    bytes_val = msg.get("bytes")
    if bytes_val is not None and (not isinstance(bytes_val, int) or isinstance(bytes_val, bool)):
        raise ValueError("entry field must be int or null: 'bytes'")
    modified_at = msg.get("modified_at")
    if not isinstance(modified_at, int) or isinstance(modified_at, bool):
        raise ValueError("entry field must be an int: 'modified_at'")
    return HostListDirEntry(
        name=_required_str(msg, "name"),
        path=_required_str(msg, "path"),
        type=_required_str(msg, "type"),
        bytes=bytes_val,
        modified_at=modified_at,
    )


def _decode_create_worktree(msg: _JsonObject) -> HostCreateWorktreeFrame:
    """Decode a host.create_worktree request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.create_worktree frame.
    """
    # ``existing_branch`` is absent on frames from older servers — treat
    # missing (or non-bool) as False so old-server/new-host stays compatible.
    existing_branch = msg.get("existing_branch")
    return HostCreateWorktreeFrame(
        request_id=_required_str(msg, "request_id"),
        repo_path=_required_str(msg, "repo_path"),
        branch_name=_required_str(msg, "branch_name"),
        base_branch=_optional_nullable_str(msg, "base_branch"),
        existing_branch=existing_branch is True,
        timeout_s=_optional_positive_float(msg, "timeout_s"),
    )


def _decode_create_worktree_result(
    msg: _JsonObject,
) -> HostCreateWorktreeResultFrame:
    """Decode a host.create_worktree_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.create_worktree_result frame.
    """
    return HostCreateWorktreeResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        worktree_path=_optional_nullable_str(msg, "worktree_path"),
        branch=_optional_nullable_str(msg, "branch"),
        error=_optional_nullable_str(msg, "error"),
        workspace=_optional_nullable_str(msg, "workspace"),
    )


def _decode_remove_worktree(msg: _JsonObject) -> HostRemoveWorktreeFrame:
    """Decode a host.remove_worktree request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.remove_worktree frame.
    """
    delete_branch = msg.get("delete_branch", False)
    if not isinstance(delete_branch, bool):
        raise ValueError("frame field must be a bool: 'delete_branch'")
    return HostRemoveWorktreeFrame(
        request_id=_required_str(msg, "request_id"),
        worktree_path=_required_str(msg, "worktree_path"),
        branch=_optional_nullable_str(msg, "branch"),
        delete_branch=delete_branch,
    )


def _decode_remove_worktree_result(
    msg: _JsonObject,
) -> HostRemoveWorktreeResultFrame:
    """Decode a host.remove_worktree_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.remove_worktree_result frame.
    """
    return HostRemoveWorktreeResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_list_worktrees(msg: _JsonObject) -> HostListWorktreesFrame:
    """Decode a host.list_worktrees request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.list_worktrees frame.
    """
    return HostListWorktreesFrame(
        request_id=_required_str(msg, "request_id"),
        repo_path=_required_str(msg, "repo_path"),
        for_cleanup=msg.get("for_cleanup") is True,
    )


def _decode_list_worktrees_result(
    msg: _JsonObject,
) -> HostListWorktreesResultFrame:
    """Decode a host.list_worktrees_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.list_worktrees_result frame.
    """
    raw = msg.get("worktrees")
    if raw is not None:
        if not isinstance(raw, list):
            raise ValueError("frame field must be a list or null: 'worktrees'")
        for entry in raw:
            if not isinstance(entry, dict):
                raise ValueError("each entry in 'worktrees' must be a JSON object")
    return HostListWorktreesResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        worktrees=raw,
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_create_dir(msg: _JsonObject) -> HostCreateDirFrame:
    """Decode a host.create_dir request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.create_dir frame.
    """
    return HostCreateDirFrame(
        request_id=_required_str(msg, "request_id"),
        path=_required_str(msg, "path"),
    )


def _decode_create_dir_result(msg: _JsonObject) -> HostCreateDirResultFrame:
    """Decode a host.create_dir_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.create_dir_result frame.
    """
    return HostCreateDirResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        path=_optional_nullable_str(msg, "path"),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_clone_repository(msg: _JsonObject) -> HostCloneRepositoryFrame:
    """Decode a host.clone_repository request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.clone_repository frame.
    """
    return HostCloneRepositoryFrame(
        request_id=_required_str(msg, "request_id"),
        url=_required_str(msg, "url"),
        path=_required_str(msg, "path"),
        branch=_optional_nullable_str(msg, "branch"),
    )


def _decode_clone_repository_result(msg: _JsonObject) -> HostCloneRepositoryResultFrame:
    """Decode a host.clone_repository_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.clone_repository_result frame.
    """
    return HostCloneRepositoryResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        path=_optional_nullable_str(msg, "path"),
        error=_optional_nullable_str(msg, "error"),
        error_code=_optional_nullable_str(msg, "error_code"),
    )


def _decode_install_harness(msg: _JsonObject) -> HostInstallHarnessFrame:
    """Decode a host.install_harness request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.install_harness frame.
    """
    return HostInstallHarnessFrame(
        request_id=_required_str(msg, "request_id"),
        harness=_required_str(msg, "harness"),
    )


def _decode_install_harness_result(msg: _JsonObject) -> HostInstallHarnessResultFrame:
    """Decode a host.install_harness_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.install_harness_result frame.
    """
    return HostInstallHarnessResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        configured_harnesses=_decode_configured_harnesses(msg),
        harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
        version=_optional_nullable_str(msg, "version"),
        gateway_inference=optional_str_bool_map(msg, "gateway_inference"),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_harness_report_result(msg: _JsonObject) -> HostHarnessReportResultFrame:
    """Decode a host.harness_report_result frame."""
    harnesses = msg.get("harnesses")
    return HostHarnessReportResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        harnesses=(
            [dict(row) for row in harnesses if isinstance(row, dict)]
            if isinstance(harnesses, list)
            else None
        ),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_update_harness_result(msg: _JsonObject) -> HostUpdateHarnessResultFrame:
    """Decode a host.update_harness_result frame."""
    running = msg.get("running_sessions")
    return HostUpdateHarnessResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        version_before=_optional_nullable_str(msg, "version_before"),
        version_after=_optional_nullable_str(msg, "version_after"),
        running_sessions=running if isinstance(running, int) else None,
        configured_harnesses=_decode_configured_harnesses(msg),
        harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
        gateway_inference=optional_str_bool_map(msg, "gateway_inference"),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_refresh_harnesses_result(msg: _JsonObject) -> HostRefreshHarnessesResultFrame:
    """Decode a host.refresh_harnesses_result frame."""
    return HostRefreshHarnessesResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        configured_harnesses=_decode_configured_harnesses(msg),
        harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
        gateway_inference=optional_str_bool_map(msg, "gateway_inference"),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_store_secret(msg: _JsonObject) -> HostStoreSecretFrame:
    """Decode a host.store_secret request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.store_secret frame.
    """
    return HostStoreSecretFrame(
        request_id=_required_str(msg, "request_id"),
        harness=_required_str(msg, "harness"),
        kind=_required_str(msg, "kind_"),
        secret_value=_optional_nullable_str(msg, "secret_value"),
        base_url=_optional_nullable_str(msg, "base_url"),
        default_model=_optional_nullable_str(msg, "default_model"),
        wire_api=_optional_nullable_str(msg, "wire_api"),
        env_var=_optional_nullable_str(msg, "env_var"),
    )


def _decode_store_secret_result(msg: _JsonObject) -> HostStoreSecretResultFrame:
    """Decode a host.store_secret_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.store_secret_result frame.
    """
    return HostStoreSecretResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        configured_harnesses=_decode_configured_harnesses(msg),
        harness_accounts=normalize_harness_accounts(msg.get("harness_accounts")),
        gateway_inference=optional_str_bool_map(msg, "gateway_inference"),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_detect_credentials_result(msg: _JsonObject) -> HostDetectCredentialsResultFrame:
    """Decode a host.detect_credentials_result frame.

    Coerces each credential entry to a ``{family, source, env_var}`` dict of
    strings (env_var nullable), ignoring malformed entries — a spoofed/garbled
    payload can never inject a non-string field the UI would trust.

    :param msg: Decoded frame object.
    :returns: Typed host.detect_credentials_result frame.
    """
    raw = msg.get("credentials")
    creds: list[dict[str, str | None]] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            family = item.get("family")
            source = item.get("source")
            env_var = item.get("env_var")
            if not isinstance(family, str) or not isinstance(source, str):
                continue
            creds.append(
                {
                    "family": family,
                    "source": source,
                    "env_var": env_var if isinstance(env_var, str) else None,
                }
            )
    return HostDetectCredentialsResultFrame(
        request_id=_required_str(msg, "request_id"),
        credentials=creds,
    )


def _decode_fs_request(msg: _JsonObject) -> HostFsRequestFrame:
    """Decode a host.fs_request request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.fs_request frame.
    """
    params = msg.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("frame field must be a JSON object: 'params'")
    return HostFsRequestFrame(
        request_id=_required_str(msg, "request_id"),
        op=_required_str(msg, "op"),
        workspace=_required_str(msg, "workspace"),
        session_id=_required_str(msg, "session_id"),
        params=params,
    )


def _decode_fs_write_request(msg: _JsonObject) -> HostFsWriteFrame:
    """Decode a host.fs_write_request frame.

    :param msg: Decoded frame object.
    :returns: Typed host.fs_write_request frame.
    """
    params = msg.get("params", {})
    if not isinstance(params, dict):
        raise ValueError("frame field must be a JSON object: 'params'")
    return HostFsWriteFrame(
        request_id=_required_str(msg, "request_id"),
        op=_required_str(msg, "op"),
        workspace=_required_str(msg, "workspace"),
        session_id=_required_str(msg, "session_id"),
        params=params,
    )


def _decode_fs_result(msg: _JsonObject) -> HostFsResultFrame:
    """Decode a host.fs_result frame.

    :param msg: Decoded frame object.
    :returns: Typed host.fs_result frame.
    """
    payload = msg.get("payload")
    if payload is not None and not isinstance(payload, dict):
        raise ValueError("frame field must be a JSON object or null: 'payload'")
    error_status = msg.get("error_status")
    if error_status is not None and (
        not isinstance(error_status, int) or isinstance(error_status, bool)
    ):
        raise ValueError("frame field must be an int or null: 'error_status'")
    return HostFsResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        payload=payload,
        error_status=error_status,
        error_code=_optional_nullable_str(msg, "error_code"),
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_model_options(msg: _JsonObject) -> HostModelOptionsFrame:
    """Decode a host.model_options request frame."""
    return HostModelOptionsFrame(
        request_id=_required_str(msg, "request_id"),
        harness=_required_str(msg, "harness"),
    )


def _decode_model_options_result(msg: _JsonObject) -> HostModelOptionsResultFrame:
    """Decode a host.model_options_result frame."""
    models = msg.get("models", [])
    if not isinstance(models, list) or not all(isinstance(model, dict) for model in models):
        raise ValueError("frame field must be a list of JSON objects: 'models'")
    # Absent from hosts older than the routable-catalog field; the picker rows
    # alone remain a valid answer.
    routable = msg.get("routable_models", [])
    if not isinstance(routable, list) or not all(isinstance(model, str) for model in routable):
        raise ValueError("frame field must be a list of strings: 'routable_models'")
    return HostModelOptionsResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        models=models,
        error=_optional_nullable_str(msg, "error"),
        routable_models=routable,
    )


def _decode_skills_result(msg: _JsonObject) -> HostSkillsResultFrame:
    """Decode skill summaries, rejecting malformed catalogs instead of returning empty."""
    raw_skills = msg.get("skills", [])
    if not isinstance(raw_skills, list):
        raise ValueError("frame field must be a list of skill summaries: 'skills'")
    skills: list[dict[str, str]] = []
    for skill in raw_skills:
        if not isinstance(skill, dict):
            raise ValueError("frame field must be a list of skill summaries: 'skills'")
        summary = {
            "name": _required_str(skill, "name"),
            "description": _required_str(skill, "description"),
        }
        # Absent from older hosts; the menu falls back to ``name``.
        display_name = _optional_nullable_str(skill, "display_name")
        if display_name is not None:
            summary["display_name"] = display_name
        skills.append(summary)
    return HostSkillsResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        skills=skills,
        error=_optional_nullable_str(msg, "error"),
        error_code=_optional_nullable_str(msg, "error_code"),
        session_id=_optional_nullable_str(msg, "session_id"),
        agent_id=_optional_nullable_str(msg, "agent_id"),
        # Absent from older hosts, which never reported partial catalogs.
        warnings=_optional_str_list(msg, "warnings"),
    )


_MCP_SERVER_FIELDS = ("name", "harness", "transport", "scope")
_MCP_SERVER_OPTIONAL_FIELDS = ("plugin", "url_host", "source_id", "managed", "enabled", "locked")
#: Account states a host may report. Anything else is dropped rather than rejected, so a
#: newer host reporting a state this build does not know degrades to "no state reported".
MCP_AUTH_STATUSES = ("connected", "sign_in_required")


def mcp_account_fields(auth_status: object, sign_in_url: object) -> dict[str, str]:
    """Validate one server's reported account state, the only account data hosts send.

    Shared by the reporting host and the decoding server, so the rule lives in one place.

    :param auth_status: Reported state; only :data:`MCP_AUTH_STATUSES` survive.
    :param sign_in_url: Reported sign-in page; kept only while sign-in is due and only
        when it is an absolute ``http(s)`` URL a browser can open.
    :returns: The fields to publish, empty when nothing valid was reported.
    """
    if auth_status not in MCP_AUTH_STATUSES:
        return {}
    fields = {"auth_status": str(auth_status)}
    if auth_status == "sign_in_required" and isinstance(sign_in_url, str):
        if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in sign_in_url):
            return fields
        try:
            parts = urlsplit(sign_in_url)
        except ValueError:
            return fields
        # Credentials in the URL would be published to the browser and sit in the
        # DOM, so a page that carries them is not worth opening.
        if (
            parts.scheme in ("http", "https")
            and parts.hostname
            and not parts.username
            and not parts.password
        ):
            fields["sign_in_url"] = sign_in_url
    return fields


def _decode_mcp_servers_result(msg: _JsonObject) -> HostMcpServersResultFrame:
    """Decode MCP summaries, keeping only the allow-listed metadata fields."""
    raw_servers = msg.get("mcp_servers", [])
    if not isinstance(raw_servers, list):
        raise ValueError("frame field must be a list of MCP server summaries: 'mcp_servers'")
    servers: list[dict[str, str]] = []
    for server in raw_servers:
        if not isinstance(server, dict):
            raise ValueError("frame field must be a list of MCP server summaries: 'mcp_servers'")
        summary = {key: _required_str(server, key) for key in _MCP_SERVER_FIELDS}
        for key in _MCP_SERVER_OPTIONAL_FIELDS:
            value = _optional_nullable_str(server, key)
            if value is not None:
                summary[key] = value
        summary.update(mcp_account_fields(server.get("auth_status"), server.get("sign_in_url")))
        servers.append(summary)
    return HostMcpServersResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        mcp_servers=servers,
        error=_optional_nullable_str(msg, "error"),
    )


_PLUGIN_FIELDS = (
    "id",
    "skill_entries",
    "mcp_entries",
    "harness",
    "name",
    "marketplace",
    "version",
    "description",
    "enabled",
    "skills",
    "mcp_servers",
    "has_hooks",
    "has_commands",
)


def _decode_plugins_result(msg: _JsonObject) -> HostPluginsResultFrame:
    """Drop unknown fields; malformed data reaches route validation as a failed reply."""
    raw = msg.get("plugins")
    plugins = None
    if isinstance(raw, list) and all(isinstance(item, dict) for item in raw):
        plugins = [{key: item[key] for key in _PLUGIN_FIELDS if key in item} for item in raw]
        for plugin in plugins:
            for field_name in ("skill_entries", "mcp_entries"):
                entries = plugin.get(field_name)
                if isinstance(entries, list):
                    plugin[field_name] = [
                        {key: entry[key] for key in ("id", "name") if key in entry}
                        if isinstance(entry, dict)
                        else entry
                        for entry in entries
                    ]
    return HostPluginsResultFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        plugins=plugins,
        error=_optional_nullable_str(msg, "error"),
    )


def _decode_skill_content_result(msg: _JsonObject) -> HostSkillContentResultFrame:
    request_id = _required_str(msg, "request_id")
    try:
        raw = msg.get("skill")
        skill: dict[str, str | bool] | None = None
        if raw is not None:
            if not isinstance(raw, dict):
                raise ValueError("invalid skill")
            skill = {key: _required_str(raw, key) for key in ("name", "description", "content")}
            skill["truncated"] = _required_bool(raw, "truncated")
        return HostSkillContentResultFrame(
            request_id=request_id,
            status=_required_str(msg, "status"),
            skill=skill,
            error=_optional_nullable_str(msg, "error"),
        )
    except ValueError:
        return HostSkillContentResultFrame(
            request_id=request_id,
            status="failed",
            error="malformed skill content reply",
        )


def _decode_mcp_tools_result(msg: _JsonObject) -> HostMcpToolsResultFrame:
    request_id = _required_str(msg, "request_id")
    try:
        raw = msg.get("tools")
        if not isinstance(raw, list) or len(raw) > 500:
            raise ValueError("invalid tool list")
        tools: list[dict[str, str | None]] = []
        for tool in raw:
            if not isinstance(tool, dict):
                raise ValueError("invalid tool")
            tools.append(
                {
                    "name": _required_str(tool, "name"),
                    "description": _optional_nullable_str(tool, "description"),
                }
            )
        return HostMcpToolsResultFrame(
            request_id=request_id,
            status=_required_str(msg, "status"),
            tools=tools,
            connection=_required_str(msg, "connection"),
            truncated=_required_bool(msg, "truncated"),
            error=_optional_nullable_str(msg, "error"),
        )
    except ValueError:
        return HostMcpToolsResultFrame(
            request_id=request_id, status="failed", error="malformed MCP tools reply"
        )


def _decode_import_local(msg: _JsonObject) -> HostImportLocalFrame:
    """Decode a host.import_local frame."""
    raw_skip = msg.get("skip_external_session_ids")
    # Optional and advisory: a malformed list just means "skip nothing".
    skip = (
        [sid for sid in raw_skip if isinstance(sid, str) and sid][:MAX_IMPORT_SKIP_IDS]
        if isinstance(raw_skip, list)
        else []
    )
    return HostImportLocalFrame(
        request_id=_required_str(msg, "request_id"),
        source=_required_str(msg, "source"),
        limit=_required_int(msg, "limit"),
        allow_session_chunks=(
            _required_bool(msg, "allow_session_chunks") if "allow_session_chunks" in msg else False
        ),
        progress=_required_bool(msg, "progress") if "progress" in msg else False,
        skip_external_session_ids=skip,
    )


def _decode_import_local_by_id(msg: _JsonObject) -> HostImportLocalByIdFrame:
    """Decode a host.import_local_by_id frame."""
    return HostImportLocalByIdFrame(
        request_id=_required_str(msg, "request_id"),
        source=_required_str(msg, "source"),
        session_id=_required_str(msg, "session_id"),
        allow_session_chunks=(
            _required_bool(msg, "allow_session_chunks") if "allow_session_chunks" in msg else False
        ),
        progress=_required_bool(msg, "progress") if "progress" in msg else False,
    )


def _decode_import_local_progress(msg: _JsonObject) -> HostImportLocalProgressFrame:
    """Decode a host.import_local_progress frame."""
    total = msg.get("total")
    return HostImportLocalProgressFrame(
        request_id=_required_str(msg, "request_id"),
        done=_required_int(msg, "done"),
        total=total
        if isinstance(total, int) and not isinstance(total, bool) and total >= 0
        else None,
        skipped=_optional_count(msg, "skipped"),
    )


def _decode_imported_local_session(raw: object) -> HostImportedLocalSession:
    """Decode one normalized session object into a HostImportedLocalSession."""
    if not isinstance(raw, dict):
        raise ValueError("'session' must be a JSON object")
    items = raw.get("items", [])
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise ValueError("session 'items' must be a list of JSON objects")
    workspace = raw.get("workspace")
    if workspace is not None and not isinstance(workspace, str):
        raise ValueError("session 'workspace' must be a string or null")
    title = raw.get("title")
    if title is not None and not isinstance(title, str):
        raise ValueError("session 'title' must be a string or null")
    source = raw.get("source", "")
    if not isinstance(source, str):
        raise ValueError("session 'source' must be a string")
    return HostImportedLocalSession(
        external_session_id=_required_str(raw, "external_session_id"),
        workspace=workspace,
        items=items,
        title=title,
        source=source,
        archived=_required_bool(raw, "archived") if "archived" in raw else False,
    )


def _decode_import_local_session(msg: _JsonObject) -> HostImportLocalSessionFrame:
    """Decode a host.import_local_session frame (one streamed session)."""
    return HostImportLocalSessionFrame(
        request_id=_required_str(msg, "request_id"),
        total=_required_int(msg, "total"),
        session=_decode_imported_local_session(msg.get("session")),
    )


def _decode_import_local_session_chunk(msg: _JsonObject) -> HostImportLocalSessionChunkFrame:
    """Decode a host.import_local_session_chunk frame (one session slice)."""
    return HostImportLocalSessionChunkFrame(
        request_id=_required_str(msg, "request_id"),
        total=_required_int(msg, "total"),
        seq=_required_int(msg, "seq"),
        last=_required_bool(msg, "last"),
        data=_required_str(msg, "data"),
    )


def _decode_import_local_done(msg: _JsonObject) -> HostImportLocalDoneFrame:
    """Decode a host.import_local_done frame."""
    raw_failures = msg.get("failures")
    failures = (
        [entry for entry in raw_failures if isinstance(entry, dict)]
        if isinstance(raw_failures, list)
        else []
    )
    return HostImportLocalDoneFrame(
        request_id=_required_str(msg, "request_id"),
        status=_required_str(msg, "status"),
        error=_optional_nullable_str(msg, "error"),
        # Absent on older hosts; default to 0 so decode stays backward-compatible.
        failed=raw_failed if isinstance(raw_failed := msg.get("failed"), int) else 0,
        failures=failures,
        import_code=_optional_nullable_str(msg, "import_code"),
        skipped=_optional_count(msg, "skipped"),
    )


# ── Field validators ─────────────────────────────────────


def _required_str(msg: _JsonObject, key: str) -> str:
    """Return a required string field.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"version"``.
    :returns: The string value.
    :raises ValueError: If the field is missing or not a string.
    """
    val = msg.get(key)
    if not isinstance(val, str):
        raise ValueError(f"frame missing required string field: {key!r}")
    return val


def _required_int(msg: _JsonObject, key: str) -> int:
    """Return a required integer field.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"frame_protocol_version"``.
    :returns: The integer value.
    :raises ValueError: If the field is missing or not an integer.
    """
    val = msg.get(key)
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError(f"frame missing required int field: {key!r}")
    return val


def _optional_nullable_int(msg: _JsonObject, key: str) -> int | None:
    """Return an optional nullable integer field."""
    val = msg.get(key)
    if val is None:
        return None
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError(f"frame field must be an int or null: {key!r}")
    return val


def _optional_count(msg: _JsonObject, key: str) -> int:
    """A non-negative count that older peers omit; malformed values read as 0."""
    value = msg.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _required_bool(msg: _JsonObject, key: str) -> bool:
    """Return a required boolean field.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"exists"``.
    :returns: The boolean value.
    :raises ValueError: If the field is missing or not a bool.
    """
    val = msg.get(key)
    if not isinstance(val, bool):
        raise ValueError(f"frame missing required bool field: {key!r}")
    return val


def _optional_bool(msg: _JsonObject, key: str) -> bool:
    """Extract an optional boolean field, ``False`` when absent or null.

    :param msg: Decoded frame object.
    :param key: Field name.
    :returns: The boolean value, or ``False`` for an older peer that omits it.
    :raises ValueError: If the field is present and not a bool.
    """
    val = msg.get(key)
    if val is None:
        return False
    if not isinstance(val, bool):
        raise ValueError(f"frame field must be a bool: {key!r}")
    return val


def _optional_profile_setup(msg: _JsonObject, key: str = "profile_setup") -> _JsonObject | None:
    """Extract an optional profile setup object, ``profile_setup`` by default.

    :raises ValueError: If the field is present and not an object.
    """
    value = msg.get(key)
    if value is not None and not isinstance(value, dict):
        raise ValueError(f"{key!r} must be an object")
    return value


def _reported_sites(msg: _JsonObject, key: str) -> list[str]:
    """A copy result's site list, cut to :data:`MAX_REPORTED_COPY_SITES` before it's checked.

    The receiver's own bound: what follows (validation, copies, the route's JSON) stays small
    whatever a host sends.
    """
    val = msg.get(key, [])
    if isinstance(val, list):
        val = val[:MAX_REPORTED_COPY_SITES]
    return _optional_str_list({key: val}, key)


def _optional_str_list(msg: _JsonObject, key: str) -> list[str]:
    """Return an optional list of strings.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"runners"``.
    :returns: A list of strings, empty when absent.
    :raises ValueError: If the field is not a string list.
    """
    val = msg.get(key, [])
    if not isinstance(val, list) or not all(isinstance(item, str) for item in val):
        raise ValueError(f"frame field must be a list of strings: {key!r}")
    return list(val)


def _optional_str_availability_map(
    msg: _JsonObject, key: str
) -> dict[str, HarnessAvailability] | None:
    """Return an optional string→availability mapping field.

    Tolerant by design: absent, null, or non-mapping values all decode
    to ``None`` ("unknown") rather than raising, so an older or newer
    peer's hello never breaks the tunnel handshake. Entries with a
    non-string key or unsupported readiness value are dropped for the same reason.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"configured_harnesses"``.
    :returns: The mapping, e.g. ``{"claude-sdk": True, "codex": "needs-auth"}``, or ``None``
        when absent / null / not a JSON object.
    """
    val = msg.get(key)
    if not isinstance(val, dict):
        return None
    return {k: v for k, v in val.items() if isinstance(k, str) and is_harness_availability(v)}


def _decode_configured_harnesses(msg: _JsonObject) -> dict[str, HarnessAvailability] | None:
    """Decode ``configured_harnesses``, restoring states sent in compatible form.

    :param msg: Decoded frame object.
    :returns: The readiness map, or ``None`` when absent or malformed.
    """
    configured_harnesses = _optional_str_availability_map(msg, "configured_harnesses")
    unresponsive = msg.get(_CLI_UNRESPONSIVE_HARNESSES_KEY)
    if configured_harnesses is None or not isinstance(unresponsive, list):
        return configured_harnesses
    for harness in unresponsive:
        if isinstance(harness, str) and harness in configured_harnesses:
            configured_harnesses[harness] = HARNESS_CLI_UNRESPONSIVE
    return configured_harnesses


def optional_str_bool_map(msg: _JsonObject, key: str) -> dict[str, bool] | None:
    """Return an optional string→bool mapping field.

    Tolerant like :func:`_optional_str_availability_map`: absent, null, or
    non-mapping values decode to ``None`` ("unknown"), and entries whose key
    isn't a string or whose value isn't a bool are dropped, so a garbled or
    newer peer's payload never breaks the tunnel.

    Public because the install / credential HTTP routes read the same field
    straight off an RPC reply body rather than a decoded frame, and a host that
    answers with a non-mapping must not 500 them either.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"gateway_inference"``.
    :returns: The mapping, e.g. ``{"claude-native": True}``, or ``None`` when
        absent / null / not a JSON object.
    """
    val = msg.get(key)
    if not isinstance(val, dict):
        return None
    return {k: v for k, v in val.items() if isinstance(k, str) and isinstance(v, bool)}


def _optional_pull_request_vouch(msg: _JsonObject, key: str) -> PullRequestVouch | None:
    """Return a workspace call's vouch, typed strictly: it decides which PRs ``gh`` reads.

    :param msg: Decoded frame object.
    :param key: Field name, ``"vouch"``.
    :returns: The vouch, or ``None`` when absent or null. Unknown keys are ignored.
    :raises ValueError: If it isn't an object, ``server_tracked`` isn't a boolean, or
        ``default_pr_url`` isn't a string or null.
    """
    val = msg.get(key)
    if val is None:
        return None
    if not isinstance(val, dict):
        raise ValueError(f"frame field must be an object or null: {key!r}")
    server_tracked = val.get("server_tracked", False)
    if not isinstance(server_tracked, bool):
        raise ValueError("frame field must be a boolean: 'vouch.server_tracked'")
    default_pr_url = val.get("default_pr_url")
    if default_pr_url is not None and not isinstance(default_pr_url, str):
        raise ValueError("frame field must be a string or null: 'vouch.default_pr_url'")
    return PullRequestVouch(server_tracked=server_tracked, default_pr_url=default_pr_url or None)


def _optional_nullable_str(msg: _JsonObject, key: str) -> str | None:
    """Return an optional nullable string field.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"error"``.
    :returns: The string value, or ``None`` when absent or null.
    :raises ValueError: If the field is present and not a string or
        null.
    """
    val = msg.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"frame field must be a string or null: {key!r}")
    return val


def _optional_positive_float(msg: _JsonObject, key: str) -> float | None:
    """Return an optional positive number field as a float.

    :param msg: Decoded frame object.
    :param key: Field name, e.g. ``"timeout_s"``.
    :returns: The value as a float, or ``None`` when absent or null.
    :raises ValueError: If the field is present but not a positive,
        finite number.
    """
    val = msg.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"frame field must be a number: {key!r}")
    try:
        number = float(val)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"frame field must be positive and finite: {key!r}")
    return number
