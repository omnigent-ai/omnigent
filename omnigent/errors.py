"""Centralized error handling for the omnigent server.

All user-facing errors should be raised as OmnigentError with an
appropriate error code. The FastAPI exception handler (registered in
server/app.py) catches these and returns a JSON response with the
correct HTTP status code.

Existing HTTPException usage continues to work — FastAPI handles both.
New code should prefer OmnigentError for consistency.
"""

from __future__ import annotations

import errno
import functools
import inspect
from collections.abc import Callable, Mapping
from enum import Enum
from typing import Any, Literal, LiteralString, ParamSpec, TypeVar, cast

from omnigent.util.uuid import normalize_uuid

_P = ParamSpec("_P")
_T = TypeVar("_T")


class HarnessTransportClosedError(RuntimeError):
    """A native harness channel ended; replay requires explicit safety evidence."""

    def __init__(self, message: str, *, replay_safe: bool = False) -> None:
        super().__init__(message)
        self.replay_safe = replay_safe


class ErrorCategory(str, Enum):
    """Fault attribution for an error: who must change something to prevent it.

    Orthogonal to the HTTP-status / retryable axis. Emitted on error logs as a
    queryable ``error_category`` so failures can be split by owner for
    fault-share, alerting, and remediation.

    :cvar USER: The human's input, choice, or action, including a malformed
        request from their client. Declined an elicitation, a bad path, a stale
        id, deleted their own workspace, a prompt too large, a schema-invalid
        request body. Working as designed; no software fix.
    :cvar HOST: The host daemon (the machine-side process that spawns runners and
        owns workspace/harness state): its tunnel dropped, a frame handler
        crashed, a readiness probe failed.
    :cvar RUNNER: The runner process (which runs the harness and executes turns):
        it crashed, exited nonzero, failed to launch, or its tunnel went silent.
        Distinct from CONFIG, which is "a runner was never provisioned"; RUNNER
        is "a runner existed and failed".
    :cvar CONFIG: Deployment, credentials, or install is wrong or incomplete: no
        runner deployed, harness not configured, a bad provider key.
    :cvar SERVER: Our bug or internal/infra failure, at a site that knows the
        fault is ours. A confirmed server fault.
    :cvar UPSTREAM: A provider or dependency failed: LLM 429/5xx, a provider
        timeout.
    :cvar UNKNOWN: Not attributable where observed, with no rule written yet.
        Legal ONLY where no error code exists (the catch-all handler, an uncoded
        frame failure); never for a named :class:`ErrorCode`. A measured
        burn-down bucket, not a resting place.
    """

    USER = "user"
    HOST = "host"
    RUNNER = "runner"
    CONFIG = "config"
    SERVER = "server"
    UPSTREAM = "upstream"
    UNKNOWN = "unknown"


class ErrorImpact(str, Enum):
    """Whether an error actually halted progress on the session/task.

    Orthogonal to :class:`ErrorCategory`. ``category`` answers "whose fault";
    ``impact`` answers "did the unit of work actually stop". A server-owned
    ``wrong_replica`` or a recovered retry is not blocking despite looking
    alarming, so the two axes must be read together.

    :cvar BLOCKING: Halted the current turn/task, or left the session unable to
        proceed without intervention. The lost-progress signal for SLOs.
    :cvar TRANSIENT: Interrupted but self-recovering (a retry, a reconnect wait,
        a re-address). Progress is delayed, not lost, unless it later escalates
        to BLOCKING at the turn's terminal boundary.
    :cvar BENIGN: Surfaced or rejected without threatening progress (a bad
        request the session shrugs off, a single denied action, informational).
    :cvar UNKNOWN: Could not be determined. Used when an arbitrary logged
        exception has no code to read impact from; never for a named
        :class:`ErrorCode`. The turn's terminal outcome stays authoritative.
    """

    BLOCKING = "blocking"
    TRANSIENT = "transient"
    BENIGN = "benign"
    UNKNOWN = "unknown"


class ErrorPhase(str, Enum):
    """Where in the session/turn lifecycle an error happened.

    The third axis, orthogonal to category (who) and impact (did it block): it
    localizes the failure so "a blocking config error in HARNESS_SETUP" points at
    a different fix than "a blocking upstream error in TURN". Members are declared
    in lifecycle order; :func:`is_before_harness_start` splits them at the boundary
    the operator usually cares about.

    :cvar REQUEST: Request receipt, schema validation, auth (before any session
        work): 422, invalid_input, unauthorized, forbidden.
    :cvar ROUTING: Replica / runner routing (wrong_replica).
    :cvar RUNNER_LAUNCH: The host is launching or connecting the runner process
        (runner_unavailable, runner_capability_mismatch, launch failed).
    :cvar HARNESS_SETUP: Harness preconditions on the runner before the process
        starts (harness_not_configured, workspace_missing). Still before start.
    :cvar HARNESS_STARTUP: The harness process is spawning / handshaking /
        initializing. The start itself.
    :cvar TURN: A turn is running after the harness is up (LLM calls, tool
        dispatch, elicitations, harness_protocol_violation). After start.
    :cvar TEARDOWN: Session/turn finalization, persistence, cleanup.
    :cvar UNKNOWN: Not localized (e.g. a generic internal error with no active
        phase scope).
    """

    REQUEST = "request"
    ROUTING = "routing"
    RUNNER_LAUNCH = "runner_launch"
    HARNESS_SETUP = "harness_setup"
    HARNESS_STARTUP = "harness_startup"
    TURN = "turn"
    TEARDOWN = "teardown"
    UNKNOWN = "unknown"


# Lifecycle order used only for the before/after-harness-start split.
_PHASE_ORDER = (
    ErrorPhase.REQUEST,
    ErrorPhase.ROUTING,
    ErrorPhase.RUNNER_LAUNCH,
    ErrorPhase.HARNESS_SETUP,
    ErrorPhase.HARNESS_STARTUP,
    ErrorPhase.TURN,
    ErrorPhase.TEARDOWN,
)


def is_before_harness_start(phase: ErrorPhase) -> bool:
    """Whether *phase* precedes the harness process starting.

    The boundary is :attr:`ErrorPhase.HARNESS_STARTUP` (the start itself is not
    "before"). ``UNKNOWN`` returns ``False`` (we cannot claim it failed before
    start).

    :param phase: The lifecycle phase.
    :returns: ``True`` for REQUEST..HARNESS_SETUP, ``False`` otherwise.
    """
    if phase not in _PHASE_ORDER:
        return False
    return _PHASE_ORDER.index(phase) < _PHASE_ORDER.index(ErrorPhase.HARNESS_STARTUP)


