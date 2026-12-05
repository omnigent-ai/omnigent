"""Stable runner identity helpers."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import secrets
import signal
import time
import uuid
from collections.abc import Mapping
from pathlib import Path

RUNNER_ID_ENV_VAR = "OMNIGENT_RUNNER_ID"
ORCHESTRATION_SOURCE_HEADER = "X-Omnigent-Orchestration-Source"
# Proof that a request comes from the runner hosting the session it names. A runner
# token speaks for all of a runner's sessions; this one speaks for one session only.
SESSION_CREDENTIAL_HEADER = "X-Omnigent-Session-Credential"
# Sent by runners that hold session credentials, on the agent-spec fetch.
SESSION_CREDENTIALS_CAPABILITY_HEADER = "X-Omnigent-Session-Credentials"
RUNNER_PARENT_PID_ENV_VAR = "OMNIGENT_RUNNER_PARENT_PID"
# Host-launched runners delegate machine-global stale-process cleanup to the
# host daemon. CLI-local runners leave this unset and retain standalone cleanup.
RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR = "OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP"
# Signal the CLI sends to "adopt" a runner: stop watching the parent
# pid so the runner survives an intentional CLI exit (tmux detach) and
# keeps serving the web UI. SIGUSR1 is unused elsewhere in the runner.
# Some platforms (notably native Windows) do not define SIGUSR1; keep
# imports working there and let callers skip adopt signaling.
RUNNER_ADOPT_SIGNAL: signal.Signals | None = getattr(signal, "SIGUSR1", None)
# Signal the host sends its runners when its terminal hangs up: finish
# in-flight work before exiting on orphaning. ``None`` where undefined.
RUNNER_FINISH_WORK_SIGNAL: signal.Signals | None = getattr(signal, "SIGUSR2", None)
RUNNER_WORKSPACE_ENV_VAR = "OMNIGENT_RUNNER_WORKSPACE"
RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR = "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN"
# Read-end fd of the launcher's handoff pipe carrying the runner's secrets. Absent
# for a manual run, which falls back to the environment variables above.
RUNNER_HANDOFF_FD_ENV_VAR = "OMNIGENT_RUNNER_HANDOFF_FD"
# "1" leaves the runner dumpable for debugging (py-spy, gdb). Logged when set.
RUNNER_DUMPABLE_OPT_OUT_ENV_VAR = "OMNIGENT_RUNNER_ALLOW_DUMPABLE"
# Exit code of a runner whose tunnel the server refused on credentials before
# it ever connected, so the launching host reports a sign-in problem rather
# than a crash. 77 is ``EX_NOPERM`` from sysexits.h.
RUNNER_AUTH_REJECTED_EXIT_CODE = 77
# A host-launched runner uses this bearer for its initial server connection,
# then falls back to its own refreshable auth when the bearer is rejected.
RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR = "OMNIGENT_RUNNER_INITIAL_AUTH_TOKEN"
# Host-launched runners use their binding token to obtain a short-lived,
# owner-scoped server bearer instead of resolving the host user's credentials.
RUNNER_DELEGATED_AUTH_ENV_VAR = "OMNIGENT_RUNNER_DELEGATED_AUTH"
# Replica-routing key the runner stamps on its tunnel handshake so it
# co-locates with the host that launched it (value = that host's host_id). The
# host injects it when spawning the runner; absent for CLI-local runners, which
# then leave routing to the default.
RUNNER_SLICE_KEY_ENV_VAR = "OMNIGENT_RUNNER_SLICE_KEY"
# Canonical harness of the session this runner is being launched for (e.g.
# "claude-native"), stamped by the host from the launch frame so the runner
# can start harness-specific prewarms before session init arrives. Absent
# for CLI-local runners and hosts that predate the stamp.
RUNNER_LAUNCH_HARNESS_ENV_VAR = "OMNIGENT_RUNNER_LAUNCH_HARNESS"
# JSON harness families whose saved MCP preferences apply to this runner launch.
RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR = (
    "OMNIGENT_RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES"
)
# JSON-encoded ordered shell inventory discovered by the host daemon. The
# runner uses this exact snapshot for native wrapper terminal declarations.
RUNNER_INTERACTIVE_SHELLS_ENV_VAR = "OMNIGENT_RUNNER_INTERACTIVE_SHELLS"
# Comma-separated names of the variables the launching CLI forwarded to this
# runner, so env filters further down admit them to harness processes.
RUNNER_SESSION_ENV_NAMES_ENV_VAR = "OMNIGENT_RUNNER_SESSION_ENV_NAMES"
RUNNER_TUNNEL_TOKEN_HEADER = "X-Omnigent-Runner-Tunnel-Token"
# Close reasons the server sends with a 4004 refusal. Each is its own message on the
# runner, so a launcher that skipped the opt-in is not told it is a protocol mismatch.
TOKENLESS_DISABLED_REASON = "tokenless tunnels disabled; send the binding token"
TOKENLESS_NOT_LOOPBACK_REASON = "tokenless tunnel refused: not a loopback peer"
TOKENLESS_TOKEN_BOUND_ID_REASON = "tokenless tunnel refused: token-bound runner id"
TOKENLESS_PROXIED_REASON = "tokenless tunnel refused: forwarded request"
TOKENLESS_LIVE_TOKEN_TUNNEL_REASON = "tokenless tunnel refused: live token tunnel"
RUNNER_ID_MISMATCH_REASON = "runner_id does not match tunnel token"
TOKEN_NOT_AUTHORIZED_REASON = "runner tunnel token is not authorized"
# Close code for a tunnel refused because a live tunnel already holds its runner id.
# Not fatal: the runner retries from its initial backoff.
RUNNER_SLOT_BUSY_CLOSE_CODE = 4009
RUNNER_SLOT_BUSY_REASON = "runner id is held by a live tunnel"
# The nonce and the pid that drew it; a forked child sees another pid and draws its own.
_runner_process_nonce: tuple[int, str] | None = None


def runner_process_nonce() -> str:
    """Return this runner process's random nonce, drawn on first use in each process.

    The tunnel hello and the managed-runner token mint both send it, so the server can
    tell this process from a copy of its binding token. It is never written to env or
    disk, and a forked child (a zygote's runner) draws its own, whichever way it forked.
    """
    global _runner_process_nonce
    pid = os.getpid()
    if _runner_process_nonce is None or _runner_process_nonce[0] != pid:
        _runner_process_nonce = (pid, secrets.token_urlsafe(16))
    return _runner_process_nonce[1]


RUNNER_NONCE_HEADER = "X-Omnigent-Runner-Nonce"
# Set to "1" on a single-user loopback server to accept tokenless runner tunnels, e.g.
# a manual runner started with no binding token. Off by default.
RUNNER_TUNNEL_TOKENLESS_OPT_IN_ENV_VAR = "OMNIGENT_ALLOW_TOKENLESS_RUNNER_TUNNEL"
# Server-side allow-list: the token-derived runner id of the one local runner the
# server accepts. Carries the derived id, never the binding token.
RUNNER_TUNNEL_ALLOWED_RUNNER_ID_ENV_VAR = "OMNIGENT_RUNNER_TUNNEL_ALLOWED_RUNNER_ID"
# The server allow-list variable that held the binding token itself. Still honoured as
# its derived runner id; deprecated, to be removed in the release below.
LEGACY_RUNNER_TUNNEL_TOKEN_ENV_VAR = "OMNIGENT_RUNNER_TUNNEL_TOKEN"
LEGACY_RUNNER_TUNNEL_TOKEN_REMOVAL_RELEASE = "0.26.0"
# Sentinel ``Origin`` header that the project's own non-browser WebSocket
# clients (runner -> server tunnel, host/daemon -> server tunnel,
# terminal-attach) set on their handshakes so the server's CSWSH origin
# guard allows them. Lives here, alongside the tunnel token header,
# because it is part of the same client/server handshake contract and the
# server imports it from this module (server -> runner, not the reverse).
# The non-HTTP scheme is deliberate: a browser computes ``Origin`` from
# the page URL and can never emit this value.
OMNIGENT_INTERNAL_WS_ORIGIN = "omnigent://internal"
# "1" enables per-session workspace isolation so each session
# gets its own subdirectory. Set by shared-host servers; single-user
# CLI flows leave it unset (agent sees the project root directly).
RUNNER_ISOLATE_SESSION_ENV_VAR = "OMNIGENT_RUNNER_ISOLATE_SESSION"

# Set by a launching host for its first-connect watchdog; absent for CLI-local
# runners, which have no host watching them.
RUNNER_CONNECT_MARKER_ENV_VAR = "OMNIGENT_RUNNER_CONNECT_MARKER"
RUNNER_SIGN_IN_PENDING_WAIT_S = 150.0

# Marker env var stamped into every agent-facing environment so any
# process launched inside an Omnigent agent session can detect it is
# running under Omnigent. This is the analog of Claude Code's
# ``CLAUDE_CODE`` / ``CLAUDECODE`` and Codex's ``CODEX``. It is set once
# on the runner process (see :mod:`omnigent.runner._entry`) and inherited
# by harness workers, terminals, and the in-process SDK harnesses. The
# deny-by-default env scrubbers (os_env sandbox, codex CLI, pi CLI) name
# it in their passthrough allowlists so this one marker survives the
# scrub.
OMNIGENT_SESSION_ENV_VAR = "OMNIGENT"
OMNIGENT_SESSION_ENV_VALUE = "1"

# Env vars carrying the runner's control-plane auth secret. The tunnel
# binding token is seeded into the runner process by the launcher and
# reused as the runner-side request auth token, but must never reach a
# spawned child: the agent payload there could use it to impersonate the
# runner. Stripped at every runner→child spawn boundary via
# :func:`strip_runner_auth_secrets`.
RUNNER_AUTH_SECRET_ENV_VARS: frozenset[str] = frozenset(
    {
        RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR,
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
    }
)


def runner_mcp_disabled_servers_active_harnesses(
    env: Mapping[str, str] | None = None,
) -> list[str] | None:
    """Decode the server-owned launch activation; old or malformed stamps apply nothing."""
    source = os.environ if env is None else env
    raw = source.get(RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR)
    if raw is None:
        return None
    try:
        decoded = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(decoded, list) or not all(isinstance(item, str) for item in decoded):
        return None
    from omnigent.mcp_disabled_servers import HARNESS_EXECUTORS

    return [harness for harness in HARNESS_EXECUTORS if harness in decoded]


def touch_connect_marker(env: Mapping[str, str] | None = None) -> None:
    """Mark a host-launched tunnel connect, if configured.

    Reconnects may touch the same file; failure must not block the tunnel.
    """
    source = os.environ if env is None else env
    path = source.get(RUNNER_CONNECT_MARKER_ENV_VAR)
    if not path:
        return
    try:
        Path(path).touch()
    except OSError:
        # A failed touch only affects the host's diagnostic.
        logging.getLogger(__name__).warning(
            "could not touch runner connect marker %s", path, exc_info=True
        )


def sign_in_pending_marker_path(connect_marker: Path) -> Path:
    """Return the bounded startup-state marker for this exact launch."""
    return connect_marker.with_suffix(".sign-in-pending")


def mark_sign_in_pending(runner_id: str, deadline: float | None) -> None:
    """Publish or clear a credential-free startup wait beside the connect marker."""
    configured = os.environ.get(RUNNER_CONNECT_MARKER_ENV_VAR)
    if not configured:
        return
    marker = sign_in_pending_marker_path(Path(configured))
    try:
        if deadline is None:
            marker.unlink(missing_ok=True)
        else:
            marker.write_text(json.dumps({"runner_id": runner_id, "deadline": deadline}))
    except OSError:
        logging.getLogger(__name__).warning(
            "could not update runner sign-in marker", exc_info=True
        )


def runner_sign_in_is_pending(connect_marker: Path, runner_id: str) -> bool:
    """Read an unexpired wait belonging to this unconnected launch, failing closed."""
    try:
        if connect_marker.exists():
            return False
        with sign_in_pending_marker_path(connect_marker).open() as source:
            state = json.loads(source.read(512))
        if not isinstance(state, dict) or state.get("runner_id") != runner_id:
            return False
        deadline = state.get("deadline")
        if isinstance(deadline, bool) or not isinstance(deadline, (int, float)):
            return False
        remaining = deadline - time.monotonic()
        return math.isfinite(remaining) and 0 < remaining <= RUNNER_SIGN_IN_PENDING_WAIT_S
    except (OSError, ValueError, OverflowError):
        return False


def strip_runner_auth_secrets(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of *env* with runner-auth secrets removed.

    Applied at every boundary where the runner spawns a child it does
    not fully trust with its control-plane credentials — harness
    subprocesses and sandboxed tool targets. See
    :data:`RUNNER_AUTH_SECRET_ENV_VARS` for the rationale.

    :param env: Source environment to filter, e.g. ``os.environ`` or a
        merged spawn env dict. Read-only — not mutated.
    :returns: A new dict with every name in
        :data:`RUNNER_AUTH_SECRET_ENV_VARS` removed; all other entries
        preserved unchanged.
    """
    return {key: value for key, value in env.items() if key not in RUNNER_AUTH_SECRET_ENV_VARS}


def get_stable_runner_id() -> str:
    """Return the stable runner id for this local machine.

    Parent processes may set :data:`RUNNER_ID_ENV_VAR` when they
    need child server and runner processes to agree on one id before
    either process touches the on-disk cache. Without that override,
    the id is loaded from ``~/.omnigent/runners/runner_id`` or
    created there on first use.

    :returns: A stable runner id, e.g.
        ``"runner_0123456789abcdef"``.
    :raises RuntimeError: If :data:`RUNNER_ID_ENV_VAR` is set to an
        empty value.
    """
    env_runner_id = os.environ.get(RUNNER_ID_ENV_VAR)
    if env_runner_id is not None:
        runner_id = env_runner_id.strip()
        if not runner_id:
            raise RuntimeError(f"{RUNNER_ID_ENV_VAR} must not be empty")
        return runner_id
    return load_or_create_runner_id(_default_runner_id_path())


def token_bound_runner_id(token: str) -> str:
    """Return the runner id authorized by a tunnel binding token.

    Remote ``run --server`` sessions sit behind an auth proxy.
    Binding the tunnel runner id to a per-run random token prevents
    one authenticated caller from claiming another caller's runner id
    on the same shared server.

    :param token: Secret tunnel binding token, e.g.
        ``"uA6Zz..."``.
    :returns: Deterministic runner id for this token.
    :raises RuntimeError: If *token* is empty.
    """
    stripped = token.strip()
    if not stripped:
        raise RuntimeError("tunnel binding token must not be empty")
    digest = hashlib.sha256(f"omnigent-runner:{stripped}".encode()).hexdigest()
    return f"runner_token_{digest[:32]}"


def load_or_create_runner_id(path: Path) -> str:
    """Load a runner id from *path*, creating one if needed.

    :param path: Path to the runner id cache file, e.g.
        ``Path.home() / ".omnigent" / "runners" / "runner_id"``.
    :returns: The cached or newly-created runner id.
    :raises RuntimeError: If the cache file exists but is empty.
    """
    if path.exists():
        runner_id = path.read_text().strip()
        if not runner_id:
            raise RuntimeError(f"runner id file is empty: {path}")
        return runner_id
    path.parent.mkdir(parents=True, exist_ok=True)
    runner_id = f"runner_{uuid.uuid4().hex}"
    path.write_text(runner_id)
    return runner_id


def _default_runner_id_path() -> Path:
    """Return the default runner id cache path.

    :returns: ``~/.omnigent/runners/runner_id``.
    """
    return Path.home() / ".omnigent" / "runners" / "runner_id"