class ErrorCode:
    """
    Error codes and their HTTP status mappings.

    Add new codes here as needed. The string value is what appears
    in the JSON response body.

    :cvar NOT_FOUND: Resource does not exist (HTTP 404).
    :cvar INVALID_INPUT: Request validation failed (HTTP 400).
    :cvar ALREADY_EXISTS: Duplicate resource (HTTP 409).
    :cvar CONFLICT: Operation conflicts with current state (HTTP 409).
    :cvar PARENT_ANSWER_IN_FLIGHT: Retry a human answer after the parent's delivery (HTTP 409).
    :cvar INTERNAL_ERROR: Unexpected server error (HTTP 500).
    :cvar HARNESS_PROTOCOL_VIOLATION: A harness emitted an SSE
        sequence that violates the Omnigent↔harness contract — e.g.
        ``response.completed`` with outstanding elicitations or
        outstanding ``tool_results`` round-trips. Server bug in
        the harness implementation, not user input. Surfaces as
        the ``error.code`` on a ``TaskStatus.FAILED`` response
        (HTTP 500). See ``designs/SERVER_HARNESS_CONTRACT.md``
        §Elicitation completion invariant.
    :cvar RUNNER_UNAVAILABLE: No online runner can serve the
        requested dispatch (HTTP 503).
    :cvar MANAGED_LAUNCH_FAILED: The managed sandbox launch settled unsuccessfully
        and requires an explicit placement choice (HTTP 409).
    :cvar HOST_OFFLINE: A native message found its session's user-run
        host offline, and the client said it keeps the message and sends it
        once the host reconnects (HTTP 503). Nothing was recorded.
    :cvar SANDBOX_STARTING: A message waited out the server's launch wait while
        its session's managed sandbox was still launching, and the client said it
        keeps the message and resends it (HTTP 503). Nothing was recorded.
    :cvar WRONG_REPLICA: The session's bound runner exists but its
        tunnel is not registered on the replica that served this request
        (HTTP 400). When replicas are sharded by host, a request keyed for
        one host can reach a replica that doesn't hold its tunnel — the key
        doesn't match where the tunnel lives. The request itself is valid
        (the same bytes succeed on the right replica), so the fix is to
        re-address it: a request not keyed to the host resends keyed to it,
        and one already keyed to it resends WITHOUT the key to reach a tunnel
        on the default route. :class:`WrongReplicaError` names that key; an
        error without one (a binding that changed mid-request) retries
        unchanged. Distinct from ``RUNNER_UNAVAILABLE`` (no runner bound
        anywhere), which no re-addressing can fix.
    :cvar UNAUTHORIZED: No valid authentication credentials (HTTP 401).
    :cvar FORBIDDEN: Authenticated but insufficient permissions (HTTP 403).
    :cvar RUNNER_CAPABILITY_MISMATCH: The selected runner cannot
        spawn the requested harness kind (HTTP 503).
    :cvar HARNESS_NOT_CONFIGURED: The session's harness is not
        configured on the selected host — its CLI is missing or no
        default credential is set (the host refused the launch with
        the ``harness_not_configured`` error code). HTTP 412
        rather than 400 (the request is valid against a configured
        host) or 503 (retrying cannot succeed without user action —
        running ``omnigent setup`` on the host machine).
    :cvar WORKSPACE_MISSING: The session's bound workspace no longer
        exists on the selected host (HTTP 410). Retrying cannot recreate
        deleted workspace state; the user must start a session in a valid
        workspace.
    :cvar SESSION_AGENT_MISSING: The session's bound agent no longer
        resolves — its stored bundle was deleted or rebound out from under
        an active session (HTTP 410). A session-lifecycle condition, not a
        terminal-startup or spec-resolution defect: retrying cannot recreate
        the removed agent, so the user must recreate the agent or start a new
        session. Distinct from ``NOT_FOUND`` so terminal-ensure and
        turn-dispatch failures caused by a vanished agent are attributed to
        the lifecycle event rather than a generic runner startup fault.
    :cvar SUB_AGENT_UNRESOLVED: The session's sub-agent name is not declared
        in its parent spec (HTTP 410), e.g. after the sub-agent was renamed or
        removed. The runner refuses the session rather than running it on the
        parent's spec; the caller must restore the definition or dispatch a
        declared name.
    :cvar UPSTREAM_CANCELLED: A backing upstream call (e.g. a gRPC
        dependency behind an embedding route) was cancelled by its peer
        mid-flight — an upstream teardown or restart, not our fault and
        not the caller's input. HTTP 499 (the "client closed request"
        family the gRPC CANCELLED status conventionally maps to): a 4xx
        keeps this expected, retryable condition out of 5xx fault-rate
        signals, the same reasoning as ``WRONG_REPLICA``.
    :cvar UPSTREAM_PERMISSION_DENIED: A backing upstream call (e.g. a
        workspace-hierarchy gRPC dependency behind an embedding route)
        refused the call with ``PERMISSION_DENIED`` — an access outcome,
        not a fault. HTTP 403, but distinct from ``FORBIDDEN``: the
        denial is issued by the dependency, and whether the user lacks
        access there or the service dropped its auth context is decided
        upstream, so it must not read as our own authorization layer
        rejecting the request.
    :cvar STALE_CURSOR: A pagination cursor (``after``/``before``)
        references a row that no longer exists — typically deleted
        between two page fetches (HTTP 400). Without a distinct signal
        the next page reads as empty with ``has_more=false``,
        indistinguishable from a completed enumeration, so the caller
        silently loses the remaining rows. The caller's remedy is to
        restart the enumeration without the cursor.
    :cvar RATE_LIMITED: The server rate limited work done for this request
        for longer than the work could wait, e.g. the runner's read of a
        native terminal's launch config (HTTP 429). Retrying once the limit
        lifts succeeds.
    """

    UNAUTHORIZED = "unauthorized"
    FORBIDDEN = "forbidden"
    NOT_FOUND = "not_found"
    INVALID_INPUT = "invalid_input"
    ALREADY_EXISTS = "already_exists"
    CONFLICT = "conflict"
    PARENT_ANSWER_IN_FLIGHT = "parent_answer_in_flight"
    FACTORY_ROLE_AGENT_REQUIRED = "factory_role_agent_required"
    FACTORY_ROUTER_UNAVAILABLE = "factory_router_unavailable"
    INTERNAL_ERROR = "internal_error"
    STORAGE_UNAVAILABLE = "storage_unavailable"
    STORED_CONTENT_UNREADABLE = "stored_content_unreadable"
    HARNESS_PROTOCOL_VIOLATION = "harness_protocol_violation"
    RUNNER_UNAVAILABLE = "runner_unavailable"
    MANAGED_LAUNCH_FAILED = "managed_launch_failed"
    HOST_OFFLINE = "host_offline"
    SANDBOX_STARTING = "sandbox_starting"
    WRONG_REPLICA = "wrong_replica"
    RUNNER_CAPABILITY_MISMATCH = "runner_capability_mismatch"
    # Keep the string equal to frames.HARNESS_NOT_CONFIGURED_ERROR_CODE —
    # the host's wire error code passes through as the API error code.
    HARNESS_NOT_CONFIGURED = "harness_not_configured"
    REFRESH_UNSUPPORTED = "refresh_unsupported"
    LOGIN_UNSUPPORTED = "login_unsupported"
    WORKSPACE_MISSING = "workspace_missing"
    SESSION_AGENT_MISSING = "session_agent_missing"
    SUB_AGENT_UNRESOLVED = "sub_agent_unresolved"
    UPSTREAM_CANCELLED = "upstream_cancelled"
    UPSTREAM_PERMISSION_DENIED = "upstream_permission_denied"
    STALE_CURSOR = "stale_cursor"
    RATE_LIMITED = "rate_limited"
    INVALID_NAME = "invalid_name"
    INVALID_PATH = "invalid_path"
    INVALID_REQUEST = "invalid_request"
    IDEMPOTENCY_KEY_CONFLICT = "idempotency_key_conflict"
    INVALID_OFFSET = "invalid_offset"
    FILE_EXISTS = "file_exists"
    IS_DIRECTORY = "is_directory"
    OFFSET_MISMATCH = "offset_mismatch"
    INCOMPLETE = "incomplete"
    CHECKSUM_MISMATCH = "checksum_mismatch"
    ALREADY_COMPLETE = "already_complete"
    PLAN_CHANGED = "plan_changed"
    TOO_LARGE = "too_large"
    UNSUPPORTED_MEDIA_TYPE = "unsupported_media_type"
    GONE = "gone"
    PARENT_GONE = "parent_gone"
    STAGING_GONE = "staging_gone"
    PERMISSION_DENIED = "permission_denied"
    UPLOAD_OWNER_MISMATCH = "upload_owner_mismatch"
    BUSY = "busy"
    UPLOAD_LIMIT = "upload_limit"
    NO_SPACE = "no_space"
    UPLOAD_RELAY_FAILED = "upload_relay_failed"
    UPLOAD_TIMEOUT = "timeout"


# Client-facing text for ``SESSION_AGENT_MISSING``: the session's agent was
# removed (``omnigent agent remove``), so the session can't load it.
SESSION_AGENT_MISSING_MESSAGE = (
    "This agent no longer exists. Fork this session into another agent to continue."
)

# Client-facing text for ``SUB_AGENT_UNRESOLVED``.
SUB_AGENT_UNRESOLVED_MESSAGE = (
    "This session's sub-agent is not declared in its parent agent: it was renamed, "
    "removed or never declared. Restore its definition or dispatch a declared sub-agent."
)

SESSION_AGENT_BUNDLE_MISSING_MESSAGE = (
    "This agent's bundle no longer exists, so it cannot be copied. "
    "Choose another agent to continue."
)


# Single source of truth for error code → HTTP status.
_CODE_TO_HTTP_STATUS: dict[str, int] = {
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.INVALID_INPUT: 400,
    ErrorCode.ALREADY_EXISTS: 409,
    ErrorCode.CONFLICT: 409,
    ErrorCode.PARENT_ANSWER_IN_FLIGHT: 409,
    ErrorCode.FACTORY_ROLE_AGENT_REQUIRED: 400,
    ErrorCode.FACTORY_ROUTER_UNAVAILABLE: 409,
    ErrorCode.INTERNAL_ERROR: 500,
    ErrorCode.STORAGE_UNAVAILABLE: 503,
    ErrorCode.STORED_CONTENT_UNREADABLE: 500,
    # Harness protocol violations are server-side bugs in the
    # harness implementation — surface as 500 (no client action
    # can fix them; investigation needed in the harness wrap).
    ErrorCode.HARNESS_PROTOCOL_VIOLATION: 500,
    ErrorCode.RUNNER_UNAVAILABLE: 503,
    ErrorCode.MANAGED_LAUNCH_FAILED: 409,
    # 503 like RUNNER_UNAVAILABLE: the send succeeds once the host is back.
    ErrorCode.HOST_OFFLINE: 503,
    # 503 like HOST_OFFLINE: the resend succeeds once the sandbox is up.
    ErrorCode.SANDBOX_STARTING: 503,
    # 400, not 503: the request reached a replica that can't serve it, but the
    # request is valid — the fix is to re-address it (reissue without the key),
    # not to wait and retry. A 4xx also keeps this expected routing event out of
    # 5xx error-rate signals and clear of infra retry policies (which would
    # resend to the same wrong replica). The distinct code string is what a
    # key-aware client keys the re-address off; a client that doesn't know the
    # code just sees a clean client-error, not a phantom outage.
    ErrorCode.WRONG_REPLICA: 400,
    ErrorCode.RUNNER_CAPABILITY_MISMATCH: 503,
    # 412 Precondition Failed: the request is well-formed but the host
    # can't satisfy it until the user runs `omnigent setup` there —
    # neither a 400 (input is fine) nor a 503 (a retry won't help).
    ErrorCode.HARNESS_NOT_CONFIGURED: 412,
    ErrorCode.REFRESH_UNSUPPORTED: 409,
    ErrorCode.LOGIN_UNSUPPORTED: 409,
    ErrorCode.WORKSPACE_MISSING: 410,
    # 410 Gone, like WORKSPACE_MISSING: a valid request whose bound agent was
    # deleted; a retry cannot recreate it.
    ErrorCode.SESSION_AGENT_MISSING: 410,
    # 410 Gone as well: the named sub-agent is absent from the parent spec.
    ErrorCode.SUB_AGENT_UNRESOLVED: 410,
    # 499, not 5xx: the peer cancelling an in-flight backing call is expected
    # and retryable, so it must not read as a server fault (see the cvar).
    ErrorCode.UPSTREAM_CANCELLED: 499,
    # 403: the upstream denial is an access outcome for this one request, not
    # a server fault; the distinct code keeps it separable from our own authz
    # FORBIDDEN in dashboards and client handling.
    ErrorCode.UPSTREAM_PERMISSION_DENIED: 403,
    # 400: the referenced cursor row is gone, so this exact request can never
    # succeed — the fix is to restart the enumeration without the cursor. The
    # distinct code is what a paging client keys that restart off.
    ErrorCode.STALE_CURSOR: 400,
    # 429, so the caller's rate-limit handling waits and retries.
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.INVALID_NAME: 400,
    ErrorCode.INVALID_PATH: 400,
    ErrorCode.INVALID_REQUEST: 400,
    ErrorCode.IDEMPOTENCY_KEY_CONFLICT: 422,
    ErrorCode.INVALID_OFFSET: 400,
    ErrorCode.FILE_EXISTS: 409,
    ErrorCode.IS_DIRECTORY: 409,
    ErrorCode.OFFSET_MISMATCH: 409,
    ErrorCode.INCOMPLETE: 409,
    ErrorCode.CHECKSUM_MISMATCH: 409,
    ErrorCode.ALREADY_COMPLETE: 409,
    ErrorCode.PLAN_CHANGED: 409,
    ErrorCode.TOO_LARGE: 413,
    ErrorCode.UNSUPPORTED_MEDIA_TYPE: 415,
    ErrorCode.GONE: 410,
    ErrorCode.PARENT_GONE: 410,
    ErrorCode.STAGING_GONE: 410,
    ErrorCode.PERMISSION_DENIED: 403,
    ErrorCode.UPLOAD_OWNER_MISMATCH: 403,
    ErrorCode.BUSY: 429,
    ErrorCode.UPLOAD_LIMIT: 429,
    ErrorCode.NO_SPACE: 507,
    ErrorCode.UPLOAD_RELAY_FAILED: 502,
    ErrorCode.UPLOAD_TIMEOUT: 504,
}


# Fault attribution per error code. Single source of truth, paired with
# _CODE_TO_HTTP_STATUS above. Every ErrorCode MUST have a concrete (non-UNKNOWN)
# entry; a test asserts it so a new code cannot merge uncategorized.
_CODE_TO_CATEGORY: dict[str, ErrorCategory] = {
    # A human presented no credential, lacks permission, or referenced something
    # absent or already-taken. All caller-side: USER covers both a business-rule
    # rejection of a well-formed request and a schema-invalid request body.
    ErrorCode.UNAUTHORIZED: ErrorCategory.USER,
    ErrorCode.FORBIDDEN: ErrorCategory.USER,
    ErrorCode.NOT_FOUND: ErrorCategory.USER,
    ErrorCode.INVALID_INPUT: ErrorCategory.USER,
    ErrorCode.ALREADY_EXISTS: ErrorCategory.USER,
    ErrorCode.CONFLICT: ErrorCategory.USER,
    ErrorCode.PARENT_ANSWER_IN_FLIGHT: ErrorCategory.USER,
    ErrorCode.FACTORY_ROLE_AGENT_REQUIRED: ErrorCategory.USER,
    ErrorCode.FACTORY_ROUTER_UNAVAILABLE: ErrorCategory.USER,
    # Our fault, raised where the site knows it is ours.
    ErrorCode.INTERNAL_ERROR: ErrorCategory.SERVER,
    ErrorCode.STORAGE_UNAVAILABLE: ErrorCategory.SERVER,
    ErrorCode.STORED_CONTENT_UNREADABLE: ErrorCategory.SERVER,
    ErrorCode.HARNESS_PROTOCOL_VIOLATION: ErrorCategory.SERVER,
    # WRONG_REPLICA is a routing/sharding artifact we own. It is expected and
    # self-healing, so it must not page: keep alert severity a separate axis.
    ErrorCode.WRONG_REPLICA: ErrorCategory.SERVER,
    # A valid request the caller cannot fix by retry or re-input; the
    # deployment/host must change.
    ErrorCode.RUNNER_UNAVAILABLE: ErrorCategory.CONFIG,
    ErrorCode.MANAGED_LAUNCH_FAILED: ErrorCategory.CONFIG,
    # The human's own machine is asleep or disconnected.
    ErrorCode.HOST_OFFLINE: ErrorCategory.USER,
    # A provider launch condition, like RUNNER_UNAVAILABLE, not the user's machine.
    ErrorCode.SANDBOX_STARTING: ErrorCategory.CONFIG,
    ErrorCode.RUNNER_CAPABILITY_MISMATCH: ErrorCategory.CONFIG,
    ErrorCode.HARNESS_NOT_CONFIGURED: ErrorCategory.CONFIG,
    ErrorCode.REFRESH_UNSUPPORTED: ErrorCategory.CONFIG,
    ErrorCode.LOGIN_UNSUPPORTED: ErrorCategory.CONFIG,
    # The human deleted their own workspace on the host.
    ErrorCode.WORKSPACE_MISSING: ErrorCategory.USER,
    # The session's agent was deleted or rebound; the caller must recreate the
    # agent or start a new session. Not a runner/server fault.
    ErrorCode.SESSION_AGENT_MISSING: ErrorCategory.USER,
    # The sub-agent was renamed or removed, or never declared; the caller fixes
    # the spec or the name.
    ErrorCode.SUB_AGENT_UNRESOLVED: ErrorCategory.USER,
    # A dependency tore down the in-flight call; the fix (if any) is upstream.
    ErrorCode.UPSTREAM_CANCELLED: ErrorCategory.UPSTREAM,
    # A dependency refused the call; whether the user lacks access there or
    # the service lost its auth context is decided upstream, not here.
    ErrorCode.UPSTREAM_PERMISSION_DENIED: ErrorCategory.UPSTREAM,
    # A stale reference: the cursor row was deleted (often by the same user
    # in another client) between two page fetches.
    ErrorCode.STALE_CURSOR: ErrorCategory.USER,
    # The caller's traffic went over its limit; the limit is working as designed.
    ErrorCode.RATE_LIMITED: ErrorCategory.USER,
    ErrorCode.INVALID_NAME: ErrorCategory.USER,
    ErrorCode.INVALID_PATH: ErrorCategory.USER,
    ErrorCode.INVALID_REQUEST: ErrorCategory.USER,
    ErrorCode.IDEMPOTENCY_KEY_CONFLICT: ErrorCategory.USER,
    ErrorCode.INVALID_OFFSET: ErrorCategory.USER,
    ErrorCode.FILE_EXISTS: ErrorCategory.USER,
    ErrorCode.IS_DIRECTORY: ErrorCategory.USER,
    ErrorCode.OFFSET_MISMATCH: ErrorCategory.USER,
    ErrorCode.INCOMPLETE: ErrorCategory.USER,
    ErrorCode.CHECKSUM_MISMATCH: ErrorCategory.USER,
    ErrorCode.ALREADY_COMPLETE: ErrorCategory.USER,
    ErrorCode.PLAN_CHANGED: ErrorCategory.USER,
    ErrorCode.TOO_LARGE: ErrorCategory.USER,
    ErrorCode.UNSUPPORTED_MEDIA_TYPE: ErrorCategory.USER,
    ErrorCode.GONE: ErrorCategory.USER,
    ErrorCode.PARENT_GONE: ErrorCategory.USER,
    ErrorCode.STAGING_GONE: ErrorCategory.USER,
    ErrorCode.PERMISSION_DENIED: ErrorCategory.USER,
    ErrorCode.UPLOAD_OWNER_MISMATCH: ErrorCategory.USER,
    ErrorCode.BUSY: ErrorCategory.SERVER,
    ErrorCode.UPLOAD_LIMIT: ErrorCategory.USER,
    ErrorCode.NO_SPACE: ErrorCategory.RUNNER,
    ErrorCode.UPLOAD_RELAY_FAILED: ErrorCategory.RUNNER,
    ErrorCode.UPLOAD_TIMEOUT: ErrorCategory.RUNNER,
}


def category_for_code(code: str) -> ErrorCategory:
    """Return the fault attribution for an error code.

    :param code: An :class:`ErrorCode` string value.
    :returns: The mapped category, or ``UNKNOWN`` for a code outside the
        :class:`ErrorCode` namespace. A named ``ErrorCode`` is always mapped
        (enforced by test), so ``UNKNOWN`` here means the code is not one.
    """
    return _CODE_TO_CATEGORY.get(code, ErrorCategory.UNKNOWN)


# Typical progress impact per error code. This is a DEFAULT: the authoritative
# blocking signal for a session/task is the turn's terminal outcome (see
# omnigent.runtime.session_stream._log_turn_outcome), which overrides a
# nominally-TRANSIENT error that ultimately fails the turn. Every ErrorCode MUST
# have an entry (a test asserts it).
_CODE_TO_IMPACT: dict[str, ErrorImpact] = {
    # Nothing proceeds until the caller authenticates.
    ErrorCode.UNAUTHORIZED: ErrorImpact.BLOCKING,
    ErrorCode.INTERNAL_ERROR: ErrorImpact.BLOCKING,
    ErrorCode.STORAGE_UNAVAILABLE: ErrorImpact.TRANSIENT,
    ErrorCode.STORED_CONTENT_UNREADABLE: ErrorImpact.BLOCKING,
    ErrorCode.HARNESS_PROTOCOL_VIOLATION: ErrorImpact.BLOCKING,
    # Launch-time hard stops: the task cannot start until the host/deploy changes.
    ErrorCode.RUNNER_CAPABILITY_MISMATCH: ErrorImpact.BLOCKING,
    ErrorCode.MANAGED_LAUNCH_FAILED: ErrorImpact.BLOCKING,
    ErrorCode.HARNESS_NOT_CONFIGURED: ErrorImpact.BLOCKING,
    ErrorCode.WORKSPACE_MISSING: ErrorImpact.BLOCKING,
    ErrorCode.SESSION_AGENT_MISSING: ErrorImpact.BLOCKING,
    ErrorCode.SUB_AGENT_UNRESOLVED: ErrorImpact.BLOCKING,
    # Self-healing: a session state that resumes on reconnect, a routing
    # artifact the client re-addresses, and an upstream cancellation or a rate
    # limit a retry outlives. No progress is lost.
    ErrorCode.RUNNER_UNAVAILABLE: ErrorImpact.TRANSIENT,
    ErrorCode.HOST_OFFLINE: ErrorImpact.TRANSIENT,
    ErrorCode.SANDBOX_STARTING: ErrorImpact.TRANSIENT,
    ErrorCode.WRONG_REPLICA: ErrorImpact.TRANSIENT,
    ErrorCode.UPSTREAM_CANCELLED: ErrorImpact.TRANSIENT,
    ErrorCode.RATE_LIMITED: ErrorImpact.TRANSIENT,
    # A single rejected request; the session stays healthy and usable.
    ErrorCode.FORBIDDEN: ErrorImpact.BENIGN,
    ErrorCode.UPSTREAM_PERMISSION_DENIED: ErrorImpact.BENIGN,
    ErrorCode.NOT_FOUND: ErrorImpact.BENIGN,
    ErrorCode.INVALID_INPUT: ErrorImpact.BENIGN,
    ErrorCode.ALREADY_EXISTS: ErrorImpact.BENIGN,
    ErrorCode.CONFLICT: ErrorImpact.BENIGN,
    ErrorCode.PARENT_ANSWER_IN_FLIGHT: ErrorImpact.BENIGN,
    ErrorCode.FACTORY_ROLE_AGENT_REQUIRED: ErrorImpact.BENIGN,
    ErrorCode.FACTORY_ROUTER_UNAVAILABLE: ErrorImpact.BENIGN,
    ErrorCode.REFRESH_UNSUPPORTED: ErrorImpact.BENIGN,
    ErrorCode.LOGIN_UNSUPPORTED: ErrorImpact.BENIGN,
    ErrorCode.STALE_CURSOR: ErrorImpact.BENIGN,
    ErrorCode.INVALID_NAME: ErrorImpact.BENIGN,
    ErrorCode.INVALID_PATH: ErrorImpact.BENIGN,
    ErrorCode.INVALID_REQUEST: ErrorImpact.BENIGN,
    ErrorCode.IDEMPOTENCY_KEY_CONFLICT: ErrorImpact.BENIGN,
    ErrorCode.INVALID_OFFSET: ErrorImpact.BENIGN,
    ErrorCode.FILE_EXISTS: ErrorImpact.BENIGN,
    ErrorCode.IS_DIRECTORY: ErrorImpact.BENIGN,
    ErrorCode.OFFSET_MISMATCH: ErrorImpact.BENIGN,
    ErrorCode.INCOMPLETE: ErrorImpact.BENIGN,
    ErrorCode.CHECKSUM_MISMATCH: ErrorImpact.BENIGN,
    ErrorCode.ALREADY_COMPLETE: ErrorImpact.BENIGN,
    ErrorCode.PLAN_CHANGED: ErrorImpact.BENIGN,
    ErrorCode.TOO_LARGE: ErrorImpact.BENIGN,
    ErrorCode.UNSUPPORTED_MEDIA_TYPE: ErrorImpact.BENIGN,
    ErrorCode.GONE: ErrorImpact.BENIGN,
    ErrorCode.PARENT_GONE: ErrorImpact.BENIGN,
    ErrorCode.STAGING_GONE: ErrorImpact.BENIGN,
    ErrorCode.PERMISSION_DENIED: ErrorImpact.BENIGN,
    ErrorCode.UPLOAD_OWNER_MISMATCH: ErrorImpact.BENIGN,
    ErrorCode.BUSY: ErrorImpact.TRANSIENT,
    ErrorCode.UPLOAD_LIMIT: ErrorImpact.TRANSIENT,
    ErrorCode.NO_SPACE: ErrorImpact.BENIGN,
    ErrorCode.UPLOAD_RELAY_FAILED: ErrorImpact.TRANSIENT,
    ErrorCode.UPLOAD_TIMEOUT: ErrorImpact.TRANSIENT,
}


def impact_for_code(code: str) -> ErrorImpact:
    """Return the typical progress impact for an error code.

    :param code: An :class:`ErrorCode` string value.
    :returns: The mapped impact, or ``BENIGN`` for a code outside the
        :class:`ErrorCode` namespace (an unrecognized code has not shown itself
        to block; the turn's terminal outcome stays the authoritative override).
    """
    return _CODE_TO_IMPACT.get(code, ErrorImpact.BENIGN)


# Lifecycle phase a code most likely failed in. A DEFAULT for coded errors; an
# active phase_scope (ambient ContextVar) localizes uncoded exceptions. Generic
# codes map to UNKNOWN (context, not the code, tells you where). Every ErrorCode
# has an entry (a test asserts presence); UNKNOWN is allowed here, unlike the
# other two axes, because a phase is genuinely context-dependent.
_CODE_TO_PHASE: dict[str, ErrorPhase] = {
    ErrorCode.UNAUTHORIZED: ErrorPhase.REQUEST,
    ErrorCode.FORBIDDEN: ErrorPhase.REQUEST,
    ErrorCode.NOT_FOUND: ErrorPhase.REQUEST,
    ErrorCode.INVALID_INPUT: ErrorPhase.REQUEST,
    ErrorCode.ALREADY_EXISTS: ErrorPhase.REQUEST,
    ErrorCode.CONFLICT: ErrorPhase.REQUEST,
    ErrorCode.PARENT_ANSWER_IN_FLIGHT: ErrorPhase.REQUEST,
    ErrorCode.FACTORY_ROLE_AGENT_REQUIRED: ErrorPhase.REQUEST,
    ErrorCode.FACTORY_ROUTER_UNAVAILABLE: ErrorPhase.REQUEST,
    ErrorCode.WRONG_REPLICA: ErrorPhase.ROUTING,
    ErrorCode.RUNNER_UNAVAILABLE: ErrorPhase.RUNNER_LAUNCH,
    ErrorCode.MANAGED_LAUNCH_FAILED: ErrorPhase.RUNNER_LAUNCH,
    ErrorCode.HOST_OFFLINE: ErrorPhase.RUNNER_LAUNCH,
    ErrorCode.SANDBOX_STARTING: ErrorPhase.RUNNER_LAUNCH,
    ErrorCode.RUNNER_CAPABILITY_MISMATCH: ErrorPhase.RUNNER_LAUNCH,
    ErrorCode.HARNESS_NOT_CONFIGURED: ErrorPhase.HARNESS_SETUP,
    ErrorCode.REFRESH_UNSUPPORTED: ErrorPhase.HARNESS_SETUP,
    ErrorCode.LOGIN_UNSUPPORTED: ErrorPhase.HARNESS_SETUP,
    ErrorCode.WORKSPACE_MISSING: ErrorPhase.HARNESS_SETUP,
    ErrorCode.SESSION_AGENT_MISSING: ErrorPhase.HARNESS_SETUP,
    ErrorCode.SUB_AGENT_UNRESOLVED: ErrorPhase.HARNESS_SETUP,
    ErrorCode.HARNESS_PROTOCOL_VIOLATION: ErrorPhase.TURN,
    ErrorCode.INTERNAL_ERROR: ErrorPhase.UNKNOWN,
    ErrorCode.STORAGE_UNAVAILABLE: ErrorPhase.REQUEST,
    ErrorCode.STORED_CONTENT_UNREADABLE: ErrorPhase.REQUEST,
    # Context-driven: a backing call can be cancelled or denied while serving
    # any stage.
    ErrorCode.UPSTREAM_CANCELLED: ErrorPhase.UNKNOWN,
    ErrorCode.UPSTREAM_PERMISSION_DENIED: ErrorPhase.UNKNOWN,
    ErrorCode.STALE_CURSOR: ErrorPhase.REQUEST,
    # Context-driven: work at any stage can be rate limited.
    ErrorCode.RATE_LIMITED: ErrorPhase.UNKNOWN,
    ErrorCode.INVALID_NAME: ErrorPhase.REQUEST,
    ErrorCode.INVALID_PATH: ErrorPhase.REQUEST,
    ErrorCode.INVALID_REQUEST: ErrorPhase.REQUEST,
    ErrorCode.IDEMPOTENCY_KEY_CONFLICT: ErrorPhase.REQUEST,
    ErrorCode.INVALID_OFFSET: ErrorPhase.REQUEST,
    ErrorCode.FILE_EXISTS: ErrorPhase.REQUEST,
    ErrorCode.IS_DIRECTORY: ErrorPhase.REQUEST,
    ErrorCode.OFFSET_MISMATCH: ErrorPhase.REQUEST,
    ErrorCode.INCOMPLETE: ErrorPhase.REQUEST,
    ErrorCode.CHECKSUM_MISMATCH: ErrorPhase.REQUEST,
    ErrorCode.ALREADY_COMPLETE: ErrorPhase.REQUEST,
    ErrorCode.PLAN_CHANGED: ErrorPhase.REQUEST,
    ErrorCode.TOO_LARGE: ErrorPhase.REQUEST,
    ErrorCode.UNSUPPORTED_MEDIA_TYPE: ErrorPhase.REQUEST,
    ErrorCode.GONE: ErrorPhase.REQUEST,
    ErrorCode.PARENT_GONE: ErrorPhase.REQUEST,
    ErrorCode.STAGING_GONE: ErrorPhase.REQUEST,
    ErrorCode.PERMISSION_DENIED: ErrorPhase.REQUEST,
    ErrorCode.UPLOAD_OWNER_MISMATCH: ErrorPhase.REQUEST,
    ErrorCode.BUSY: ErrorPhase.REQUEST,
    ErrorCode.UPLOAD_LIMIT: ErrorPhase.REQUEST,
    ErrorCode.NO_SPACE: ErrorPhase.REQUEST,
    ErrorCode.UPLOAD_RELAY_FAILED: ErrorPhase.REQUEST,
    ErrorCode.UPLOAD_TIMEOUT: ErrorPhase.REQUEST,
}


def phase_for_code(code: str) -> ErrorPhase:
    """Return the likely lifecycle phase for an error code.

    :param code: An :class:`ErrorCode` string value.
    :returns: The mapped phase, or ``UNKNOWN`` for a generic/unrecognized code
        (an active ``phase_scope`` localizes those at log time).
    """
    return _CODE_TO_PHASE.get(code, ErrorPhase.UNKNOWN)


class OmnigentError(Exception):
    """
    Application-level error with a machine-readable code.

    Raise this from routes, stores, or any layer. The global FastAPI
    exception handler converts it to a JSON response automatically.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str = ErrorCode.INTERNAL_ERROR,
        category: ErrorCategory | None = None,
        impact: ErrorImpact | None = None,
        phase: ErrorPhase | None = None,
        details: dict[str, Any] | None = None,
        fields: Mapping[str, object] | None = None,
    ) -> None:
        """
        Create a new application error.

        :param message: Human-readable error description.
        :param code: Machine-readable error code from
            :class:`ErrorCode`, e.g. ``ErrorCode.NOT_FOUND``.
        :param category: Fault-attribution override. Defaults to the mapping for
            ``code`` (see :func:`category_for_code`); pass it only where the same
            code has two causes, e.g. a schema-layer ``INVALID_INPUT`` that is a
            client bug rather than a user typo.
        :param impact: Progress-impact override. Defaults to the mapping for
            ``code`` (see :func:`impact_for_code`); pass it where the raise site
            knows the actual outcome, e.g. a normally-benign code that this time
            aborted the turn.
        :param phase: Lifecycle-phase override. Defaults to the mapping for
            ``code`` (see :func:`phase_for_code`); pass it where the raise site
            knows the stage better than the code does.
        :param details: Optional structured data a client can act on, sent as
            ``error.details``; omitted from the response when unset. For one
            feature's payload, such as whom to ask about a linked channel.
        :param fields: Extra machine-readable fields added to the response's
            ``error`` object next to ``code``/``message``, e.g.
            ``{"retryable": True}``. For what any client decides on, as it does
            on ``code``, such as ``retryable`` or ``import_code``. They never
            override ``code`` or ``message``.
        """
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.fields: dict[str, object] = dict(fields or {})
        self._category_override = category
        self._impact_override = impact
        self._phase_override = phase

    @property
    def http_status(self) -> int:
        """
        Map this error's code to an HTTP status code.

        :returns: HTTP status (e.g. 404 for ``NOT_FOUND``).
            Defaults to 500 for unknown codes.
        """
        return _CODE_TO_HTTP_STATUS.get(self.code, 500)

    @property
    def category(self) -> ErrorCategory:
        """Fault attribution: the constructor override if given, else the code's
        mapping."""
        return self._category_override or category_for_code(self.code)

    @property
    def impact(self) -> ErrorImpact:
        """Progress impact: the constructor override if given, else the code's
        mapping."""
        return self._impact_override or impact_for_code(self.code)

    @property
    def blocking(self) -> bool:
        """True when this error halts the turn/task (``impact`` is BLOCKING)."""
        return self.impact is ErrorImpact.BLOCKING

    @property
    def phase(self) -> ErrorPhase:
        """Lifecycle phase: the constructor override if given, else the code's
        mapping."""
        return self._phase_override or phase_for_code(self.code)


class HarnessConfigurationError(OmnigentError):
    """Keep a framework-authored repair separate from private configuration details."""

    def __init__(
        self,
        client_message: LiteralString,
        *,
        diagnostic: str | None = None,
    ) -> None:
        self.client_message = client_message
        super().__init__(diagnostic or self.client_message, code=ErrorCode.INVALID_INPUT)


class CodexSignerConfigurationError(OmnigentError):
    """Fixed public guidance for recognized signer-backed Codex setup failures."""

    def __init__(
        self, reason: Literal["auth_command", "worker_egress", "profile", "state", "binding"]
    ) -> None:
        self.client_message = {
            "auth_command": (
                "signer-backed Codex conflicts with HARNESS_CODEX_GATEWAY_AUTH_COMMAND; "
                "remove that environment override and retry."
            ),
            "worker_egress": (
                "signer-backed Codex does not support os_env.sandbox.egress_rules or tcp_egress; "
                "brokered sessions are model-only. Remove those worker egress declarations "
                "and use model_egress for model routes."
            ),
            "profile": (
                "signer-backed Codex requires an explicit Databricks profile. "
                "Set the Databricks provider's 'profile' and retry."
            ),
            "state": (
                "signer-backed Codex requires configured provider state. "
                "Run the provider's Codex setup and retry."
            ),
            "binding": (
                "signer-backed Codex requires a supported trusted model endpoint; "
                "run the provider's Codex setup and retry."
            ),
        }[reason]
        super().__init__(self.client_message, code=ErrorCode.INVALID_INPUT)


class KimiAuthConfigurationError(OmnigentError):
    """Fixed public guidance for Kimi's unsupported per-invocation auth."""

    client_message = (
        "The 'kimi' harness does not support per-invocation provider / "
        "auth injection: upstream kimi has no per-spawn config override "
        "(no ``--config-file`` / ``--mcp-config-file``). Remove "
        "``executor.auth`` from the spec and configure the provider once "
        "via `kimi provider add` in $KIMI_CODE_HOME/config.toml (default "
        "~/.kimi-code/config.toml), then pin the "
        "resulting model id in the agent spec. Omnigent-side provider "
        "injection is a deferred follow-up."
    )

    def __init__(self) -> None:
        super().__init__(self.client_message, code=ErrorCode.INVALID_INPUT)


class StaleCursorError(OmnigentError):
    """A pagination cursor row no longer exists.

    Cursor pagination resolves the ``after``/``before`` id to that row's sort
    position at read time. When the row was deleted between two page fetches
    the position is unknowable, and an empty page would be indistinguishable
    from a completed enumeration — silent truncation. Raising instead makes
    the outcome distinguishable: HTTP clients get a 400 with the
    ``stale_cursor`` code and restart their enumeration; in-process
    enumeration loops restart via :func:`restart_on_stale_cursor`.

    :param cursor_id: The id the cursor referenced, e.g. ``"conv_abc123"``.
    """

    def __init__(self, cursor_id: str) -> None:
        super().__init__(
            f"pagination cursor {cursor_id!r} no longer exists; "
            "restart the enumeration without it",
            code=ErrorCode.STALE_CURSOR,
        )
        self.cursor_id = cursor_id


class WrongReplicaError(OmnigentError):
    """A request reached a replica that does not hold its host's tunnel.

    The HTTP error handler compares ``host_id`` with the request's slice key to
    tell the client whether to resend keyed to the host or without the key.

    :param message: What is not on this replica, e.g.
        ``"host 'laptop' is on another replica"``.
    :param host_id: The host whose tunnel serves the request, e.g.
        ``"a1b2c3d4..."``. Stored in the bare-hex form the host dials with,
        since ingress routes on the literal key.
    :param replay_safe: Whether this refusal is certified to precede every write.
    """

    def __init__(self, message: str, *, host_id: str, replay_safe: bool = False) -> None:
        super().__init__(message, code=ErrorCode.WRONG_REPLICA)
        self.host_id = normalize_uuid(host_id)
        self.replay_safe = replay_safe


class RateLimitedError(OmnigentError):
    """Work for a request was rate limited for longer than it could wait (HTTP 429).

    :param message: What was limited, e.g. ``"Native Codex terminal couldn't start:
        rate limited by the server."``.
    :param retry_after_s: Seconds the limit's own ``Retry-After`` asked for, e.g.
        ``1.0``; ``None`` when it gave none. The HTTP error handler passes it on.
    :param phase: Lifecycle-phase override, as for :class:`OmnigentError`.
    """

    def __init__(
        self,
        message: str,
        *,
        retry_after_s: float | None = None,
        phase: ErrorPhase | None = None,
    ) -> None:
        super().__init__(message, code=ErrorCode.RATE_LIMITED, phase=phase)
        self.retry_after_s = retry_after_s


# Full-enumeration attempts before a persistently stale cursor propagates.
_STALE_CURSOR_ATTEMPTS = 3


def restart_on_stale_cursor(fn: Callable[_P, _T]) -> Callable[_P, _T]:
    """Restart a full cursor enumeration when its cursor row vanishes.

    For in-process loops that page a store to completion (``while has_more:
    after = last_id``), a concurrent delete of the cursor row makes the walk
    fail loudly (:class:`StaleCursorError`) rather than end early on a
    silently truncated result. Decorating the whole enumeration restarts it
    from the first page, so local accumulators are rebuilt against a
    surviving row set instead of double-counting a partial walk. Re-raises
    after :data:`_STALE_CURSOR_ATTEMPTS` attempts (rows are being deleted
    faster than the walk can finish).

    Works on coroutine functions too: an ``async def`` walk is awaited
    inside the retry loop, so decorating one restarts it rather than
    handing back a coroutine the loop never gets to see fail.

    :param fn: A function that runs one complete enumeration per call.
    :returns: The wrapped function.
    """
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def async_wrapper(*args: _P.args, **kwargs: _P.kwargs) -> Any:
            for _ in range(_STALE_CURSOR_ATTEMPTS - 1):
                try:
                    return await fn(*args, **kwargs)
                except StaleCursorError:
                    continue
            return await fn(*args, **kwargs)

        return cast(Callable[_P, _T], async_wrapper)

    @functools.wraps(fn)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        for _ in range(_STALE_CURSOR_ATTEMPTS - 1):
            try:
                return fn(*args, **kwargs)
            except StaleCursorError:
                continue
        return fn(*args, **kwargs)

    return wrapper


class ElicitationDeclinedError(Exception):
    """Raised when a user explicitly declines an elicitation (action == "decline").

    Distinct from a timeout or cancel: the user made an active choice to
    refuse. Callers that park on an ASK gate raise this instead of
    returning ``False`` so the turn loop can abort cleanly rather than
    feeding a DENY message to the LLM and letting it continue.

    :param message: Human-readable description, typically the policy
        reason that triggered the elicitation.
    :param policy_name: Name of the deciding policy, e.g.
        ``"intent_based_authorization"``. ``None`` when not available.
    """

    def __init__(self, message: str = "", *, policy_name: str | None = None) -> None:
        super().__init__(message)
        self.policy_name = policy_name


# Exception type names (matched across the MRO) treated as a transient upstream
# transport blip. Matched by name so this module imports no httpx / starlette.
# Best-effort and deliberately coarse: a same-named exception from unrelated code
# (e.g. urllib's HTTPError on a fetch that is really our bug) mis-buckets as
# upstream. Acceptable for an aggregate fault-share signal, not an exact ledger;
# a raise site that knows better raises OmnigentError with explicit axes.
_TRANSPORT_EXC_NAMES = frozenset(
    {
        "HTTPError",
        "TransportError",
        "TimeoutException",
        "NetworkError",
        "ConnectError",
        "ConnectTimeout",
        "ReadTimeout",
        "PoolTimeout",
        "RemoteProtocolError",
        "WebSocketDisconnect",
    }
)


def _rpc_error_status_name(exc: BaseException) -> str | None:
    """Return the gRPC status name a failed call carries, or ``None``.

    Matched structurally — an ``RpcError`` ancestor by class name plus a
    callable ``code()`` returning a status object with a ``name`` — so a
    vendored copy of grpc (a different class identity than pypi grpcio) still
    matches and this module imports no grpc.

    :param exc: The exception to inspect.
    :returns: The status name (e.g. ``"CANCELLED"``), or ``None`` when *exc*
        is not an RPC error or its status is unreadable.
    """
    if not any(klass.__name__ == "RpcError" for klass in type(exc).__mro__):
        return None
    code = getattr(exc, "code", None)
    if not callable(code):
        return None
    try:
        status = code()
    except Exception:  # noqa: BLE001 — a status reader that itself fails carries no status
        return None
    name = getattr(status, "name", None)
    return name if isinstance(name, str) else None


def is_cancelled_rpc_error(exc: BaseException) -> bool:
    """Whether *exc* is a gRPC call terminated by its peer with ``CANCELLED``.

    :param exc: The exception to inspect.
    :returns: ``True`` only for a peer-cancelled RPC error (matched
        structurally, see :func:`_rpc_error_status_name`).
    """
    return _rpc_error_status_name(exc) == "CANCELLED"


def is_permission_denied_rpc_error(exc: BaseException) -> bool:
    """Whether *exc* is a gRPC call refused with ``PERMISSION_DENIED``.

    E.g. an upstream service answering HTTP 403 through a gRPC channel proxy
    (``details = "Received http2 header with status: 403"``).

    :param exc: The exception to inspect.
    :returns: ``True`` only for a permission-denied RPC error (matched
        structurally, see :func:`_rpc_error_status_name`).
    """
    return _rpc_error_status_name(exc) == "PERMISSION_DENIED"


# EDQUOT is POSIX-only; Windows reports a full disk as ENOSPC.
_DISK_FULL_ERRNOS = frozenset({errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)})


def classify_exception(exc: BaseException) -> tuple[ErrorCategory, ErrorImpact]:
    """Best-effort (category, impact) for any logged exception.

    The debug-log sink calls this for every record carrying ``exc_info`` that a
    callsite did not already attribute, so exception logs across the whole
    codebase are covered without per-site edits.

    - :class:`OmnigentError` (and its subclasses) keep their own axes.
    - Transport failures (connection/timeout, plus httpx / WebSocket disconnects
      matched by type name) read as a transient upstream blip.
    - A peer-cancelled gRPC call (see :func:`is_cancelled_rpc_error`) reads the
      same way: the dependency tore down the in-flight call, not our fault.
    - A permission-denied gRPC call (see :func:`is_permission_denied_rpc_error`)
      is upstream-owned too, but benign rather than transient: the dependency
      refused one call, and a bare retry does not self-heal a denial.
    - A full disk or exhausted quota (``ENOSPC`` / ``EDQUOT``) is the host
      machine's fault and blocks whatever tried to write.
    - Anything else is genuinely unattributed: UNKNOWN on both axes rather than a
      guessed owner. The turn's terminal outcome remains the authoritative
      blocking signal.

    :param exc: The exception to classify.
    :returns: A ``(category, impact)`` pair.
    """
    if isinstance(exc, OmnigentError):
        return exc.category, exc.impact
    if isinstance(exc, OSError) and exc.errno in _DISK_FULL_ERRNOS:
        return ErrorCategory.HOST, ErrorImpact.BLOCKING
    # ConnectionError/TimeoutError are OSError subclasses: this also catches an
    # internal asyncio timeout on a slow server-side call (really ours) as
    # upstream. Same best-effort trade-off as the name set below.
    if isinstance(exc, (ConnectionError, TimeoutError)):
        return ErrorCategory.UPSTREAM, ErrorImpact.TRANSIENT
    if _TRANSPORT_EXC_NAMES.intersection(klass.__name__ for klass in type(exc).__mro__):
        return ErrorCategory.UPSTREAM, ErrorImpact.TRANSIENT
    if is_cancelled_rpc_error(exc):
        return ErrorCategory.UPSTREAM, ErrorImpact.TRANSIENT
    if is_permission_denied_rpc_error(exc):
        return ErrorCategory.UPSTREAM, ErrorImpact.BENIGN
    return ErrorCategory.UNKNOWN, ErrorImpact.UNKNOWN
