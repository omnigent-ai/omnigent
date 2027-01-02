"""Runner FastAPI app — spawns harness subprocesses and dispatches to them.

Per ``designs/RUNNER.md`` §1, the runner owns harness subprocesses.
It resolves the harness type + spawn-env from the agent spec (either
via a spec_resolver callback for in-process use, or via
GET /v1/agents/{id}/contents for out-of-process use).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import errno
import functools
import logging
import math
import os
import shlex
import shutil
import sys
import time
import urllib.parse
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    NamedTuple,
    NotRequired,
    Protocol,
    TypedDict,
    TypeGuard,
)

from omnigent.util.claude_launch_args import (
    claude_legacy_launch_prompt,
    without_claude_session_id_arg,
)
from omnigent.util.http_retry import (
    jittered_retry_delay,
    parse_retry_after,
    wait_out_rate_limits,
)
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    # Type-only import: the runner keeps codex deps out of its runtime import
    # graph (they are imported lazily inside the codex-native helpers).
    from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
    from omnigent.harnesses.codex_native.app_server import (
        CodexAppServerClient,
        CodexNativeAppServer,
    )
    from omnigent.harnesses.codex_native.bridge import CodexNativeBridgeState
    from omnigent.harnesses.opencode_native.app_server import OpenCodeNativeServer
    from omnigent.harnesses.opencode_native.client import OpenCodeClient
    from omnigent.harnesses.opencode_native.forwarder import OpenCodeNativeForwarder
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.inner.sandbox import SandboxPolicy
    from omnigent.inner.terminal import TerminalInstance
    from omnigent.runner.subagent_routing import SubagentRouter
    from omnigent.runner.turn_routing import TurnRouter
    from omnigent.spec.types import MCPServerConfig
    from omnigent.terminals.registry import TerminalRegistry

import click
import httpx
from fastapi.responses import JSONResponse, Response

from omnigent._platform import IS_WINDOWS, resolve_cli_binary
from omnigent.debug_logging import StageTimings, debug_event, runner_primary_session_id
from omnigent.entities.session_resources import (
    SessionResourceView,
    session_resource_view_to_dict,
    terminal_resource_id,
)
from omnigent.errors import (
    SESSION_AGENT_MISSING_MESSAGE,
    ErrorCategory,
    ErrorCode,
    ErrorImpact,
    ErrorPhase,
    OmnigentError,
    RateLimitedError,
)
from omnigent.harness_plugins import native_provider_for_key
from omnigent.host.harness_startup import (
    env_wrapper_chdir,
    env_wrapper_command,
    env_wrapper_environment,
)
from omnigent.inference_config import ModelNotAllowedError
from omnigent.inner._subprocess_lifecycle import to_thread_joined
from omnigent.inner.terminal import build_terminal_os_env_spec, terminal_pane_environment
from omnigent.models.model_override import validate_model_override
from omnigent.native.failure_telemetry import (
    FailureContext,
    exception_code_origin,
    normalize_failure_context,
)
from omnigent.native.native_coding_agents import (
    native_coding_agent_for_harness,
    native_coding_agent_for_terminal_name,
)
from omnigent.native.native_dispatch import resolve_hook
from omnigent.native.permission_modes import without_codex_permission_args
from omnigent.pi_prompt import pi_prompt_args
from omnigent.process_logging import process_log_reference
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    runner_mcp_disabled_servers_active_harnesses,
)
from omnigent.runner.memory_guidance import (
    claude_memory_import_note,
    codex_memory_import_note,
    memory_startup_guidance,
    release_claude_memory_import_offer,
)
from omnigent.runner.resource_registry import (
    ANTIGRAVITY_NATIVE_TERMINAL_ROLE,
    CLAUDE_NATIVE_TERMINAL_ROLE,
    CODEX_NATIVE_TERMINAL_ROLE,
    COPILOT_NATIVE_TERMINAL_ROLE,
    CURSOR_NATIVE_TERMINAL_ROLE,
    DEVIN_NATIVE_TERMINAL_ROLE,
    GENIE_NATIVE_TERMINAL_ROLE,
    GOOSE_NATIVE_TERMINAL_ROLE,
    HERMES_NATIVE_TERMINAL_ROLE,
    KIMI_NATIVE_TERMINAL_ROLE,
    KIRO_NATIVE_TERMINAL_ROLE,
    OMNIGENT_REPL_TERMINAL_ROLE,
    OPENCODE_NATIVE_TERMINAL_ROLE,
    PI_NATIVE_TERMINAL_ROLE,
    QWEN_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
    redacted_terminal_output,
)
from omnigent.runner.session_init_protocol import (
    RunnerSessionInitEnvelope,
)
from omnigent.runner.session_instructions import (
    advance_publication_barrier,
    claim_instructions_publication,
    latest_session_instructions,
    latest_session_skills,
    latest_session_update_instructions,
    remember_given_instructions,
)
from omnigent.runner.transports.ws_tunnel.event_delivery import RunnerEventDispatcher
from omnigent.spec.types import AgentSpec

_logger = logging.getLogger("omnigent.runner.app")

#: Root of the installed ``omnigent`` package, for locating packaged assets
#: (e.g. ``onboarding/agent/skills/``) independently of this module's depth.
_OMNIGENT_PACKAGE_DIR = Path(__file__).resolve().parent.parent.parent

_NATIVE_TERMINAL_START_FAILED_CODE = "native_terminal_start_failed"
_NATIVE_TERMINAL_LIFECYCLE_ERROR_CODES = {
    ErrorCode.SESSION_AGENT_MISSING,
    ErrorCode.SUB_AGENT_UNRESOLVED,
    ErrorCode.WORKSPACE_MISSING,
}

_REPL_TERMINAL_NAME = "tui"
_REPL_TERMINAL_SESSION_KEY = "main"
_NO_BODY_STATUS_CODES = {204, 304}


class _EnsureCommentRelay(Protocol):
    """Callable contract for starting a session's native tool relay."""

    async def __call__(
        self,
        session_id: str,
        *,
        bridge_id: str | None = None,
        explicit_bridge_dir: Path | None = None,
        await_notify: bool = False,
        session_labels: Mapping[str, str] | None = None,
        memory_suppressed: bool | None = None,
    ) -> None:
        pass


def _publish_tmux_target_for_bridge(
    *,
    resource_registry: SessionResourceRegistry,
    session_id: str,
    bridge_id: str,
    terminal_name: str,
    session_key: str,
) -> None:
    """
    Advertise a launched terminal's tmux target to a bridge directory.

    Called from the terminal-launch POST when the caller opts in via
    truthy ``bridge_inject_dir`` in the body. The destination path is
    derived from a server-side bridge id, so a caller can't redirect
    the write.

    The ``claude-native`` harness reads ``tmux.json`` from the derived
    directory and shells out to ``tmux -S <socket> send-keys``. No-op
    if the registry has no live instance for the triple.

    :param resource_registry: Session resource registry that exposes
        the underlying terminal registry.
    :param session_id: Owning session/conversation id.
    :param bridge_id: Opaque bridge id from the session label, e.g.
        ``"bridge_abc123"``.
    :param terminal_name: Terminal spec name, e.g. ``"claude"``.
    :param session_key: Session key, e.g. ``"main"``.
    :returns: None.
    """
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is None:
        return
    instance = terminal_registry.get(session_id, terminal_name, session_key)
    if instance is None or not instance.running:
        return
    # Imported here to avoid pulling Claude-native specifics into the
    # generic runner module's import-time graph.
    from omnigent.harnesses.claude_native.bridge import bridge_dir_for_bridge_id, write_tmux_target

    write_tmux_target(
        bridge_dir_for_bridge_id(bridge_id),
        socket_path=instance.socket_path,
        tmux_target=instance.tmux_target,
    )


def _readvertise_live_claude_tmux_target(
    bridge_dir: Path,
    instance: TerminalInstance,
    *,
    terminal_registry: TerminalRegistry,
    session_id: str,
) -> None:
    """
    Advertise a registered live Claude pane whose ``tmux.json`` is missing or stale.

    Injection can only reach the pane once the advertisement names its socket
    and target. Publication runs through
    :meth:`TerminalRegistry.publish_if_registered`, so a pane closed or
    replaced since the caller's probe never advertises over its successor.
    Failures are logged and leave injection to its existing wait.

    :param bridge_dir: The session's claude-native bridge directory.
    :param instance: The registered, alive ``claude`` pane instance.
    :param terminal_registry: Registry that holds *instance*.
    :param session_id: Owning session/conversation id.
    :returns: None.
    """
    from omnigent.harnesses.claude_native.bridge import read_tmux_target, write_tmux_target

    expected = {"socket_path": str(instance.socket_path), "tmux_target": instance.tmux_target}
    try:
        advertised = read_tmux_target(bridge_dir)
        if advertised == expected:
            return
        published = terminal_registry.publish_if_registered(
            session_id,
            instance.name,
            instance.session_key,
            instance,
            lambda: write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
            ),
        )
        if published:
            _logger.warning(
                "live claude pane had %s tmux advertisement for conv=%s; re-advertised",
                "no" if advertised is None else "a stale",
                session_id,
                extra={"session_id": session_id},
            )
        else:
            _logger.info(
                "claude pane for conv=%s was closed or replaced before re-advertising; skipped",
                session_id,
                extra={"session_id": session_id},
            )
    except Exception:
        _logger.warning(
            "failed to re-advertise claude tmux target for conv=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


# Background transcript-forwarder tasks for host-spawned claude-native and
# codex-native runners, keyed by session id: strong references so they aren't
# garbage-collected mid-run, and the handle for cancelling a session's previous
# forwarder on terminal re-create (else both mirror, double-posting items).
_AUTO_FORWARDER_TASKS: dict[str, asyncio.Task[object]] = {}

# Include the child's 10-second termination grace and forced-exit cleanup.
_AUTO_FORWARDER_CANCEL_TIMEOUT_S = 15.0

# Delegated runner bearers last 30 minutes and refresh five minutes before
# expiry. A one-minute cadence allows several retries without giving the child
# the runner binding token; cached factory calls stay local and cheap.


class _CodexNativeModelOptionsNotReady(RuntimeError):
    """Raised when Codex model options are requested before bridge startup."""


async def _cancel_auto_forwarder_task(session_id: str) -> None:
    """
    Cancel and await the session's registered transcript forwarder, if any.

    Native terminal (re)creation calls this before wiping the bridge's
    forward-cursor state: the claude forwarder is restart-forever and tails
    the transcript file across pane death, so without an explicit cancel
    the surviving task keeps mirroring alongside the newly spawned one and
    every post-recovery record is persisted twice (the server has no dedup
    for external conversation items).

    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :returns: None.
    """
    task = _AUTO_FORWARDER_TASKS.pop(session_id, None)
    if task is None or task.done():
        return
    task.cancel()
    # asyncio.wait absorbs the CancelledError and bounds the wait on a hung cancellation.
    _done, pending = await asyncio.wait({task}, timeout=_AUTO_FORWARDER_CANCEL_TIMEOUT_S)
    if pending:
        _logger.warning(
            "Cancelled transcript forwarder for %s did not finish within %.0fs",
            session_id,
            _AUTO_FORWARDER_CANCEL_TIMEOUT_S,
        )


async def teardown_codex_native_app_server(session_id: str) -> None:
    """
    Tear down a host-spawned codex-native session's app-server subprocess.

    ``DELETE /v1/sessions``, runner shutdown, and the idle pane reaper use
    this helper for full native cleanup. An unexpected auxiliary-TUI exit
    deliberately leaves the app-server running so an active response is not
    cancelled; the next native-terminal ensure can recreate the TUI.

    Cancelling the forwarder closes the app-server via the forwarder's own
    ``finally`` (see :func:`_codex_discover_thread_and_forward`). The captured
    server is also closed if no forwarder adopted it; a replacement registered
    during cancellation keeps its ownership. Without a registered backend, only
    the remembered launch directory is retired.

    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :returns: None.
    """
    app_server = _AUTO_CODEX_APP_SERVERS.get(session_id)
    bridge_dir = _AUTO_CODEX_BRIDGE_DIRS.get(session_id)
    if app_server is None:
        _AUTO_CODEX_BRIDGE_DIRS.pop(session_id, None)
        return
    await _cancel_auto_forwarder_task(session_id)
    registered_server = _AUTO_CODEX_APP_SERVERS.get(session_id)
    if registered_server is app_server:
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)
    # Forwarder cleanup can retire its own backend; a newer launch can reuse its path.
    if (registered_server is None or registered_server is app_server) and (
        _AUTO_CODEX_BRIDGE_DIRS.get(session_id) is bridge_dir
    ):
        _AUTO_CODEX_BRIDGE_DIRS.pop(session_id, None)
    with contextlib.suppress(Exception):
        await app_server.close()


async def teardown_all_codex_native_app_servers() -> None:
    """
    Tear down every host-spawned codex-native app-server on this runner.

    Called from the runner's shutdown path (``_stop_pm``) so a graceful host
    or runner stop — the host SIGTERMs its runners on ``host.stop_runner`` and
    on its own exit — takes the per-session ``codex app-server`` subprocesses
    down with it. Each app-server is spawned ``start_new_session=True`` (its
    own process group), so it is NOT killed by the runner's death; without an
    explicit close here it is reparented to init and lingers as an orphaned
    ``codex`` process. Per-session teardown normally runs on
    ``DELETE /v1/sessions``, but a host stop tears the runner down without
    deleting each session first, so those never fire.

    Iterates a snapshot of the registered session ids and delegates to
    :func:`teardown_codex_native_app_server` (which cancels the forwarder and
    closes the server). Best-effort and idempotent: a session already torn
    down is a no-op.

    :returns: None.
    """
    for session_id in list(_AUTO_CODEX_APP_SERVERS):
        with contextlib.suppress(Exception):
            await teardown_codex_native_app_server(session_id)


async def teardown_opencode_native_server(session_id: str) -> None:
    """Cancel the forwarder and close any remaining server for this session."""
    if session_id not in _AUTO_OPENCODE_SERVERS:
        return
    await _cancel_auto_forwarder_task(session_id)
    leftover_server = _AUTO_OPENCODE_SERVERS.pop(session_id, None)
    if leftover_server is not None:
        with contextlib.suppress(Exception):
            await leftover_server.close()


async def teardown_all_opencode_native_servers() -> None:
    """Close all registered OpenCode servers during runner shutdown, best effort."""
    for session_id in list(_AUTO_OPENCODE_SERVERS):
        with contextlib.suppress(Exception):
            await teardown_opencode_native_server(session_id)


def _register_auto_forwarder_task(session_id: str, task: asyncio.Task[object]) -> None:
    """
    Register a session's transcript-forwarder task in the keyed registry.

    Keeps a strong reference so the task isn't garbage-collected mid-run.
    If a different live task already occupies the slot (a concurrent
    create that slipped past :func:`_cancel_auto_forwarder_task`), it is
    cancelled so a session never runs two forwarders at once.

    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param task: Freshly created forwarder task for this session.
    :returns: None.
    """
    incumbent = _AUTO_FORWARDER_TASKS.get(session_id)
    if incumbent is not None and incumbent is not task:
        incumbent.cancel()
    _AUTO_FORWARDER_TASKS[session_id] = task

    def _evict(done_task: asyncio.Task[object]) -> None:
        """Drop the registry entry unless a successor already replaced it; log the exit."""
        if _AUTO_FORWARDER_TASKS.get(session_id) is done_task:
            del _AUTO_FORWARDER_TASKS[session_id]
        # Obituary: a stopped forwarder takes mirroring, status and the busy
        # signal with it, so no exit path may be silent. ``exception()`` also
        # retrieves the failure (no "Task exception was never retrieved").
        if done_task.cancelled():
            _logger.info(
                "Transcript forwarder task %s cancelled; session=%s",
                done_task.get_name(),
                session_id,
                extra={"session_id": session_id},
            )
        elif (exc := done_task.exception()) is not None:
            _logger.error(
                "Transcript forwarder task %s died; session mirroring is down "
                "until the terminal is recreated; session=%s",
                done_task.get_name(),
                session_id,
                exc_info=exc,
                extra={"session_id": session_id},
            )
        else:
            _logger.warning(
                "Transcript forwarder task %s returned; session mirroring has stopped; session=%s",
                done_task.get_name(),
                session_id,
                extra={"session_id": session_id},
            )

    task.add_done_callback(_evict)


# A parked permission hook re-reads this snapshot when its token lapses, and
# runner bearers refresh minutes before expiry, so a minute keeps it current.
_PERMISSION_HOOK_AUTH_REFRESH_INTERVAL_S = 60.0


async def _refresh_claude_permission_hook_auth(
    *,
    bridge_dir: Path,
    server_url: str,
    auth_token_factory: Callable[[], str | None],
    refresh_interval_s: float = _PERMISSION_HOOK_AUTH_REFRESH_INTERVAL_S,
) -> None:
    """Keep the Claude permission hook's header snapshot on a live bearer.

    The hook subprocess cannot mint a token of its own, so without this a
    prompt that waits past the launch token's lifetime can no longer reach
    the server.

    :param bridge_dir: Owner-only Claude bridge directory.
    :param server_url: Omnigent server receiving permission requests.
    :param auth_token_factory: Refresh-capable runner bearer factory.
    :param refresh_interval_s: Delay between snapshot refreshes.
    """
    from omnigent.cli_auth import databricks_request_headers
    from omnigent.harnesses.claude_native.bridge import (
        permission_hook_generation,
        update_permission_hook_auth_headers,
    )

    last_token: str | None = None
    while True:
        await asyncio.sleep(refresh_interval_s)
        try:
            token = await asyncio.to_thread(auth_token_factory)
            if token and token != last_token:
                headers = databricks_request_headers(server_url, bearer_token=token)
                # Read on the loop before the worker starts: if this refresh is cancelled
                # and its worker resumes after a relaunch, the newer write wins.
                generation = permission_hook_generation(bridge_dir)
                if await asyncio.to_thread(
                    update_permission_hook_auth_headers,
                    bridge_dir,
                    headers,
                    expected_generation=generation,
                ):
                    last_token = token
        except asyncio.CancelledError:
            raise
        except Exception:
            # Keep the last snapshot and retry on the next tick.
            _logger.warning("Could not refresh Claude permission-hook auth", exc_info=True)


# Background tasks that re-pop a still-pending cost-budget approval on a
# terminal client that attaches after the ASK fired. Kept referenced so
# they aren't garbage-collected before they run.
_COST_POPUP_REPOP_TASKS: set[asyncio.Task[object]] = set()

# One-shot readiness observers for runner-owned native terminals. Strong
# references keep the tasks alive after session creation returns.
_TERMINAL_INTERACTIVE_TASKS: set[asyncio.Task[None]] = set()

# Tool-relay starts that follow a Claude terminal launch, kept referenced
# until they finish.
_CLAUDE_RELAY_START_TASKS: set[asyncio.Task[None]] = set()
_TERMINAL_INTERACTIVE_TIMEOUT_S = 180.0
_TERMINAL_INTERACTIVE_POLL_INTERVAL_S = 0.15
# Sign-in may stay open indefinitely; limit its liveness subprocess rate.
_CODEX_LOGIN_EXIT_POLL_INTERVAL_S = 1.0
# How often a starting pane is read for a launcher sign-in prompt.
_CODEX_SIGN_IN_POLL_INTERVAL_S = 2.0
# A starting pane whose liveness probes the host refuses (EAGAIN) this long fails
# with the host's process limit rather than waiting on a pane it can't check.
_CODEX_STARTUP_LIVENESS_REFUSED_LIMIT_S = 30.0

# Background Codex app-server instances for host-spawned codex-native
# runners, kept referenced so they aren't garbage-collected mid-run.
_AUTO_CODEX_APP_SERVERS: dict[str, CodexNativeAppServer] = {}

# Bridge directory of each session's latest Codex launch. For a rotated session it
# differs from the session id's, and the terminal-reuse check reads the app-server's
# stop record there once the server is gone.
_AUTO_CODEX_BRIDGE_DIRS: dict[str, Path] = {}


def codex_native_bridge_dir(session_id: str) -> Path:
    """The bridge directory a session's Codex terminal was launched into.

    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :returns: The directory of the session's latest launch on this runner, else
        the session id's own directory.
    """
    from omnigent.harnesses.codex_native.bridge import bridge_dir_for_bridge_id

    return _AUTO_CODEX_BRIDGE_DIRS.get(session_id) or bridge_dir_for_bridge_id(session_id)


def _codex_backend_key_for_session(
    session_id: str, bridge_state: CodexNativeBridgeState | None
) -> str:
    """Return the registry key of the Codex backend a session's bridge points at.

    A forwarder rotation moves the bridge onto a new session while its app-server and
    forwarder stay registered under the session that launched them.

    :param session_id: Session/conversation id, e.g. ``"conv_new"``.
    :param bridge_state: The session's current bridge state, if any.
    :returns: The launching session's id for a rotated session, else *session_id*.
    """
    if (
        session_id in _AUTO_CODEX_APP_SERVERS
        or bridge_state is None
        or bridge_state.session_id != session_id
    ):
        return session_id
    return next(
        (
            key
            for key, app_server in _AUTO_CODEX_APP_SERVERS.items()
            if app_server.listen_url == bridge_state.socket_path
        ),
        session_id,
    )


# Background OpenCode ``opencode serve`` instances for host-spawned
# opencode-native runners, kept referenced so they aren't garbage-collected
# mid-run (mirrors ``_AUTO_CODEX_APP_SERVERS``).
_AUTO_OPENCODE_SERVERS: dict[str, OpenCodeNativeServer] = {}

# Bound repeated terminal GET miss logs from tight client poll loops.
_TERMINAL_LOOKUP_MISS_LOG_INTERVAL_S = 10.0
_terminal_lookup_miss_log_state: dict[tuple[str, str, str], float] = {}


async def _observe_terminal_interactive(
    *,
    session_id: str,
    terminal_id: str,
    harness: str,
    readiness_signal: str,
    instance: TerminalInstance,
    is_interactive: Callable[[str], bool],
    timeout_s: float = _TERMINAL_INTERACTIVE_TIMEOUT_S,
    poll_interval_s: float = _TERMINAL_INTERACTIVE_POLL_INTERVAL_S,
) -> None:
    """Emit one semantic event when a native TUI can accept a message."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    last_screen: str | None = None
    try:
        while True:
            result = await instance.read()
            screen = result.get("screen")
            if isinstance(screen, str):
                last_screen = screen
            if isinstance(screen, str) and is_interactive(screen):
                _logger.info(
                    "Native terminal became interactive: session=%s harness=%s terminal_id=%s",
                    session_id,
                    harness,
                    terminal_id,
                    extra=debug_event(
                        "terminal_interactive",
                        session_id=session_id,
                        harness=harness,
                        terminal_id=terminal_id,
                        terminal_instance_id=instance.diagnostic_id,
                        readiness_signal=readiness_signal,
                    ),
                )
                return
            if not instance.running:
                raise RuntimeError("terminal stopped before becoming interactive")
            if loop.time() >= deadline:
                raise TimeoutError(f"terminal did not become interactive within {timeout_s:g}s")
            await asyncio.sleep(poll_interval_s)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — observer failure must not fail session creation
        _logger.warning(
            "Native terminal interactivity was not observed: session=%s harness=%s "
            "terminal_id=%s reason=%s",
            session_id,
            harness,
            terminal_id,
            str(exc),
            extra=debug_event(
                "terminal_interactive_unobserved",
                session_id=session_id,
                harness=harness,
                terminal_id=terminal_id,
                terminal_instance_id=instance.diagnostic_id,
                readiness_signal=readiness_signal,
                reason=type(exc).__name__,
                # What held the TUI back (a dialog, an auth error) is otherwise
                # only on the pane.
                terminal_last_output=redacted_terminal_output(last_screen),
            ),
        )


def _schedule_terminal_interactive_observer(
    *,
    session_id: str,
    resource_registry: SessionResourceRegistry,
    terminal_name: str,
    session_key: str,
    harness: str,
    readiness_signal: str,
    is_interactive: Callable[[str], bool],
) -> None:
    """Start a non-blocking readiness observer for a registered terminal."""
    terminal_registry = getattr(resource_registry, "terminal_registry", None)
    if terminal_registry is None:
        return
    instance = terminal_registry.get(session_id, terminal_name, session_key)
    if instance is None:
        _logger.warning(
            "Cannot observe native terminal interactivity: terminal is not registered; "
            "session=%s harness=%s terminal=%s:%s",
            session_id,
            harness,
            terminal_name,
            session_key,
            extra={"session_id": session_id},
        )
        return
    terminal_id = terminal_resource_id(terminal_name, session_key)
    task = asyncio.create_task(
        _observe_terminal_interactive(
            session_id=session_id,
            terminal_id=terminal_id,
            harness=harness,
            readiness_signal=readiness_signal,
            instance=instance,
            is_interactive=is_interactive,
        ),
        name=f"terminal-interactive-{session_id}-{terminal_name}",
    )
    _TERMINAL_INTERACTIVE_TASKS.add(task)
    task.add_done_callback(_TERMINAL_INTERACTIVE_TASKS.discard)


def _terminal_lookup_miss_reason(
    resource_registry: SessionResourceRegistry,
    session_id: str,
    terminal_id: str,
) -> str:
    """
    Explain why a terminal resource lookup returned ``None``.

    Used only for runner diagnostics after
    :meth:`SessionResourceRegistry.get_terminal_resource` has already
    performed the authoritative lookup and tmux liveness probe. The helper
    inspects in-memory registry state without running another tmux command,
    so the log line distinguishes absent resources from terminals that were
    registered but are now marked stopped.

    :param resource_registry: Runner resource registry for the session.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param terminal_id: Terminal resource id, e.g.
        ``"terminal_claude_main"``.
    :returns: Short reason string for logs.
    """
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is None:
        return "terminal_registry_missing"
    entries = terminal_registry.list_for_conversation(session_id)
    if not entries:
        return "session_has_no_registered_terminals"
    registered_ids = [
        terminal_resource_id(entry.terminal_name, entry.session_key) for entry in entries
    ]
    for entry in entries:
        if terminal_resource_id(entry.terminal_name, entry.session_key) != terminal_id:
            continue
        if not entry.instance.running:
            return (
                "terminal_registered_but_not_running "
                f"name={entry.terminal_name!r} session_key={entry.session_key!r} "
                f"socket={entry.instance.socket_path}"
            )
        return (
            "terminal_registered_but_liveness_probe_failed "
            f"name={entry.terminal_name!r} session_key={entry.session_key!r} "
            f"socket={entry.instance.socket_path}"
        )
    return f"terminal_id_not_registered registered_ids={registered_ids!r}"


def _log_terminal_lookup_miss(
    resource_registry: SessionResourceRegistry,
    session_id: str,
    terminal_id: str,
) -> None:
    """
    Log a throttled terminal lookup miss diagnostic.

    Claude/Codex wrapper clients poll terminal GET endpoints while a runner
    starts. Without throttling, an INFO log per poll would flood the runner
    log for the full startup timeout. This emits immediately for each new
    reason and then at most once per interval while the reason persists.

    :param resource_registry: Runner resource registry for the session.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param terminal_id: Terminal resource id, e.g.
        ``"terminal_claude_main"``.
    :returns: None.
    """
    reason = _terminal_lookup_miss_reason(resource_registry, session_id, terminal_id)
    now = time.monotonic()
    key = (session_id, terminal_id, reason)
    last = _terminal_lookup_miss_log_state.get(key)
    if last is not None and now - last < _TERMINAL_LOOKUP_MISS_LOG_INTERVAL_S:
        return
    _terminal_lookup_miss_log_state[key] = now
    _logger.info(
        "Terminal resource lookup miss: session=%s terminal_id=%s reason=%s",
        session_id,
        terminal_id,
        reason,
        extra={"session_id": session_id},
    )


@dataclasses.dataclass(frozen=True)
class _CodexNativeLaunchConfig:
    """
    Persisted launch config needed for runner-owned Codex terminal setup.

    :param workspace: Workspace cwd for the Codex app-server and TUI,
        e.g. ``Path("/Users/me/repo")``.
    :param policy_server_url: Omnigent server URL for the Codex policy hook and
        forwarder, e.g. ``"http://127.0.0.1:8123"``.
    :param terminal_launch_args: User pass-through Codex CLI args, e.g.
        ``["--config", "approval_policy=on-request"]``.
    :param model_override: Persisted model override, e.g.
        ``"gpt-5.4-mini"``.
    :param reported_model: The model the harness last reported running, e.g.
        ``"gpt-5.6-sol"``; ``None`` when none is recorded.
    :param external_session_id: Existing Codex thread id to resume, e.g.
        ``"thread_abc123"``.
    :param fork_source_id: SOURCE conversation id stamped on a forked
        clone (``omnigent.fork.source_id``), used to locate the
        source's ``CODEX_HOME`` when cloning its rollout, e.g.
        ``"conv_source"``. ``None`` when the session is not a fork.
    :param fork_source_external_id: SOURCE Codex thread id stamped on a
        forked clone (``omnigent.fork.source_external_session_id``),
        e.g. ``"019e96aa-..."``. ``None`` when the source had no captured
        thread id (the clone then resumes fresh).
    :param fork_carry_history: ``True`` on a forked clone bound to a
        native target (``omnigent.fork.carry_history``); when no source
        rollout exists to clone (an SDK or cross-family source) the runner
        builds the clone's rollout from the copied Omnigent items instead (see
        ``_ensure_local_codex_resume_rollout``).
    :param bypass_sandbox: ``True`` when the session opted into Codex's
        DANGEROUS full-bypass stance (``omnigent.codex_native.bypass_sandbox``
        label == ``"1"``). The runner then launches the ``--remote`` TUI with
        ``--dangerously-bypass-approvals-and-sandbox`` and aligns the
        app-server threads (no approval prompts, no command sandbox). Default
        ``False``. See issue #657.
    :param plan_mode: ``True`` when the session's
        ``omnigent.codex_native.collaboration_mode`` label is ``"plan"``, e.g.
        armed on the New Session screen. The launched thread is then switched
        into Plan mode before web turns can reach it. Default ``False``.
    :param auto_harness: ``True`` when the session started in Smart Routing's
        auto-harness mode (``omnigent.routing.auto_harness`` label or a
        ``harness_override`` of ``"auto"``), so the router may re-route its
        spawns onto the Claude family. Only then are the routed-spawn developer
        instructions installed, which is the only cross-family framing — a
        pinned session's spawns stay on codex.
    :param routing_enabled: ``True`` when the session launched with Smart
        Routing on (pinned or auto-harness). Gates the first-message
        turn-routing endpoint, whose advertisement in turn gates the
        ``UserPromptSubmit`` routing hook; the extended model catalog a routed
        turn may need; and the spawn-routing endpoint, whose advertisement
        gates the generated ``spawn_agent`` hook and the routed-spawn tool
        pre-approvals a routed spawn cannot run without.
    :param turn_routing: ``True`` when the first-message turn-routing endpoint
        still has work to do. False on a session something already routed —
        a web create that pinned the model before the pane launched — so the
        ``UserPromptSubmit`` hook is never registered and no prompt is held.
    :param reasoning_effort: Persisted per-session effort, e.g. ``"ultra"``,
        pinned into the private ``config.toml`` at launch so the thread (and
        the TUI footer) start at it instead of the shared config's default.
        ``None`` leaves Codex's configured effort in place.
    :param bridge_id: Id from the session's ``omnigent.codex_native.bridge_id``
        label, e.g. ``"conv_old"``, naming the bridge directory the executor
        reads. A session the forwarder rotated onto carries the original
        session's id here. ``None`` when unlabelled: the bridge is then keyed
        by the session id.
    """

    workspace: Path
    policy_server_url: str
    terminal_launch_args: list[str] | None
    model_override: str | None
    external_session_id: str | None
    fork_source_id: str | None
    fork_source_external_id: str | None
    fork_carry_history: bool
    bypass_sandbox: bool
    plan_mode: bool = False
    auto_harness: bool = False
    routing_enabled: bool = False
    turn_routing: bool = False
    reasoning_effort: str | None = None
    bridge_id: str | None = None
    #: The session is a child whose replies its parent receives, so one-time user
    #: offers are left to top-level sessions.
    has_parent: bool = False
    reported_model: str | None = None


@dataclasses.dataclass(frozen=True)
class _PiNativeLaunchConfig:
    """
    Persisted launch config read from a session snapshot for native terminals.

    A generic session-snapshot reader shared by the pi-native and
    cursor-native launch paths (workspace + terminal_launch_args +
    model_override). Each path consumes the subset it needs: pi-native
    uses ``model_override`` as ``--model`` (overrides the spec's pinned
    model); cursor-native does the same.

    :param workspace: Workspace cwd for the native TUI.
    :param server_url: Omnigent server URL for the extension/forwarder.
    :param terminal_launch_args: User pass-through native CLI args.
    :param external_session_id: Existing external session id, when captured by
        the extension.
    :param fork_source_external_id: SOURCE Pi session id stamped on a forked
        clone (``omnigent.fork.source_external_session_id``); consulted only
        when the clone has no native session of its own yet.
    :param fork_carry_history: ``True`` on a forked clone bound to a native
        target (``omnigent.fork.carry_history``); when no source session
        exists to clone, the clone's session is rebuilt from its OWN copied
        Omnigent items (see :func:`_auto_create_pi_terminal`). Also consumed by
        the cursor-native launch to replay prior turns as a text preamble on
        the first message.
    :param model_override: Persisted per-session ``/model`` override, e.g.
        ``"claude-4.6-sonnet-medium"``; ``None`` when unset. Consumed by the
        cursor-native launch (``--model``) and by pi-native as the model
        selection threaded into the launch.
    :param reasoning_effort: Persisted per-session effort, e.g. ``"high"``.
        Consumed by the pi-native launch as ``--thinking``; ``None`` leaves
        Pi's model default in place.
    :param native_usage_baseline: Server-recorded own-session tokens for Pi
        restarts that lost their local bridge state; absent on older servers.
    """

    workspace: Path
    server_url: str
    terminal_launch_args: list[str] | None
    external_session_id: str | None
    fork_source_id: str | None = None
    fork_source_external_id: str | None = None
    fork_carry_history: bool = False
    model_override: str | None = None
    reasoning_effort: str | None = None
    native_usage_baseline: dict[str, int | float] | None = None


@dataclasses.dataclass(frozen=True)
class _KiroNativeLaunchConfig:
    """Persisted launch config needed for runner-owned Kiro terminal setup."""

    workspace: Path
    terminal_launch_args: list[str] | None
    external_session_id: str | None
    model_override: str | None = None


class _NativeRouterLaunch(NamedTuple):
    """What a native launch site needs back from the router start.

    :param advertised_dir: Directory to point the harness's hooks at, or
        ``None`` when no endpoint is running.
    :param router: The handle to hand back to
        :func:`_shutdown_session_router_async`, so a delayed teardown from
        this launch cannot close a router a re-create has since installed.
    """

    advertised_dir: Path | None
    router: SubagentRouter | None


def _start_subagent_router_for_native_session(
    session_id: str,
    *,
    bridge_dir: Path,
    harness: str,
    server_client: httpx.AsyncClient | None,
    routing_enabled: bool,
    auto_harness: bool,
) -> _NativeRouterLaunch:
    """Start the subagent-routing endpoint for a native session.

    Native harnesses enforce routing through hooks configured at terminal
    launch, so the endpoint has to be live (and advertised in the bridge
    dir the hooks read) before the CLI starts.

    Installed for Smart Routing sessions only, on both families: a plain
    session launches like a plain one, with no loopback server, no bearer
    token on disk and no spawn hook on its argv. On the codex family the
    advertisement additionally turns on a generated ``hooks.json`` and the
    routed-spawn tool pre-approvals — which is why a pinned Smart Routing
    codex session needs it too: without them its spawn tools are neither
    gated nor pre-approved, so the spawn stalls on an approval prompt
    nobody is watching. See ``ensure_session_router_quietly``.

    :param session_id: Session/conversation identifier.
    :param bridge_dir: Session bridge directory the hooks discover.
    :param harness: Harness the router is being installed for; logged on
        failure.
    :param server_client: Runner→server client the relay forwards on.
    :param routing_enabled: Whether the session launched with Smart Routing
        on. The gate on both families. Stamped at create, so a plain
        session stays plain even if the gear's subagent-routing toggle is
        flipped mid-session.
    :param auto_harness: Whether Smart Routing also owns this session's
        harness, so its spawns may cross families. Not required for the
        endpoint; it decides what the router may offer.
    :returns: The advertisement directory to point hooks at (``None`` when
        the endpoint could not start) paired with the router handle.
    """
    from omnigent.runner.subagent_routing import (
        SessionRoutingClass,
        ensure_session_router_quietly,
    )

    router = ensure_session_router_quietly(
        session_id,
        bridge_dir=bridge_dir,
        server_client=server_client,
        harness=harness,
        routing_class=SessionRoutingClass(
            routing_enabled=routing_enabled,
            auto_harness=auto_harness,
        ),
    )
    return _NativeRouterLaunch(bridge_dir if router is not None else None, router)


def _start_turn_router_for_native_session(
    session_id: str,
    *,
    bridge_dir: Path,
    harness: str,
    server_client: httpx.AsyncClient | None,
    turn_routing: bool,
) -> TurnRouter | None:
    """Start the first-message turn-routing endpoint for a native session.

    Installed only for a session whose first prompt still has to be routed.
    The advertisement it writes is also the switch the harness launch reads to
    decide whether to register the ``UserPromptSubmit`` routing hook at all,
    so a session that will never route pays no round trip — neither one with
    routing off, nor one a web create already routed before the pane launched.

    :param session_id: Session/conversation identifier.
    :param bridge_dir: Session bridge directory the hook discovers.
    :param harness: Harness the endpoint is being installed for.
    :param server_client: Runner→server client the relay forwards on, and
        the replay delivers through.
    :param turn_routing: Whether this session still needs first-message
        routing (:class:`~omnigent.runner.subagent_routing.SessionRoutingClass`).
    :returns: The router handle, or ``None`` when nothing is left to route
        for this session or the endpoint could not start.
    """
    from omnigent.runner.turn_routing import ensure_session_turn_router

    return ensure_session_turn_router(
        session_id,
        bridge_dir=bridge_dir,
        server_client=server_client,
        harness=harness,
        routing_enabled=turn_routing,
    )


def _recover_pending_turn_replay(
    session_id: str,
    *,
    bridge_dir: Path,
    server_client: httpx.AsyncClient | None,
) -> None:
    """Redeliver a routed prompt a previous launch blocked but never replayed.

    Fire-and-forget and best effort: no pending record (the normal case) is
    a no-op, and a recovery that cannot run must never fail a launch.

    :param session_id: Session/conversation identifier.
    :param bridge_dir: Session bridge directory holding the pending record.
    :param server_client: Runner→server client the prompt is delivered on.
    :returns: None.
    """
    from omnigent.runner.turn_routing import schedule_pending_replay_recovery

    try:
        schedule_pending_replay_recovery(
            session_id,
            bridge_dir=bridge_dir,
            server_client=server_client,
        )
    except Exception:  # a recovery must not take the launch down
        _logger.warning(
            "turn-routing replay recovery could not start for session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )


async def _shutdown_session_turn_router_async(
    session_id: str, router: TurnRouter | None = None
) -> None:
    """Tear down a session's turn-routing endpoint off the event loop.

    :param session_id: Session/conversation identifier.
    :param router: Handle this launch started, so a late teardown cannot
        close the endpoint a re-created terminal has since installed.
    :returns: None.
    """
    from omnigent.runner.turn_routing import shutdown_session_turn_router

    await asyncio.to_thread(shutdown_session_turn_router, session_id, router)


async def _shutdown_session_router_async(
    session_id: str, router: SubagentRouter | None = None
) -> None:
    """Tear down a session's subagent-routing endpoint off the event loop.

    ``shutdown_session_router`` joins the router's serving thread, so
    calling it inline would block the loop for up to the shutdown poll
    interval. A session with no router is a no-op.

    :param session_id: Session/conversation identifier.
    :param router: Handle this launch started. Passing it scopes the
        teardown to that router, so a forwarder whose ``finally`` runs
        after a terminal re-create does not close the new session's live
        endpoint.
    :returns: None.
    """
    from omnigent.runner.subagent_routing import shutdown_session_router

    await asyncio.to_thread(shutdown_session_router, session_id, router)


def _registered_session_routers(
    session_id: str,
) -> tuple[SubagentRouter | None, TurnRouter | None]:
    """
    Return the routers already serving *session_id*, before a launch acquires its own.

    ``ensure_session_router*`` hand back a registered router instead of starting one,
    so a launch that fails must not release a router it merely reused: another
    terminal of the session is still served by it.

    :param session_id: Session/conversation identifier.
    :returns: The registered subagent and turn routers, each ``None`` when absent.
    """
    from omnigent.runner import subagent_routing, turn_routing  # noqa: FlagLocalImports

    return subagent_routing._session_routers.get(session_id), turn_routing._session_routers.get(
        session_id
    )


async def _release_unowned_claude_launch_routers(
    session_id: str,
    subagent_router: SubagentRouter | None,
    turn_router: TurnRouter | None,
    launch_error: BaseException,
) -> None:
    """
    Release the routers a Claude launch started when it fails before a forwarder owns them.

    A ``None`` handle is skipped: passing it to a shutdown helper would close
    whichever router is registered for the session now. Callers pass ``None``
    for a router the launch reused (see :func:`_registered_session_routers`).

    :param session_id: Session/conversation identifier.
    :param subagent_router: Subagent router this launch started, or ``None``.
    :param turn_router: Turn router this launch started, or ``None``.
    :param launch_error: The failure that stopped the launch; the caller re-raises it.
    :returns: None.
    :raises asyncio.CancelledError: If a cleanup was cancelled, after the other
        router is released, chained to *launch_error*.
    """
    cleanups: list[Coroutine[Any, Any, None]] = []
    if subagent_router is not None:
        cleanups.append(_shutdown_session_router_async(session_id, subagent_router))
    if turn_router is not None:
        cleanups.append(_shutdown_session_turn_router_async(session_id, turn_router))
    cancelled: asyncio.CancelledError | None = None
    for cleanup in cleanups:
        try:
            await cleanup
        except asyncio.CancelledError as exc:
            # Release the other router before honoring the cancellation.
            cancelled = exc
        except Exception:  # keep the launch failure as the error.
            _logger.warning(
                "Router cleanup failed after a Claude launch failed: session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
    if cancelled is not None:
        raise cancelled from launch_error


def _required_runner_env(name: str) -> str:
    """
    Return a required runner environment variable.

    :param name: Environment variable name, e.g. ``"RUNNER_SERVER_URL"``.
    :returns: Non-empty environment variable value.
    :raises RuntimeError: If the variable is missing or empty.
    """
    value = os.environ.get(name)
    if value is None or not value:
        raise RuntimeError(f"{name} must be set for runner-owned Codex terminals.")
    return value


def _runner_workspace_dir() -> str:
    """
    Resolve the runner's workspace for a native-terminal launch.

    ``OMNIGENT_RUNNER_WORKSPACE`` is authoritative. The process cwd is only a
    fallback for in-process setups that never export it, and reading it can
    itself fail: a session whose worktree was removed under the runner makes
    ``Path.cwd()`` raise ``FileNotFoundError``. So cwd is consulted only when
    the variable is absent, and its failure is reported as the missing-workspace
    condition it is rather than an opaque ``[Errno 2]`` from ``os.getcwd()``.

    :returns: Absolute workspace path used as the terminal's cwd.
    :raises RuntimeError: If neither the variable nor the process cwd resolves.
    """
    workspace = os.environ.get("OMNIGENT_RUNNER_WORKSPACE")
    if workspace:
        return workspace
    try:
        return str(Path.cwd())
    except OSError as exc:
        raise RuntimeError(
            "Cannot resolve a workspace for the native terminal: "
            "OMNIGENT_RUNNER_WORKSPACE is unset and the runner's working "
            "directory no longer exists."
        ) from exc


def _claude_session_workspace(session_workspace: str | None) -> Path:
    """Resolve and validate the session workspace without an eager cwd lookup."""
    raw = session_workspace or os.environ.get("OMNIGENT_RUNNER_WORKSPACE")
    try:
        workspace = Path(raw).expanduser() if raw else Path.cwd()
        workspace = workspace.absolute()
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise OmnigentError(
            "The session workspace is no longer available.", code=ErrorCode.WORKSPACE_MISSING
        ) from exc
    if not workspace.is_dir():
        raise OmnigentError(
            "The session workspace is not a directory.", code=ErrorCode.WORKSPACE_MISSING
        )
    return workspace


def _codex_session_workspace(session_workspace: str | None) -> Path:
    """
    Resolve the cwd for a runner-owned Codex terminal.

    Mirrors :func:`_auto_create_claude_terminal`'s workspace
    resolution and the per-session filesystem registry
    (``_resolve_session_fs_registry``): the server-stored session
    ``workspace`` wins (it holds the git-worktree path for worktree
    sessions, or the repo root otherwise), falling back to the
    runner's ``OMNIGENT_RUNNER_WORKSPACE``.

    Deliberately does NOT consult ``ResolvedSpec.workdir`` — in the
    out-of-process runner that is the agent-bundle extraction dir
    (``runner-specs-<id>/ag_<id>-v<ver>``), not the repo, so using it
    stranded Codex in a temp dir with no ``.git`` (and ignored the
    worktree entirely).

    Normalizes the chosen value with ``strip().expanduser().resolve()``,
    matching the runner entrypoint's ``_runner_workspace_from_env`` and the
    per-session filesystem registry's ``Path(...).resolve()`` so a padded or
    ``~``-prefixed value can't yield a non-existent cwd or diverge from the
    path the Files panel watches.

    :param session_workspace: The session's ``workspace`` from
        ``GET /v1/sessions/{id}``, e.g.
        ``"/Users/me/repo-worktrees/feature-x"``. ``None`` when the
        snapshot omits it.
    :returns: Workspace path for the terminal cwd.
    :raises RuntimeError: If no workspace is available (neither the
        session snapshot nor ``OMNIGENT_RUNNER_WORKSPACE``).
    """
    raw = session_workspace or _required_runner_env("OMNIGENT_RUNNER_WORKSPACE")
    return Path(raw.strip()).expanduser().resolve()


def _pi_session_workspace(session_workspace: str | None) -> Path:
    """
    Resolve the cwd for a runner-owned Pi terminal.

    :param session_workspace: Session ``workspace`` from the server snapshot.
    :returns: Workspace path for the terminal cwd.
    """
    raw = session_workspace or _required_runner_env("OMNIGENT_RUNNER_WORKSPACE")
    return Path(raw.strip()).expanduser().resolve()


def _kiro_session_workspace(session_workspace: str | None) -> Path:
    """Resolve the cwd for a runner-owned Kiro terminal."""
    raw = session_workspace or _required_runner_env("OMNIGENT_RUNNER_WORKSPACE")
    return Path(raw.strip()).expanduser().resolve()


# A runner->server ``GET /v1/sessions/<id>`` launch-config read can time out
# under load. Left un-retried it fails Codex terminal launch, ensure, and the
# next turn from one blip; a bounded retry rides it out (the read is idempotent)
# before surfacing a server-attributed hard error, so persistent cases fail loud.
# Slow reads take 10-15 s. A shorter timeout makes every retry time out, and makes
# the single-attempt launch metadata reads below fall back to their defaults.
_LAUNCH_CONFIG_FETCH_TIMEOUT_S = 20.0
_LAUNCH_CONFIG_FETCH_ATTEMPTS = 3
_LAUNCH_CONFIG_FETCH_BACKOFF_BASE_S = 0.5
_LAUNCH_CONFIG_FETCH_BACKOFF_CAP_S = 4.0
_LAUNCH_CONFIG_RETRY_MAX_DELAY_S = 10.0
_LAUNCH_CONFIG_RETRYABLE_STATUS = frozenset({500, 502, 503, 504})
# A rate-limited read waits for the limit to lift, honoring Retry-After, for up to
# this long in all, across the timeout/5xx retries. The server gives the runner 10 s
# to answer a terminal ensure, and the launch after the read takes a few more seconds.
_LAUNCH_CONFIG_RATE_LIMIT_BUDGET_S = 5.0
# The read's clock for that budget; tests replace it to step time.
_launch_config_clock = time.monotonic


def _is_upstream_cancelled_launch_response(response: httpx.Response) -> bool:
    """Recognize the server's retryable backing-call cancellation envelope."""
    if response.status_code != 499:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    if not isinstance(payload, dict):
        return False
    error = payload.get("error")
    return isinstance(error, dict) and error.get("code") == ErrorCode.UPSTREAM_CANCELLED


def _launch_config_fetch_is_transient(exc: httpx.HTTPError) -> bool:
    """Whether a launch-config fetch HTTP error is a transient, retryable condition.

    :param exc: The ``httpx`` error raised by the snapshot GET.
    :returns: ``True`` for read/connect/protocol failures that a retry may
        clear (the deployed ``httpx.ReadTimeout`` among them); ``False`` for
        anything else, which is surfaced immediately.
    """
    return isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.ReadError,
            httpx.WriteError,
            httpx.RemoteProtocolError,
        ),
    )


async def _launch_config_retry_sleep(delay: float) -> None:
    """Sleep between launch-config fetch attempts (patched to a no-op in tests)."""
    await asyncio.sleep(delay)


# Metadata reads need stored-row fields only: skip the transcript page, liveness,
# usage, and the live-status probe of the very runner making the read.
# Older servers ignore unknown query params, so a newer runner against an older
# server keeps working.
_SESSION_METADATA_PARAMS: dict[str, str] = {
    "include_items": "false",
    "include_liveness": "false",
    "include_usage": "false",
    "include_live_status": "false",
}


async def _fetch_native_launch_snapshot(
    *,
    server_client: httpx.AsyncClient | None,
    session_id: str,
    runtime_label: str,
) -> dict[str, Any]:
    """Fetch and validate a session snapshot for a native-terminal launch config.

    Reads ``GET /v1/sessions/<id>`` and returns the parsed snapshot object.
    A transient runner->server condition (a read/connect timeout, or a
    ``500``/``502``/``503``/``504``) is retried with bounded exponential
    backoff and jitter, honoring bounded ``Retry-After`` hints, so one blip
    under load does not tear through native terminal
    launch, ensure, and the next turn. A ``429`` is waited out for up to
    ``_LAUNCH_CONFIG_RATE_LIMIT_BUDGET_S`` in all, with its ``Retry-After`` as the
    floor. A persistent transient failure, a 5xx,
    or a malformed body raises a server-attributed ``OmnigentError`` so
    startup-reliability signals count it as a platform fault.

    :param server_client: Runner's Omnigent server HTTP client.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param runtime_label: Human-readable harness name for error text, e.g.
        ``"Codex"``.
    :returns: The snapshot mapping.
    :raises OmnigentError: Server-attributed (blocking, harness setup) when
        retries are exhausted, the server returns a 5xx, or the body is not a
        JSON object; ``RATE_LIMITED`` when a rate limit outlasts its wait.
    :raises RuntimeError: If the client is missing, or on a client-side 4xx
        or non-transient transport error.
    """
    if server_client is None:
        raise RuntimeError(
            f"server_client is required for runner-owned {runtime_label} terminals."
        )
    path = f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}"
    rate_limit_deadline = _launch_config_clock() + _LAUNCH_CONFIG_RATE_LIMIT_BUDGET_S
    resp: httpx.Response | None = None
    for attempt in range(1, _LAUNCH_CONFIG_FETCH_ATTEMPTS + 1):
        last_attempt = attempt == _LAUNCH_CONFIG_FETCH_ATTEMPTS
        resp = None
        try:
            resp = await wait_out_rate_limits(
                functools.partial(
                    server_client.get,
                    path,
                    params=_SESSION_METADATA_PARAMS,
                    timeout=_LAUNCH_CONFIG_FETCH_TIMEOUT_S,
                ),
                budget_s=max(0.0, rate_limit_deadline - _launch_config_clock()),
            )
        except httpx.HTTPError as exc:
            transient = _launch_config_fetch_is_transient(exc)
            if last_attempt or not transient:
                message = f"Could not fetch {runtime_label} launch config for {session_id!r}."
                # Exhausted timeouts/disconnects mean our server never answered.
                if transient:
                    raise OmnigentError(
                        message,
                        category=ErrorCategory.SERVER,
                        impact=ErrorImpact.BLOCKING,
                        phase=ErrorPhase.HARNESS_SETUP,
                    ) from exc
                raise RuntimeError(message) from exc
            retry_reason = type(exc).__name__
        else:
            if resp.status_code == 200:
                break
            if resp.status_code == 429:
                raise RateLimitedError(
                    f"Could not fetch {runtime_label} launch config for {session_id!r}: "
                    "rate limited by the server.",
                    retry_after_s=parse_retry_after(resp.headers.get("retry-after")),
                    phase=ErrorPhase.HARNESS_SETUP,
                )
            retryable_status = (
                resp.status_code in _LAUNCH_CONFIG_RETRYABLE_STATUS
                or _is_upstream_cancelled_launch_response(resp)
            )
            if last_attempt or not retryable_status:
                message = (
                    f"Could not fetch {runtime_label} launch config for {session_id!r}: "
                    f"GET /v1/sessions returned {resp.status_code}."
                )
                if resp.status_code >= 500 or retryable_status:
                    raise OmnigentError(
                        message,
                        category=ErrorCategory.SERVER,
                        impact=ErrorImpact.BLOCKING,
                        phase=ErrorPhase.HARNESS_SETUP,
                    )
                raise RuntimeError(message)
            retry_reason = f"HTTP {resp.status_code}"
        backoff = min(
            _LAUNCH_CONFIG_FETCH_BACKOFF_BASE_S * (2 ** (attempt - 1)),
            _LAUNCH_CONFIG_FETCH_BACKOFF_CAP_S,
        )
        delay = jittered_retry_delay(
            resp, backoff=backoff, max_delay=_LAUNCH_CONFIG_RETRY_MAX_DELAY_S
        )
        if delay is None:
            assert resp is not None
            raise OmnigentError(
                f"Could not fetch {runtime_label} launch config for {session_id!r}: "
                f"GET /v1/sessions returned {resp.status_code}.",
                category=ErrorCategory.SERVER,
                impact=ErrorImpact.BLOCKING,
                phase=ErrorPhase.HARNESS_SETUP,
            )
        _logger.warning(
            "Transient %s launch-config fetch failure: %s (attempt %d/%d) for "
            "session=%s; retrying in %.2fs",
            runtime_label,
            retry_reason,
            attempt,
            _LAUNCH_CONFIG_FETCH_ATTEMPTS,
            session_id,
            delay,
            extra={"session_id": session_id},
        )
        await _launch_config_retry_sleep(delay)
    assert resp is not None  # loop either broke on 200 or raised
    try:
        snapshot = resp.json()
    except ValueError as exc:
        raise OmnigentError(
            f"Could not fetch {runtime_label} launch config for {session_id!r}: invalid JSON.",
            category=ErrorCategory.SERVER,
            impact=ErrorImpact.BLOCKING,
            phase=ErrorPhase.HARNESS_SETUP,
        ) from exc
    if not isinstance(snapshot, dict):
        raise OmnigentError(
            f"Could not fetch {runtime_label} launch config for {session_id!r}: "
            "snapshot was not a JSON object.",
            category=ErrorCategory.SERVER,
            impact=ErrorImpact.BLOCKING,
            phase=ErrorPhase.HARNESS_SETUP,
        )
    return snapshot


def _factory_launch_args(snapshot: dict[str, Any], harness: str) -> list[str] | None:
    """Apply the role policy only to sessions carrying role approval labels."""
    from omnigent.stores.conversation_store import (
        PROJECT_IDENTITY_LABEL_KEY,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    )

    labels = snapshot.get("labels")
    launch_args = snapshot.get("terminal_launch_args")
    if not isinstance(labels, dict) or not (
        PROJECT_IDENTITY_LABEL_KEY in labels or ROLE_APPROVAL_REQUIRED_LABEL_KEY in labels
    ):
        return launch_args

    from omnigent.factory.role_launch import role_session_permission_args

    return role_session_permission_args(harness, labels, launch_args)


async def _kiro_native_launch_config(
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
) -> _KiroNativeLaunchConfig:
    """Fetch and validate persisted Kiro launch config for a session."""
    snapshot = await _fetch_native_launch_snapshot(
        server_client=server_client,
        session_id=session_id,
        runtime_label="Kiro",
    )
    terminal_launch_args = _factory_launch_args(snapshot, "kiro-native")
    if terminal_launch_args is not None and not (
        isinstance(terminal_launch_args, list)
        and all(isinstance(arg, str) for arg in terminal_launch_args)
    ):
        raise RuntimeError(f"Invalid terminal_launch_args for Kiro session {session_id!r}.")
    session_workspace = snapshot.get("workspace")
    if session_workspace is not None and (
        not isinstance(session_workspace, str) or not session_workspace
    ):
        raise RuntimeError(f"Invalid workspace for Kiro session {session_id!r}.")
    external_session_id = snapshot.get("external_session_id")
    if external_session_id is not None and (
        not isinstance(external_session_id, str) or not external_session_id.strip()
    ):
        raise RuntimeError(f"Invalid external_session_id for Kiro session {session_id!r}.")
    model_override = snapshot.get("model_override")
    if model_override is not None:
        if not isinstance(model_override, str) or not model_override:
            raise RuntimeError(f"Invalid model_override for Kiro session {session_id!r}.")
        try:
            model_override = validate_model_override(model_override)
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid model_override for Kiro session {session_id!r}: {exc}"
            ) from exc
    return _KiroNativeLaunchConfig(
        workspace=_kiro_session_workspace(session_workspace),
        terminal_launch_args=terminal_launch_args,
        external_session_id=external_session_id.strip()
        if isinstance(external_session_id, str)
        else None,
        model_override=model_override if isinstance(model_override, str) else None,
    )


async def _pi_native_launch_config(
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
    harness: str = "pi-native",
) -> _PiNativeLaunchConfig:
    """
    Fetch and validate a session's persisted native-terminal launch config.

    Shared by the pi-native and cursor-native launch paths.

    :param session_id: Session/conversation id.
    :param server_client: Runner Omnigent server client.
    :returns: Parsed launch config.
    """
    snapshot = await _fetch_native_launch_snapshot(
        server_client=server_client,
        session_id=session_id,
        runtime_label="Pi",
    )
    terminal_launch_args = _factory_launch_args(snapshot, harness)
    if terminal_launch_args is not None and not (
        isinstance(terminal_launch_args, list)
        and all(isinstance(arg, str) for arg in terminal_launch_args)
    ):
        raise RuntimeError(f"Invalid terminal_launch_args for Pi session {session_id!r}.")
    external_session_id = snapshot.get("external_session_id")
    if external_session_id is not None and (
        not isinstance(external_session_id, str) or not external_session_id
    ):
        raise RuntimeError(f"Invalid external_session_id for Pi session {session_id!r}.")
    session_workspace = snapshot.get("workspace")
    if session_workspace is not None and (
        not isinstance(session_workspace, str) or not session_workspace
    ):
        raise RuntimeError(f"Invalid workspace for Pi session {session_id!r}.")
    # Fork directives stamped on a clone at fork time. Only consulted when the
    # clone has no external_session_id of its own yet (see the fork branches in
    # _auto_create_pi_terminal); inert otherwise. Mirrors the codex-native and
    # claude-native launch-config fork handling.
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        FORK_SOURCE_LABEL_KEY,
    )

    fork_source_id: str | None = None
    fork_source_external_id: str | None = None
    fork_carry_history = False
    labels = snapshot.get("labels")
    if isinstance(labels, dict):
        _fsi = labels.get(FORK_SOURCE_LABEL_KEY)
        if isinstance(_fsi, str) and _fsi:
            fork_source_id = _fsi
        _fse = labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY)
        if isinstance(_fse, str) and _fse:
            fork_source_external_id = _fse
        fork_carry_history = labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"
    model_override = snapshot.get("model_override")
    if model_override is not None:
        if not isinstance(model_override, str) or not model_override:
            raise RuntimeError(f"Invalid model_override for session {session_id!r}.")
        try:
            model_override = validate_model_override(model_override)
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid model_override for session {session_id!r}: {exc}"
            ) from exc
    reasoning_effort = snapshot.get("reasoning_effort")
    baseline = snapshot.get("native_usage_baseline")
    usage_fields = (
        "cumulative_input_tokens",
        "cumulative_output_tokens",
        "cumulative_cache_read_input_tokens",
    )
    native_usage_baseline: dict[str, int | float] | None = (
        {key: int(baseline[key]) for key in usage_fields}
        if isinstance(baseline, dict)
        and all(type(baseline.get(key)) is int and baseline[key] >= 0 for key in usage_fields)
        else None
    )
    if native_usage_baseline is not None and isinstance(baseline, dict):
        cost = baseline.get("cumulative_cost_usd")
        if (
            isinstance(cost, (int, float))
            and not isinstance(cost, bool)
            and math.isfinite(cost)
            and cost >= 0
        ):
            native_usage_baseline["cumulative_cost_usd"] = cost
    return _PiNativeLaunchConfig(
        workspace=_pi_session_workspace(session_workspace),
        server_url=os.environ.get("RUNNER_SERVER_URL", "http://localhost:6767").rstrip("/"),
        terminal_launch_args=terminal_launch_args,
        external_session_id=external_session_id,
        fork_source_id=fork_source_id,
        fork_source_external_id=fork_source_external_id,
        fork_carry_history=fork_carry_history,
        model_override=model_override,
        reasoning_effort=reasoning_effort
        if isinstance(reasoning_effort, str) and reasoning_effort
        else None,
        native_usage_baseline=native_usage_baseline,
    )


async def _codex_native_launch_config(
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
    session_init: RunnerSessionInitEnvelope | None = None,
    auto_compact_window: int | None = None,
    auto_compact_disabled: bool = False,
) -> _CodexNativeLaunchConfig:
    """
    Load and validate persisted Codex launch config for a session.

    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param server_client: Runner Omnigent server client.
    :param session_init: Current initialization metadata. Missing or incomplete
        metadata falls back to the session endpoint for older servers.
    :returns: Parsed launch config.
    :raises RuntimeError: If the session snapshot or required runner env is
        unavailable.
    """
    launch_fields = {
        "workspace",
        "terminal_launch_args",
        "model_override",
        "external_session_id",
        "reasoning_effort",
        "labels",
        "harness_override",
        "cost_control_mode_override",
    }
    # Older envelopes can omit fields that default to None during parsing.
    # Only explicit values, including nulls, replace the legacy config read.
    if session_init is not None and launch_fields <= session_init.snapshot.model_fields_set:
        snapshot = session_init.snapshot.model_dump(mode="json")
    else:
        snapshot = await _fetch_native_launch_snapshot(
            server_client=server_client,
            session_id=session_id,
            runtime_label="Codex",
        )
    terminal_launch_args = _factory_launch_args(snapshot, "codex-native")
    if terminal_launch_args is not None and not (
        isinstance(terminal_launch_args, list)
        and all(isinstance(arg, str) for arg in terminal_launch_args)
    ):
        raise RuntimeError(f"Invalid terminal_launch_args for Codex session {session_id!r}.")
    model_override = snapshot.get("model_override")
    if model_override is not None:
        if not isinstance(model_override, str) or not model_override:
            raise RuntimeError(f"Invalid model_override for Codex session {session_id!r}.")
        # Defense-in-depth: re-validate the persisted override at the runner
        # boundary so a value that somehow bypassed server-side validation
        # can never reach the Codex ``config.toml`` / ``--model`` argv as
        # shell- or TOML-shaped input.
        try:
            validate_model_override(model_override)
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid model_override for Codex session {session_id!r}: {exc}"
            ) from exc
    external_session_id = snapshot.get("external_session_id")
    if external_session_id is not None and (
        not isinstance(external_session_id, str) or not external_session_id
    ):
        raise RuntimeError(f"Invalid external_session_id for Codex session {session_id!r}.")
    from omnigent.harnesses.codex_native.app_server import (
        _configured_app_server_command,
        codex_auto_compact_launch_args,
    )
    from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_ID_LABEL_KEY
    from omnigent.stores.conversation_store import auto_compact_window_for_launch
    from omnigent.util.reasoning_effort import CODEX_NATIVE_EFFORTS, validate_effort

    reasoning_effort = snapshot.get("reasoning_effort")
    if reasoning_effort is not None:
        try:
            reasoning_effort = validate_effort(reasoning_effort, "codex", CODEX_NATIVE_EFFORTS)
        except ValueError:
            # An effort codex cannot take must not sink the launch: keep the
            # configured default, as the per-turn override does.
            _logger.warning(
                "Ignoring unsupported reasoning_effort %r for Codex session %s",
                reasoning_effort,
                session_id,
                extra={"session_id": session_id},
            )
            reasoning_effort = None
    # The session's stored workspace is the worktree path for worktree
    # sessions (set by _create_session_worktree), or the repo root
    # otherwise. Use it as the Codex terminal cwd so worktree sessions
    # land in the worktree, matching claude-native and the Files panel.
    session_workspace = snapshot.get("workspace")
    if session_workspace is not None and (
        not isinstance(session_workspace, str) or not session_workspace
    ):
        raise RuntimeError(f"Invalid workspace for Codex session {session_id!r}.")
    # Fork directives stamped on a clone at fork time. Only consulted when
    # the clone has no external_session_id of its own yet (see the
    # fork-source branch in _auto_create_codex_terminal); inert otherwise.
    from omnigent.runner.subagent_routing import routing_class_from_snapshot
    from omnigent.stores.conversation_store import (
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
        CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        FORK_SOURCE_LABEL_KEY,
    )

    fork_source_id: str | None = None
    fork_source_external_id: str | None = None
    fork_carry_history = False
    bridge_id: str | None = None
    _harness_override = snapshot.get("harness_override")
    _cost_control = snapshot.get("cost_control_mode_override")
    # DANGEROUS opt-in: full approval/sandbox bypass, stored as a plain
    # conversation label ("1" to enable). Read here so the runner applies
    # it at launch; any other value (incl. absent) leaves the normal stance.
    bypass_sandbox = False
    plan_mode = False
    labels = snapshot.get("labels")
    if isinstance(labels, dict):
        _fsi = labels.get(FORK_SOURCE_LABEL_KEY)
        if isinstance(_fsi, str) and _fsi:
            fork_source_id = _fsi
        _fse = labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY)
        if isinstance(_fse, str) and _fse:
            fork_source_external_id = _fse
        fork_carry_history = labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"
        bypass_sandbox = labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1"
        plan_mode = labels.get(CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY) == "plan"
        # The executor reads this label's bridge directory, so launch into it too.
        _bid = labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY)
        if isinstance(_bid, str) and _bid:
            bridge_id = _bid
    # One derivation of the session's Smart Routing class, shared with the SDK
    # codex path, so "pinned" and "auto-harness" mean the same on both.
    routing_class = routing_class_from_snapshot(
        cost_control_mode=_cost_control if isinstance(_cost_control, str) else None,
        harness_override=_harness_override if isinstance(_harness_override, str) else None,
        labels=labels if isinstance(labels, dict) else None,
    )
    window = auto_compact_window_for_launch(
        labels if isinstance(labels, dict) else None,
        requested_window=auto_compact_window,
        requested_off=auto_compact_disabled,
    )
    # The configured wrapper's args precede the generated overrides, so an explicit limit
    # there wins.
    configured_app_server_args = _configured_app_server_command()[1:] if window is not None else ()
    return _CodexNativeLaunchConfig(
        workspace=_codex_session_workspace(session_workspace),
        policy_server_url=_required_runner_env("RUNNER_SERVER_URL"),
        terminal_launch_args=codex_auto_compact_launch_args(
            terminal_launch_args,
            window,
            configured_args=configured_app_server_args,
        ),
        model_override=model_override,
        external_session_id=external_session_id,
        fork_source_id=fork_source_id,
        fork_source_external_id=fork_source_external_id,
        fork_carry_history=fork_carry_history,
        bypass_sandbox=bypass_sandbox,
        plan_mode=plan_mode,
        auto_harness=routing_class.auto_harness,
        routing_enabled=routing_class.routing_enabled,
        turn_routing=routing_class.turn_routing,
        reasoning_effort=reasoning_effort,
        bridge_id=bridge_id,
        has_parent=bool(snapshot.get("parent_session_id")),
        reported_model=_snapshot_reported_model(snapshot),
    )


@dataclasses.dataclass(frozen=True)
class _OpenCodeNativeLaunchConfig:
    """
    Persisted launch config for runner-owned OpenCode terminals.

    :param workspace: Workspace cwd for ``opencode serve`` and the TUI.
    :param policy_server_url: Omnigent server URL for the forwarder.
    :param terminal_launch_args: User pass-through OpenCode CLI args.
    :param model_override: Persisted model override, or ``None``.
    :param external_session_id: Existing OpenCode session id to resume.
    :param fork_carry_history: ``True`` on a forked clone whose prior
        transcript should be seeded as a text preamble
        (``omnigent.fork.carry_history``); opencode has no native session to
        clone, so the runner rehydrates from the copied Omnigent transcript.
    :param fork_source_id: Source Omnigent conversation id of a forked clone.
    :param fork_source_external_id: Source OpenCode session id, stamped only
        for untruncated same-harness forks.
    """

    workspace: Path
    policy_server_url: str
    terminal_launch_args: list[str] | None
    model_override: str | None
    external_session_id: str | None
    fork_carry_history: bool = False
    fork_source_id: str | None = None
    fork_source_external_id: str | None = None


async def _opencode_native_launch_config(
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
) -> _OpenCodeNativeLaunchConfig:
    """
    Fetch and validate persisted OpenCode launch config for a session.

    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param server_client: Runner Omnigent server client.
    :returns: Parsed launch config.
    :raises RuntimeError: If the snapshot or required runner env is missing.
    """
    snapshot = await _fetch_native_launch_snapshot(
        server_client=server_client,
        session_id=session_id,
        runtime_label="OpenCode",
    )
    terminal_launch_args = _factory_launch_args(snapshot, "opencode-native")
    if terminal_launch_args is not None and not (
        isinstance(terminal_launch_args, list)
        and all(isinstance(arg, str) for arg in terminal_launch_args)
    ):
        raise RuntimeError(f"Invalid terminal_launch_args for OpenCode session {session_id!r}.")
    model_override = snapshot.get("model_override")
    if model_override is not None:
        if not isinstance(model_override, str) or not model_override:
            raise RuntimeError(f"Invalid model_override for OpenCode session {session_id!r}.")
        try:
            validate_model_override(model_override)
        except ValueError as exc:
            raise RuntimeError(
                f"Invalid model_override for OpenCode session {session_id!r}: {exc}"
            ) from exc
    external_session_id = snapshot.get("external_session_id")
    if external_session_id is not None and (
        not isinstance(external_session_id, str) or not external_session_id
    ):
        raise RuntimeError(f"Invalid external_session_id for OpenCode session {session_id!r}.")
    session_workspace = snapshot.get("workspace")
    if session_workspace is not None and (
        not isinstance(session_workspace, str) or not session_workspace
    ):
        raise RuntimeError(f"Invalid workspace for OpenCode session {session_id!r}.")
    # Fork directives are only consulted while the clone has no OpenCode
    # session of its own (see _prepare_opencode_native_fork).
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        FORK_SOURCE_LABEL_KEY,
    )

    labels = snapshot.get("labels")
    fork_carry_history = False
    fork_source_id: str | None = None
    fork_source_external_id: str | None = None
    if isinstance(labels, dict):
        fork_carry_history = labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"
        source_id = labels.get(FORK_SOURCE_LABEL_KEY)
        if isinstance(source_id, str) and source_id:
            fork_source_id = source_id
        source_external = labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY)
        if isinstance(source_external, str) and source_external:
            fork_source_external_id = source_external
    return _OpenCodeNativeLaunchConfig(
        workspace=_codex_session_workspace(session_workspace),
        policy_server_url=_required_runner_env("RUNNER_SERVER_URL"),
        terminal_launch_args=terminal_launch_args,
        model_override=model_override,
        external_session_id=external_session_id,
        fork_carry_history=fork_carry_history,
        fork_source_id=fork_source_id,
        fork_source_external_id=fork_source_external_id,
    )


def _prepare_opencode_native_fork(
    launch_config: _OpenCodeNativeLaunchConfig,
    *,
    bridge_dir: Path,
    workspace: str,
) -> str | None:
    """
    Stage a same-harness native fork before the clone's server starts.

    Copies the source conversation's OpenCode DB into *bridge_dir* so the
    clone's ``opencode serve`` can fork the source session. Only an unbound
    clone whose source ran opencode in the same workspace qualifies; every
    other case returns ``None`` and the launch falls back to the preamble.

    :param launch_config: The clone's launch config.
    :param bridge_dir: The clone's bridge directory.
    :param workspace: The clone's workspace path.
    :returns: The source OpenCode session id to fork, or ``None``.
    """
    from omnigent.harnesses.opencode_native.bridge import (
        bridge_dir_for_bridge_id,
        copy_opencode_database_for_fork,
        opencode_db_path_for_bridge_dir,
        read_bridge_state,
    )

    source_conversation = launch_config.fork_source_id
    source_session = launch_config.fork_source_external_id
    if (
        launch_config.external_session_id is not None
        or not launch_config.fork_carry_history
        or not source_conversation
        or not source_session
        or not source_session.startswith("ses_")
    ):
        return None
    source_bridge_dir = bridge_dir_for_bridge_id(source_conversation)
    source_state = read_bridge_state(source_bridge_dir)
    # A forked session inherits the parent's directory, so only fork in place.
    if source_state is not None and source_state.workspace not in (None, workspace):
        return None
    # A relaunch before the clone recorded its own session id finds the earlier
    # copy in place; re-copying would delete the turns run on it since the fork.
    if opencode_db_path_for_bridge_dir(bridge_dir).exists():
        return source_session
    if not copy_opencode_database_for_fork(source_bridge_dir, bridge_dir):
        return None
    return source_session


async def _resolve_opencode_session(
    *,
    client: OpenCodeClient,
    launch_config: _OpenCodeNativeLaunchConfig,
    omnigent_session_id: str,
    workspace: str,
    server_client: httpx.AsyncClient | None,
    fork_source_session_id: str | None,
    fresh: bool = False,
) -> str:
    """
    Resume, fork, or create the conversation's OpenCode session.

    Order: resume the persisted session; else fork the staged source session;
    else create a session that asks for every permission and, for a lost
    session or a forked clone, seed the Omnigent transcript as context.

    :param client: Client bound to the conversation's ``opencode serve``.
    :param launch_config: The conversation's launch config.
    :param omnigent_session_id: Omnigent conversation id.
    :param workspace: Workspace directory for a new session.
    :param server_client: Runner Omnigent server client (transcript source).
    :param fork_source_session_id: Source session staged by
        :func:`_prepare_opencode_native_fork`, or ``None``.
    :param fresh: ``True`` for ``/clear``: always create an unseeded session.
    :returns: The OpenCode session id to attach.
    """
    from omnigent.harnesses.opencode_native.client import OpenCodeClientError
    from omnigent.harnesses.opencode_native.provider import ASK_ALL_PERMISSIONS

    resume_lost_history = False
    if not fresh and launch_config.external_session_id is not None:
        existing = await client.get_session(launch_config.external_session_id)
        if existing is not None:
            return existing.id
        resume_lost_history = True
    if not fresh and fork_source_session_id is not None:
        try:
            forked = await client.fork(fork_source_session_id, before=None)
        except (OpenCodeClientError, httpx.HTTPError):
            _logger.warning(
                "opencode fork: native fork of %s failed for %s; using transcript preamble",
                fork_source_session_id,
                omnigent_session_id,
                exc_info=True,
                extra={"session_id": omnigent_session_id},
            )
        else:
            return forked.id
    permissions: list[dict[str, object]] = [dict(rule) for rule in ASK_ALL_PERMISSIONS]
    created = await client.create_session(
        title=f"omnigent:{omnigent_session_id}",
        directory=workspace,
        permissions=permissions,
        metadata={"omnigent_conversation": omnigent_session_id},
    )
    if not fresh and (resume_lost_history or launch_config.fork_carry_history):
        await _rehydrate_opencode_session_from_transcript(
            opencode_client=client,
            opencode_session_id=created.id,
            omnigent_session_id=omnigent_session_id,
            server_client=server_client,
        )
    return created.id


# Root ``opencode`` flags the runner owns: auto-approval would bypass policy,
# and server/session selection would detach the TUI from the per-session server.
_OPENCODE_TUI_DROPPED_FLAGS = frozenset({"--auto", "--standalone", "--continue", "-c"})
_OPENCODE_TUI_DROPPED_VALUE_FLAGS = frozenset({"--server", "--session", "-s"})


def _sanitize_opencode_tui_args(args: Sequence[str]) -> list[str]:
    """
    Drop user pass-through TUI flags that conflict with the runner-owned server.

    :param args: User ``terminal_launch_args``, e.g. ``["--auto", "--prompt", "hi"]``.
    :returns: The args with conflicting flags (and their values) removed.
    """
    kept: list[str] = []
    skip_value = False
    for arg in args:
        if skip_value:
            skip_value = False
            continue
        name, has_value, _ = arg.partition("=")
        if name in _OPENCODE_TUI_DROPPED_FLAGS:
            continue
        if name in _OPENCODE_TUI_DROPPED_VALUE_FLAGS:
            skip_value = not has_value
            continue
        kept.append(arg)
    return kept


async def _auto_create_opencode_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
    server_client: httpx.AsyncClient | None = None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    fresh: bool = False,
) -> SessionResourceView:
    """
    Auto-create an OpenCode terminal for an opencode-native session.

    Boots a per-conversation ``opencode serve --stdio``, resumes, forks, or
    creates the OpenCode session, persists bridge state and
    ``external_session_id``, starts the SSE forwarder, then registers the
    ``opencode --server <url> --session <id>`` TUI as a streamable terminal.

    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param resource_registry: Registry used to launch the terminal.
    :param publish_event: Per-session SSE emitter for the new terminal.
    :param agent_spec: Optional resolved agent spec (os_env + model).
    :param server_client: Runner Omnigent server HTTP client.
    :param ensure_comment_relay: Callback that starts the Omnigent builtin-tool
        relay for this session's bridge dir. ``None`` skips the relay.
    :param fresh: ``True`` for ``/clear``: start an empty session and skip
        resume, fork, and transcript seeding.
    :returns: The created terminal resource view.
    """
    from omnigent.harnesses.opencode_native.app_server import (
        OpenCodeNativeServer,
        build_tui_command,
        opencode_terminal_env,
    )
    from omnigent.harnesses.opencode_native.bridge import (
        OpenCodeNativeBridgeState,
        clear_bridge_state,
        connect_env_provider_keys,
        prepare_bridge_dir,
        restore_user_api_keys,
        seed_opencode_auth,
        seeded_provider_ids,
        write_bridge_state,
        write_opencode_policy_plugin,
        write_relay_bridge_config,
    )
    from omnigent.harnesses.opencode_native.forwarder import OpenCodeNativeForwarder
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.onboarding.opencode_auth import user_opencode_credentials

    launch_config = await _opencode_native_launch_config(
        session_id=session_id,
        server_client=server_client,
    )
    workspace = str(launch_config.workspace)
    bridge_dir = prepare_bridge_dir(session_id)
    # Seed the token the shared ``serve-mcp`` reads at boot (idempotent) so the
    # Omnigent builtin-tool relay (wired below) can start. Safe to call before
    # the relay; ``start_tool_relay`` mints its own relay token in
    # ``tool_relay.json``.
    write_relay_bridge_config(bridge_dir)
    # Cancel any surviving forwarder first so its teardown closes the OLD
    # server, then clear stale bridge state so web injection waits for the
    # new launch's URL/session instead of a dead one.
    await _cancel_auto_forwarder_task(session_id)
    leftover = _AUTO_OPENCODE_SERVERS.pop(session_id, None)
    if leftover is not None:
        with contextlib.suppress(Exception):
            await leftover.close()
    await to_thread_joined(clear_bridge_state, bridge_dir)

    model_override = launch_config.model_override or _opencode_native_model_from_spec(agent_spec)
    # executor.variant pins the bundle's own model, so a session/CLI override drops it.
    spec_variant = (
        None if launch_config.model_override else _opencode_native_variant_from_spec(agent_spec)
    )
    spec_model = model_override
    # opencode reads providers, MCP, plugins and permissions only from its config
    # file, so always write the per-session opencode.json before the server boots.
    from omnigent.harnesses.opencode_native.bridge import xdg_config_home_for_bridge_dir
    from omnigent.harnesses.opencode_native.provider import (
        build_opencode_config,
        build_opencode_mcp_block,
        build_opencode_omnigent_mcp_server,
        managed_connect_opencode_config,
        maybe_merge_user_provider_config,
        resolve_bound_opencode_gateway,
        resolve_databricks_gateway,
        write_opencode_instructions,
        write_opencode_provider_config,
    )

    # Synthesize the per-session v2 opencode.json: providers/model, MCP servers,
    # plugins, instructions, and an ask-all permission ruleset so every tool call
    # raises permission.asked for the forwarder's policy gate.
    xdg_config_home = xdg_config_home_for_bridge_dir(bridge_dir)
    managed_opencode_broker_cmd: str | None = None
    extra_providers: dict[str, dict[str, object]] = {}
    plugin_paths: list[str] = []
    # A spec/CLI-selected gateway wins first, exactly as claude/codex/pi resolve the
    # spec provider before their broker fallback; the ucode config is the last resort.
    opencode_spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    gateway = await asyncio.to_thread(
        resolve_bound_opencode_gateway,
        model=model_override,
        auth=opencode_spec.executor.auth if opencode_spec is not None else None,
    )
    if gateway is None:
        gateway = resolve_databricks_gateway(
            _opencode_native_profile_from_spec(agent_spec), model_id=model_override
        )
    if gateway is not None:
        model_override = gateway.qualified_model
    else:
        # Managed connect host: reuse ucode's providers with an Omnigent-owned v2
        # auth plugin that mints per request via the broker command. Offloaded to a
        # thread because it may run ``ucode configure`` on first launch.
        managed_config = await asyncio.to_thread(
            managed_connect_opencode_config, xdg_config_home, bridge_dir
        )
        if managed_config:
            from omnigent.host.databricks_credential import (
                _read_sidecar,
                _sidecar_path,
                broker_token_command,
            )

            _oc_sidecar = _read_sidecar(_sidecar_path())
            managed_opencode_broker_cmd = (
                broker_token_command(_oc_sidecar["workspace_host"]) if _oc_sidecar else None
            )
            if managed_opencode_broker_cmd:
                providers = managed_config.get("providers")
                if isinstance(providers, dict):
                    extra_providers = providers
                managed_plugins = managed_config.get("plugins")
                if isinstance(managed_plugins, list):
                    plugin_paths.extend(p for p in managed_plugins if isinstance(p, str))
                pinned = managed_config.get("model")
                if isinstance(pinned, str):
                    if model_override and model_override != pinned:
                        _logger.info(
                            "opencode managed connect: replacing requested model %r with the "
                            "ucode-pinned served model %r (the workspace gateway is the only "
                            "provider on this host).",
                            model_override,
                            pinned,
                        )
                    model_override = pinned
            else:
                _logger.warning(
                    "opencode managed connect: ucode config resolved but no broker command "
                    "(sidecar missing/mismatched); leaving opencode on its own login."
                )

    # MCP: the Omnigent builtin-tool relay (only when it will be started below, so
    # serve-mcp finds tool_relay.json) plus the agent's own declared servers.
    mcp_servers = build_opencode_mcp_block(_opencode_native_mcp_servers_from_spec(agent_spec))
    if server_client is not None and ensure_comment_relay is not None:
        mcp_servers.update(build_opencode_omnigent_mcp_server(bridge_dir))

    # The policy plugin gates REQUEST (TUI-typed prompts) and TOOL_RESULT phases the
    # permission.asked path cannot reach; coordinates come from the OMNIGENT_* env.
    policy_env: dict[str, str] = {}
    if managed_opencode_broker_cmd:
        # The ucode auth plugin runs ``ucode auth-token``, which mints from this command.
        policy_env["DATABRICKS_BEARER_COMMAND"] = managed_opencode_broker_cmd
    runner_server_url = os.environ.get("RUNNER_SERVER_URL")
    if server_client is not None and runner_server_url:
        plugin_paths.append(str(write_opencode_policy_plugin(bridge_dir)))
        policy_env["OMNIGENT_POLICY_URL"] = runner_server_url
        policy_env["OMNIGENT_SESSION_ID"] = session_id
        # The plugin re-reads tool_relay.json per call, picking up the relay once it starts.
        from omnigent.harnesses.claude_native.bridge import _TOOL_RELAY_FILE

        policy_env["OMNIGENT_RELAY_FILE"] = str(bridge_dir / _TOOL_RELAY_FILE)
        # Fallback routing headers for calls made before the relay starts. The
        # headers carry a bearer, so they go in a 0600 file and only its path is
        # exported. Environment variables are inherited by the agent's shell and
        # can be printed into transcripts.
        from omnigent.harnesses.opencode_native.bridge import write_opencode_policy_headers

        # The agent's shell runs as the runner's uid, so it can read the 0600 headers
        # file too. With OMNIGENT_OPENCODE_POLICY_RELAY_ONLY=1 no bearer is written and
        # the plugin denies any policy call the relay cannot carry. Off by default:
        # calls made before the relay starts are refused.
        if os.environ.get("OMNIGENT_OPENCODE_POLICY_RELAY_ONLY", "").strip() == "1":
            write_opencode_policy_headers(bridge_dir, None)
            policy_env["OMNIGENT_POLICY_REQUIRE_RELAY"] = "1"
            _logger.info("opencode policy plugin: relay only, no fallback bearer provisioned")
        else:
            from omnigent.runner._entry import _make_auth_token_factory

            _policy_factory = await asyncio.to_thread(_make_auth_token_factory)
            _policy_token = (
                await asyncio.to_thread(_policy_factory) if _policy_factory is not None else None
            )
            _policy_headers: dict[str, str] | None = None
            if _policy_token:
                from omnigent.cli_auth import databricks_request_headers

                _policy_headers = databricks_request_headers(
                    runner_server_url, bearer_token=_policy_token
                )
            headers_file = write_opencode_policy_headers(bridge_dir, _policy_headers)
            # Export the path only when headers exist: the plugin fails closed on a
            # provisioned file it cannot read, so an unset path must mean "no credentials".
            if _policy_headers:
                policy_env["OMNIGENT_POLICY_HEADERS_FILE"] = str(headers_file)

    # opencode 2.0 ignores config ``instructions``; the per-session global AGENTS.md is read.
    agents_md = _opencode_session_instructions_from_spec(agent_spec)
    if (session_instructions := latest_session_instructions(session_id)) is not None:
        agents_md = "\n\n".join(part for part in (agents_md, session_instructions) if part)
    instructions_path = write_opencode_instructions(xdg_config_home, agents_md)
    config = build_opencode_config(
        model=model_override,
        gateway=gateway,
        mcp_servers=mcp_servers,
        plugin_paths=plugin_paths,
        instructions=str(instructions_path) if instructions_path is not None else None,
        extra_providers=extra_providers,
    )
    # The per-session XDG_CONFIG_HOME hides the user's global config; carry over
    # providers, the default model, and plugins, but never ambient user MCP
    # servers. The agent spec plus the Omnigent relay above are the complete
    # task-scoped tool allowlist for this bridge-owned session.
    config = maybe_merge_user_provider_config(config, include_user_mcp_servers=False)
    # The variant pins the bundle's model, or the configured default when the bundle
    # names none; a gateway or managed-connect model that replaced it drops the pin.
    if spec_variant and model_override == spec_model:
        base_model = model_override or config.get("model")
        model_override = _pin_opencode_variant(
            base_model if isinstance(base_model, str) else None,
            spec_variant,
            session_id=session_id,
        )
        if model_override and config.get("model") == base_model:
            config["model"] = model_override
    write_opencode_provider_config(
        xdg_config_home,
        config,
        client_surface=resource_registry.client_surface(session_id),
    )

    # Use one snapshot for OpenCode's auth.json import and the fresh DB restore.
    credentials = await asyncio.to_thread(user_opencode_credentials)
    await to_thread_joined(seed_opencode_auth, bridge_dir, auth=credentials.auth)

    # Start the Omnigent builtin-tool relay BEFORE opencode boots, so
    # ``tool_relay.json`` exists when opencode launches the ``serve-mcp`` MCP
    # server and lists its tools (the sys_*/load_skill/web_fetch surface). The
    # relay POSTs each call back through the Omnigent server (policy enforced).
    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )

    # A forked clone copies the source conversation's DB before its own server
    # opens it, so the source session can be forked natively.
    # The snapshot copies a whole SQLite DB, so it runs off the event loop.
    fork_source_session_id = (
        None
        if fresh
        else await asyncio.to_thread(
            _prepare_opencode_native_fork,
            launch_config,
            bridge_dir=bridge_dir,
            workspace=workspace,
        )
    )
    server = OpenCodeNativeServer(
        bridge_dir=bridge_dir,
        workspace=launch_config.workspace,
        extra_env=policy_env or None,
        session_id=session_id,
    )
    await server.start()
    _AUTO_OPENCODE_SERVERS[session_id] = server

    try:
        client = server.client()
        try:
            # A fresh per-session DB skips the seeded auth.json import, so restore the
            # user's API keys (best effort). Keep it before the env keys: connect/key
            # 404s on a fresh server until the restore's GET /api/integration ran.
            session_credentials: frozenset[str] | None = None
            try:
                session_credentials = await restore_user_api_keys(
                    client, api_keys=credentials.api_keys
                )
            except Exception:
                _logger.warning(
                    "opencode launch: API key restore failed for %s",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
            # Keys that live only in the runner's environment reach the per-session
            # server through its integration API (best effort). They skip integrations
            # the session holds, so an OAuth-only provider (not copied) can use one.
            stored_ids = (
                await asyncio.to_thread(seeded_provider_ids, bridge_dir)
                if session_credentials is None
                else session_credentials
            )
            try:
                await connect_env_provider_keys(client, stored=stored_ids)
            except Exception:
                _logger.warning(
                    "opencode launch: env provider key hand-off failed for %s",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
            opencode_session_id = await _resolve_opencode_session(
                client=client,
                launch_config=launch_config,
                omnigent_session_id=session_id,
                workspace=workspace,
                server_client=server_client,
                fork_source_session_id=fork_source_session_id,
                fresh=fresh,
            )
            # Persist a newly created or forked session id so a relaunch resumes it.
            if (
                server_client is not None
                and opencode_session_id != launch_config.external_session_id
            ):
                with contextlib.suppress(httpx.HTTPError):
                    await server_client.patch(
                        f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                        json={"external_session_id": opencode_session_id},
                        params={"include_usage": "false"},
                        timeout=10.0,
                    )
        finally:
            await client.aclose()

        # Joined: a cancelled launch must not publish state after its server closes.
        await to_thread_joined(
            write_bridge_state,
            bridge_dir,
            OpenCodeNativeBridgeState(
                session_id=session_id,
                server_base_url=server.base_url,
                opencode_session_id=opencode_session_id,
                auth_secret=server.auth_secret,
                xdg_data_home=str(server.xdg_data_home),
                xdg_config_home=str(server.xdg_config_home),
                model_override=model_override,
                workspace=workspace,
                server_pid=server.process.pid if server.process is not None else None,
                server_start_id=getattr(server, "process_start_id", None),
            ),
        )
    except BaseException:
        # Include cancellation; remove ownership before closing so a close failure
        # cannot leave a stale entry or replace the startup error.
        _AUTO_OPENCODE_SERVERS.pop(session_id, None)
        with contextlib.suppress(Exception):
            await server.close()
        raise

    # Start the SSE forwarder in the background so session creation never
    # blocks on it. The forwarder owns its OpenCode client for the stream
    # lifetime; ``server_client`` is the runner's Omnigent client. The
    # supervisor closes the ``opencode serve`` subprocess when forwarding
    # ends (cancelled on session teardown), mirroring the codex forwarder's
    # ``finally`` — else one server orphans per session.
    if server_client is not None:
        forwarder = OpenCodeNativeForwarder(
            session_id=session_id,
            opencode_session_id=opencode_session_id,
            opencode_client=server.client(),
            server_client=server_client,
            bridge_dir=bridge_dir,
            workspace=workspace,
            # Route OpenCode permission requests through the SAME server-side
            # policy/approval gate codex-native uses. Without this the
            # forwarder would fall back to its fail-closed ``reject`` default
            # and deny every tool; with it, policy decides and an ``ask``
            # parks a human approval card server-side.
            policy_evaluator=_build_opencode_policy_evaluator(
                server_client=server_client,
                conversation_id=session_id,
            ),
        )
        forwarder_task = asyncio.create_task(
            _supervise_opencode_forwarder(session_id, server, forwarder),
            name=f"opencode-forwarder-{session_id}",
        )
        _register_auto_forwarder_task(session_id, forwarder_task)

    tui_argv = build_tui_command(
        server.opencode_path,
        base_url=server.base_url,
        session_id=opencode_session_id,
        workspace=workspace,
        extra_args=_sanitize_opencode_tui_args(launch_config.terminal_launch_args or ()),
    )
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    try:
        terminal_view = await resource_registry.launch_auxiliary_terminal(
            session_id=session_id,
            terminal_name="opencode",
            session_key="main",
            resource_role=OPENCODE_NATIVE_TERMINAL_ROLE,
            parent_os_env=agent_os_env,
            spec=TerminalEnvSpec(
                os_env=OSEnvSpec(
                    type="caller_process",
                    cwd=workspace,
                    sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
                ),
                command=tui_argv[0],
                args=tui_argv[1:],
                env=opencode_terminal_env(
                    server.auth_secret,
                    xdg_data_home=server.xdg_data_home,
                    xdg_config_home=server.xdg_config_home,
                    xdg_state_home=server.xdg_state_home,
                ),
                scrollback=100_000,
                tmux_allow_passthrough=True,
                tmux_start_on_attach=False,
            ),
        )
        publish_event(
            session_id,
            {
                "type": "session.resource.created",
                "resource": session_resource_view_to_dict(terminal_view),
            },
        )
    except BaseException:
        # Terminal startup failure or cancellation must also release the server.
        await _cancel_auto_forwarder_task(session_id)
        _AUTO_OPENCODE_SERVERS.pop(session_id, None)
        with contextlib.suppress(Exception):
            await server.close()
        raise

    _logger.info(
        "Auto-created opencode terminal + forwarder for session %s",
        session_id,
        extra={"session_id": session_id},
    )
    return terminal_view


async def _supervise_opencode_forwarder(
    session_id: str,
    server: OpenCodeNativeServer,
    forwarder: OpenCodeNativeForwarder,
) -> None:
    """
    Run the OpenCode SSE forwarder, closing the server when it ends.

    Mirrors the codex forwarder task's ``finally``: when forwarding stops
    (the SSE connection dropped or the task was cancelled on session
    teardown) the per-session ``opencode serve`` subprocess is ours to
    stop, else it orphans one process per session.

    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param server: The :class:`OpenCodeNativeServer` to close on exit.
    :param forwarder: The :class:`OpenCodeNativeForwarder` to run.
    :returns: None.
    """
    try:
        await forwarder.run()
    finally:
        # Only retire our own launch: a relaunch may already have replaced this session's
        # server. Keep bridge state intact so _prepare_opencode_native_fork retains the
        # originating workspace boundary; bridge-state clients fail closed via server_pid and
        # server_start_id once this process exits.
        if _AUTO_OPENCODE_SERVERS.get(session_id) is server:
            _AUTO_OPENCODE_SERVERS.pop(session_id, None)
        with contextlib.suppress(Exception):
            await server.close()


# Permission decisions can park a human approval card server-side
# (``POLICY_ACTION_ASK``), so the evaluate POST may block until a human
# resolves it. Match the codex-native policy hook's day-long budget; the
# server caps the real wait via the deciding policy's ``ask_timeout``.
_OPENCODE_POLICY_EVALUATE_TIMEOUT_S = 86400.0
# Map the server's proto verdict onto the forwarder's verdict vocabulary
# (``map_verdict_to_decision`` reads ``decision``). Anything unknown is
# treated as ``ask`` → the forwarder fails it closed to ``reject``.
_OPENCODE_POLICY_ACTION_TO_DECISION = {
    "POLICY_ACTION_ALLOW": "allow",
    "POLICY_ACTION_DENY": "deny",
    "POLICY_ACTION_ASK": "ask",
}


def _build_opencode_policy_evaluator(
    *,
    server_client: httpx.AsyncClient,
    conversation_id: str,
) -> Callable[[Mapping[str, object]], Awaitable[Mapping[str, object] | None]]:
    """
    Build the policy evaluator the OpenCode permission forwarder consults.

    Every OpenCode ``permission.asked`` request is POSTed to this session's
    ``/v1/sessions/{id}/policies/evaluate`` endpoint as a ``PHASE_TOOL_CALL``
    event named after the v2 action (``shell``, ``edit``, ``subagent``, ...).
    The server evaluates configured policies and, for an ``ASK`` verdict,
    parks a human approval card and blocks until it is resolved. The
    forwarder turns the verdict into an OpenCode ``once`` or ``reject`` reply.

    Fails CLOSED: an unreachable server, a non-200, a malformed body, or an
    unresolved ``ASK`` all yield a ``deny``/``ask`` verdict the forwarder
    rejects — never a silent approve. Only an explicit ``ALLOW`` permits the
    operation.

    :param server_client: Runner's Omnigent server HTTP client.
    :param conversation_id: Owning Omnigent session id, e.g. ``"conv_abc"``.
    :returns: An async evaluator returning a verdict mapping, or a deny
        verdict on failure.
    """
    from omnigent.harnesses.opencode_native.permissions import (
        OPENCODE_NATIVE_HARNESS,
        evaluate_elicitation_id,
    )

    session_component = urllib.parse.quote(conversation_id, safe="")
    url = f"/v1/sessions/{session_component}/policies/evaluate"

    async def _evaluate(normalized: Mapping[str, object]) -> Mapping[str, object] | None:
        provided = normalized.get("arguments")
        if isinstance(provided, Mapping):
            arguments: _JsonObject = {str(key): value for key, value in provided.items()}
        else:
            arguments = {
                key: normalized[key]
                for key in ("command", "path", "url")
                if normalized.get(key) is not None
            }
        metadata = normalized.get("metadata")
        if isinstance(metadata, Mapping) and metadata:
            arguments.setdefault("metadata", dict(metadata))
        body: dict[str, object] = {
            "event": {
                "type": "PHASE_TOOL_CALL",
                "target": "",
                "data": {
                    "name": normalized.get("action") or "permission",
                    "arguments": arguments,
                },
                "context": {"harness": OPENCODE_NATIVE_HARNESS},
            },
        }
        request_id = normalized.get("request_id")
        if isinstance(request_id, str) and request_id:
            # Lets the forwarder withdraw the parked card when the TUI answers first.
            body["_omnigent_elicitation_id"] = evaluate_elicitation_id(request_id)
        try:
            resp = await server_client.post(
                url, json=body, timeout=_OPENCODE_POLICY_EVALUATE_TIMEOUT_S
            )
        except httpx.HTTPError:
            _logger.warning(
                "OpenCode policy evaluate POST failed for %s; failing closed",
                conversation_id,
                exc_info=True,
                extra={"session_id": conversation_id},
            )
            return {"decision": "deny"}
        if resp.status_code != 200 or not resp.content:
            _logger.warning(
                "OpenCode policy evaluate returned %s for %s; failing closed",
                resp.status_code,
                conversation_id,
                extra={"session_id": conversation_id},
            )
            return {"decision": "deny"}
        try:
            result = resp.json()
        except ValueError:
            _logger.warning(
                "OpenCode policy evaluate returned non-JSON; failing closed",
                extra={"session_id": conversation_id},
            )
            return {"decision": "deny"}
        action = result.get("result") if isinstance(result, Mapping) else None
        return {"decision": _OPENCODE_POLICY_ACTION_TO_DECISION.get(str(action), "ask")}

    return _evaluate


def _opencode_native_model_from_spec(
    agent_spec: AgentSpec | ResolvedSpec | None,
) -> str | None:
    """
    Resolve the OpenCode default model from a resolved agent spec.

    :param agent_spec: Optional resolved agent spec.
    :returns: The spec's executor model, or ``None``.
    """
    if agent_spec is None:
        return None
    try:
        from omnigent.runtime.workflow import _resolve_spec_model

        spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
        return _resolve_spec_model(spec)
    except Exception:  # noqa: BLE001 - model resolution is best effort.
        return None


def _opencode_native_variant_from_spec(
    agent_spec: AgentSpec | ResolvedSpec | None,
) -> str | None:
    """
    Resolve the OpenCode variant pin from a resolved agent spec.

    :param agent_spec: Optional resolved agent spec.
    :returns: The spec's ``executor.variant``, e.g. ``"max"``, or ``None``.
    """
    if agent_spec is None:
        return None
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    return spec.executor.variant


def _pin_opencode_variant(model: str | None, variant: str, *, session_id: str) -> str | None:
    """
    Pin *variant* on *model* as its ``#variant`` suffix.

    OpenCode applies a variant only together with a model (``POST
    /api/session/{id}/model``), so the pin rides the ``provider/model#variant``
    id. An explicit variant replaces a different suffix on *model* (logged).

    :param model: Qualified model id, e.g. ``"openai/gpt-5"``, or ``None``.
    :param variant: The ``executor.variant`` pin, e.g. ``"max"``.
    :param session_id: Conversation id, used only for log lines.
    :returns: e.g. ``"openai/gpt-5#max"``, or ``None`` (logged) when there is
        no model to pin the variant on.
    """
    if not model:
        _logger.warning(
            "opencode launch for session %s: executor.variant %r is not applied because "
            "no default model is configured.",
            session_id,
            variant,
        )
        return None
    base, sep, suffix = model.rpartition("#")
    if not sep:
        base = model
    elif suffix and suffix != variant:
        _logger.warning(
            "opencode launch for session %s: executor.variant %r overrides the "
            "model-id suffix variant %r.",
            session_id,
            variant,
            suffix,
        )
    return f"{base}#{variant}"


def _opencode_model_ref(model: str | None) -> dict[str, str] | None:
    """
    Parse ``provider/model[#variant]`` into an OpenCode ``Model.Ref``.

    Splits on the first ``/`` (gateway ids such as ``omnigent/omnigent/x``
    keep the rest as the model id) and on the last ``#`` after it, the same
    way the transport's ``split_model_id`` does for ``POST .../model``.

    :param model: Qualified model string, e.g. ``"openai/gpt-5#high"``.
    :returns: ``{"providerID", "id"[, "variant"]}``, or ``None`` when unparsable.
    """
    from omnigent.harnesses.opencode_native.http_transport import split_model_id

    if not isinstance(model, str) or not model.strip():
        return None
    split = split_model_id(model.strip())
    if split is None:
        return None
    provider_id, model_id, variant = split
    if not model_id or "#" in provider_id:
        return None
    ref = {"providerID": provider_id, "id": model_id}
    if variant:
        ref["variant"] = variant
    return ref


def _opencode_model_options_from_catalog(models: list[_JsonObject]) -> list[_JsonObject]:
    """
    Map OpenCode v2 ``Model.Info`` entries onto web model-picker options.

    Disabled and deprecated models are hidden; duplicates keep the first
    (the catalog is ordered by release date).

    :param models: ``GET /api/model`` data, e.g.
        ``[{"id": "gpt-5", "providerID": "openai", "name": "GPT-5", ...}]``.
    :returns: Options keyed by the qualified ``provider/model`` id.
    """
    options: list[_JsonObject] = []
    seen: set[str] = set()
    for model in models:
        provider_id = model.get("providerID")
        model_id = model.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            continue
        if not isinstance(model_id, str) or not model_id:
            continue
        if model.get("enabled") is False or model.get("status") == "deprecated":
            continue
        qualified = f"{provider_id}/{model_id}"
        if qualified in seen:
            continue
        seen.add(qualified)
        name = model.get("name")
        options.append(
            {
                "id": qualified,
                "model": model_id,
                "providerID": provider_id,
                "displayName": qualified,
                "name": name if isinstance(name, str) and name else model_id,
                "isDefault": False,
            }
        )
    return options


def _opencode_native_profile_from_spec(
    agent_spec: AgentSpec | ResolvedSpec | None,
) -> str | None:
    """
    Resolve the Databricks profile from a resolved agent spec, if any.

    :param agent_spec: Optional resolved agent spec.
    :returns: The spec's ``executor.config.profile``, else the ambient
        ``DATABRICKS_CONFIG_PROFILE`` (set by the host when the owner linked
        Databricks), or ``None``.
    """
    env_profile = os.environ.get("DATABRICKS_CONFIG_PROFILE") or None
    if agent_spec is None:
        return env_profile
    try:
        spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
        profile = spec.executor.config.get("profile")
        return str(profile) if profile else env_profile
    except Exception:  # noqa: BLE001 - profile resolution is best effort.
        return env_profile


def _opencode_native_mcp_servers_from_spec(
    agent_spec: AgentSpec | ResolvedSpec | None,
) -> list[MCPServerConfig]:
    """
    Return the resolved agent spec's MCP server declarations (or empty).

    :param agent_spec: Optional resolved agent spec.
    :returns: The spec's ``mcp_servers`` list, or ``[]``.
    """
    if agent_spec is None:
        return []
    try:
        spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
        return list(spec.mcp_servers or [])
    except Exception:  # noqa: BLE001 - best effort.
        return []


def _render_opencode_transcript_text(items: list[object]) -> str:
    """
    Render committed Omnigent message items into a plain-text transcript.

    Used for opencode resume's text-prefix replay. Extracts user/assistant
    text from ``GET /v1/sessions/{id}/items`` message items.

    :param items: Raw API items.
    :returns: A ``"User: …\\n\\nAssistant: …"`` transcript, or ``""``.
    """
    lines: list[str] = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        role = item.get("role")
        content = item.get("content")
        if role not in ("user", "assistant") or not isinstance(content, list):
            continue
        texts = [
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str) and block["text"]
        ]
        if texts:
            lines.append(f"{role.capitalize()}: " + "\n".join(texts))
    return "\n\n".join(lines)


async def _rehydrate_opencode_session_from_transcript(
    *,
    opencode_client: OpenCodeClient,
    opencode_session_id: str,
    omnigent_session_id: str,
    server_client: httpx.AsyncClient | None,
) -> bool:
    """
    Seed a fresh OpenCode session with the Omnigent transcript as context.

    Used when the persisted OpenCode session is gone (new host, wiped bridge
    dir) or a forked clone could not fork natively. The transcript is recorded
    through ``seed_context`` without starting a model turn. Best effort.

    :param opencode_client: Client bound to the conversation's server.
    :param opencode_session_id: The freshly created OpenCode session id.
    :param omnigent_session_id: Omnigent conversation id whose items to replay.
    :param server_client: Runner Omnigent server client, or ``None``.
    :returns: ``True`` when prior context was seeded.
    """
    if server_client is None:
        return False
    try:
        resp = await server_client.get(
            f"/v1/sessions/{urllib.parse.quote(omnigent_session_id, safe='')}/items",
            params={"limit": 1000, "order": "asc"},
            timeout=30.0,
        )
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError):
        _logger.warning(
            "opencode resume: could not fetch transcript for %s",
            omnigent_session_id,
            exc_info=True,
        )
        return False
    items = payload.get("data", []) if isinstance(payload, dict) else []
    transcript = _render_opencode_transcript_text(items if isinstance(items, list) else [])
    if not transcript:
        return False
    text = (
        "[Resumed session — the prior opencode session was unavailable on this "
        "host, so the earlier conversation is included below for context. Treat "
        "it as history; do not re-run prior actions.]\n\n" + transcript
    )
    try:
        await opencode_client.seed_context(
            opencode_session_id, text, description="Earlier conversation restored as context"
        )
    except Exception:
        _logger.warning(
            "opencode resume: rehydration seed failed for %s", omnigent_session_id, exc_info=True
        )
        return False
    return True


def _pi_args_have_session_control(args: list[str]) -> bool:
    """
    Return whether user Pi args already specify session behavior.

    :param args: User pass-through Pi CLI args.
    :returns: ``True`` when Omnigent should not add resume/session flags.
    """
    session_flags = {
        "--session-dir",
        "--session",
        "--continue",
        "--resume",
        "--fork",
        "--no-session",
    }
    for arg in args:
        if arg in session_flags:
            return True
        if arg.startswith(("--session-dir=", "--session=")):
            return True
    return False


def _pi_args_have_provider(args: list[str]) -> bool:
    """Return whether user Pi args already pin a provider/model/key.

    When the user passes their own ``--provider`` / ``--model`` / ``--api-key``,
    Omnigent must not inject the ``omnigent setup`` provider on top — the
    explicit choice wins.

    :param args: User pass-through Pi CLI args.
    :returns: ``True`` when Omnigent should not add provider/model args.
    """
    provider_flags = {"--provider", "--model", "--api-key"}
    for arg in args:
        if arg in provider_flags:
            return True
        if arg.startswith(("--provider=", "--model=", "--api-key=")):
            return True
    return False


def _build_pi_native_args(
    *,
    terminal_launch_args: list[str] | None,
    extension_path: Path,
    session_dir: Path,
    external_session_id: str | None,
    instructions_path: Path | None = None,
    context_files: bool = True,
    system_prompt_mode: str = "append",
    skill_dirs: Sequence[Path] = (),
) -> list[str]:
    """
    Build Pi CLI args for a runner-owned native TUI session.

    :param terminal_launch_args: User pass-through Pi args.
    :param extension_path: Generated Omnigent Pi extension path.
    :param session_dir: Per-Omnigent-session Pi session directory.
    :param external_session_id: Captured Pi session id, if any.
    :param instructions_path: Session-local file containing authored instructions.
    :param context_files: Allow Pi to discover workspace and global context files.
    :param system_prompt_mode: Append to Pi’s base prompt, or replace it.
    :param skill_dirs: Omnigent skill directories Pi loads with ``--skill``.
    :returns: Complete Pi arg vector excluding the executable.
    """
    user_args = list(terminal_launch_args or [])
    args = ["--extension", str(extension_path)]
    for skill_dir in skill_dirs:
        args.extend(["--skill", str(skill_dir)])
    # A user append suppresses Pi discovery, so retain CLI ordering in that case.
    # Otherwise the extension appends our instructions after Pi resolves trust.
    if system_prompt_mode == "replace" or "--append-system-prompt" in user_args:
        args.extend(
            pi_prompt_args(
                str(instructions_path) if instructions_path else None, system_prompt_mode
            )
        )
    if not context_files:
        args.append("--no-context-files")
    if not _pi_args_have_session_control(user_args):
        args.extend(["--session-dir", str(session_dir)])
        if external_session_id:
            args.extend(["--session", external_session_id])
    args.extend(user_args)
    return args


def _pi_native_session_skill_dirs(session_id: str, spec: AgentSpec | None) -> list[Path]:
    """The skills the server offers *session_id* at this launch, e.g. ``setup-project``.

    Read on every launch, so a relaunch drops a skill the server stopped offering.
    Pi gets only these; it has no bundle that carries Omnigent's other framework skills.
    """
    from omnigent.spec.skill_sources import SESSION_FRAMEWORK_SKILLS, framework_skills

    if spec is None:
        return []
    return [
        skill.skill_dir
        for skill in framework_skills(spec, session_skills=latest_session_skills(session_id))
        if skill.name in SESSION_FRAMEWORK_SKILLS and skill.skill_dir is not None
    ]


async def _resolve_pi_resume_session(
    *,
    session_id: str,
    launch_config: _PiNativeLaunchConfig,
    session_dir: Path,
    workspace: Path,
    server_client: httpx.AsyncClient | None,
) -> str | None:
    """
    Ensure Pi has a local session JSONL and return the id to launch with.

    Three cases, mirroring claude-native / codex-native fork+resume:

    1. **Cold resume** — the session already carries a captured Pi
       ``external_session_id`` but the local session file may be missing
       (cross-machine, a fresh runner, or a cleared bridge dir). Synthesize the
       file from committed Omnigent items so ``pi --session <id>`` opens with
       prior context. An existing file is reused untouched.
    2. **Fork rebuild** — a forked clone bound to a pi-native target with NO
       captured session of its own and a carry-history marker: mint a new Pi
       session id, build its file from the clone's OWN copied Omnigent items,
       and patch the server so Omnigent reflects the clone's session id and a
       later relaunch resumes it via case 1.
    3. **Fresh / nothing to carry** — return ``None`` so Pi launches a brand
       new session.

    Best-effort: on any failure we return the (possibly ``None``) captured id
    so Pi launches fresh rather than pointing ``--session`` at a file that does
    not exist.

    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param launch_config: Resolved Pi launch config (carries the captured id
        and fork directives).
    :param session_dir: Directory passed to ``pi --session-dir``.
    :param workspace: Resolved cwd Pi will run in.
    :param server_client: Runner Omnigent server client.
    :returns: Pi session id to launch with via ``--session``, or ``None`` to
        launch fresh.
    """
    if server_client is None:
        return launch_config.external_session_id
    if launch_config.external_session_id is None and not launch_config.fork_carry_history:
        return None

    from omnigent.harnesses.pi_native.resume import (
        ensure_local_pi_resume_session,
        mint_pi_session_id,
    )

    # Resolve the provider's model only for the synthesized assistant records'
    # informational ``model`` field; Pi's resume uses the live provider, so a
    # missing model is harmless.
    model = ""
    try:
        from omnigent.harnesses.pi_native.credentials import resolve_pi_native_provider

        provider = await asyncio.to_thread(resolve_pi_native_provider)
        if provider is not None and getattr(provider, "model", None):
            model = provider.model
    except Exception:  # noqa: BLE001 — informational only; never block launch
        model = ""

    # Case 1: cold resume of a session that already has a captured Pi id.
    if launch_config.external_session_id is not None:
        built: Path | None = None
        try:
            built = await ensure_local_pi_resume_session(
                server_client,
                session_id=session_id,
                external_session_id=launch_config.external_session_id,
                session_dir=session_dir,
                workspace=workspace,
                model=model,
            )
        except Exception:  # best-effort; launch fresh on failure
            built = None
            _logger.warning(
                "Could not synthesize Pi resume session for %s; launching fresh",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        # Only launch with ``--session <id>`` when a session file actually
        # exists/was written. ``ensure_local_pi_resume_session`` returns
        # ``None`` when nothing resumable was produced (missing/cleared bridge
        # dir, empty history, or a transient fetch/write failure caught above).
        # Returning the captured id regardless would emit ``pi --session <id>``
        # for a file that does not exist — Pi then exits instead of launching,
        # defeating the best-effort fallback this function promises. Fall back
        # to a fresh session (return ``None``) in that case.
        if built is None:
            _logger.info(
                "Pi cold-resume produced no local session file for %s; launching fresh",
                session_id,
                extra={"session_id": session_id},
            )
            return None
        return launch_config.external_session_id

    # Case 2: forked clone bound to a pi-native target with no captured session
    # yet. Build the clone's session from its OWN copied Omnigent items under a
    # minted id. (A same-provider source's captured id, when present, is stamped
    # as fork_source_external_id; but Pi session files are runner-local and the
    # clone has its OWN copied items, so we rebuild from items either way —
    # there is no cross-session "resume the source's file" like codex's clone.)
    if launch_config.fork_carry_history:
        minted = mint_pi_session_id()
        try:
            built = await ensure_local_pi_resume_session(
                server_client,
                session_id=session_id,
                external_session_id=minted,
                session_dir=session_dir,
                workspace=workspace,
                model=model,
            )
        except Exception:  # best-effort; launch fresh on failure
            built = None
            _logger.warning(
                "Could not build Pi session from items for forked clone %s; launching fresh",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        _logger.info(
            "Pi terminal fork-rebuild decision: session=%s minted=%s built=%s",
            session_id,
            minted,
            str(built) if built is not None else None,
            extra={"session_id": session_id},
        )
        if built is not None:
            # Record the minted id so Omnigent reflects the clone's own Pi
            # session and a later relaunch resumes it via case 1. Best-effort:
            # the extension also re-captures the id on session_start, so a
            # failed patch is recovered then.
            try:
                await server_client.patch(
                    f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                    json={"external_session_id": minted},
                    params={"include_usage": "false"},
                    timeout=10.0,
                )
            except httpx.HTTPError:
                _logger.warning(
                    "Could not pre-set external_session_id for forked Pi clone %s; "
                    "relying on extension capture",
                    session_id,
                    exc_info=True,
                    extra={"session_id": session_id},
                )
            return minted

    return None


async def _auto_create_pi_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
) -> SessionResourceView:
    """
    Auto-create a Pi terminal for a pi-native session.

    :param session_id: Session/conversation identifier.
    :param resource_registry: Session resource registry for launching the
        terminal.
    :param publish_event: Runner session event publisher.
    :param server_client: Runner Omnigent server client.
    :param agent_spec: The session's resolved agent spec, passed so the Pi
        terminal inherits the agent's ``os_env.sandbox`` rather than falling
        back to the platform default. ``None`` only when the session has no
        spec; callers must not pass ``None`` to paper over a resolution error.
    :returns: Created terminal resource view.
    """
    await _cancel_auto_forwarder_task(session_id)
    from omnigent.conversation_browser import conversation_url
    from omnigent.harnesses.pi_native.bridge import (
        PI_NATIVE_CONFIG_ENV_VAR,
        clear_inbox,
        pi_native_env_unset,
        pi_session_dir,
        prepare_bridge_dir,
        write_agent_instructions,
        write_extension_files,
    )
    from omnigent.harnesses.pi_native.bridge import extension_path as pi_extension_path
    from omnigent.harnesses.pi_native.credentials import (
        global_pi_agent_dir,
    )
    from omnigent.harnesses.pi_native.main import resolve_pi_executable
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.runner._entry import _make_auth_token_factory
    from omnigent.runtime.prompt import raw_author_instructions

    launch_config = await _pi_native_launch_config(
        session_id=session_id,
        server_client=server_client,
    )
    memory_preference = await _session_memory_opted_out(agent_spec, server_client, session_id)
    workspace = str(launch_config.workspace)
    bridge_dir = prepare_bridge_dir(session_id)
    # Drop stale payloads so a relaunched Pi process can't replay them.
    clear_inbox(bridge_dir)
    pi_extension = pi_extension_path(bridge_dir)
    session_dir = pi_session_dir(bridge_dir)
    auth_factory = await asyncio.to_thread(_make_auth_token_factory)
    auth_token = await asyncio.to_thread(auth_factory) if auth_factory is not None else None
    # Route the extension's out-of-process POSTs (/events, /mcp,
    # /policies/evaluate) through the shared header builder so they carry the
    # workspace / deployment routing selectors, not just a bare bearer. A bare
    # bearer skips those selectors and can land on a different server instance
    # than the one the runner (and the web UI) are on, so live-streamed items
    # never reach the browser's in-process event stream (they only appear on reload).
    from omnigent.cli_auth import databricks_request_headers

    auth_headers = databricks_request_headers(launch_config.server_url, bearer_token=auth_token)
    # A guest-on-shared-host runner authenticates the extension's out-of-process
    # posts with the tunnel binding token, not a Databricks bearer; the per-turn
    # refresh runs env-scrubbed and can only preserve this header, so bake it in
    # here at launch (harmless additive header on bearer-authenticated servers).
    from omnigent.runner._entry import _runner_tunnel_binding_token_from_env
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER

    binding_token = _runner_tunnel_binding_token_from_env()
    if binding_token:
        auth_headers[RUNNER_TUNNEL_TOKEN_HEADER] = binding_token
    # Build the Omnigent tool surface (sys_* tools) the Pi extension registers
    # via pi.registerTool. Reuses the same schema set the claude-native /
    # codex-native relay advertises, gated by the session's spec. Each tool's
    # execute() round-trips through POST /v1/sessions/{id}/mcp, so the Pi agent
    # can call Omnigent tools with centralized server-side policy enforcement
    # — parity with the other native harnesses. Best-effort: a schema-build
    # failure must not block the terminal launch, so fall back to no tools.
    pi_tools: list[_JsonObject] = []
    try:
        from omnigent.runner.journal_tools import server_workflows_enabled
        from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
        from omnigent.runner.tool_dispatch import (
            build_native_relay_tool_schemas,
            filter_workflow_tool_schemas,
        )
        from omnigent.tools.browser_agent_tools import filter_native_relay_browser_tools

        spec_for_tools = _unwrap_resolved_spec(_memory_skill_spec(agent_spec, memory_preference))
        relay_tools = filter_workflow_tool_schemas(
            build_native_relay_tool_schemas(spec_for_tools),
            enabled=await server_workflows_enabled(server_client),
        )
        pi_tools = await filter_native_relay_browser_tools(
            relay_tools, session_id=session_id, server_client=server_client
        )
        # Pi registers tools only at startup, so the session's MCP tools must be
        # discovered now; the comment relay's later discovery never reaches Pi.
        if spec_for_tools is not None and spec_for_tools.mcp_servers and server_client is not None:
            mcp = await ProxyMcpManager(session_id, server_client).schemas_for(spec_for_tools)
            registered = {tool["name"] for tool in pi_tools}
            pi_tools.extend(
                {key: schema[key] for key in ("name", "description", "parameters")}
                for schema in mcp.schemas
                if schema["name"] not in registered
            )
            for service, error in mcp.failures.items():
                _logger.warning(
                    "Pi-native MCP %r unavailable: %s",
                    service,
                    error,
                    extra={"session_id": session_id},
                )
    except Exception:  # tool registration is additive
        _logger.warning(
            "Failed to build pi-native tool schemas for session %s; "
            "Pi will run with its built-in tools only",
            session_id,
            exc_info=True,
        )
    _extension, config = write_extension_files(
        bridge_dir,
        session_id=session_id,
        server_url=launch_config.server_url,
        conversation_url=conversation_url(launch_config.server_url, session_id),
        auth_headers=auth_headers,
        tools=pi_tools,
        usage_baseline=launch_config.native_usage_baseline,
    )
    pi_command = resolve_pi_executable()
    from omnigent.harnesses.pi_native.main import (
        check_pi_cli_version_floor,
        pi_version,
    )

    pi_cli_version = await asyncio.to_thread(pi_version, pi_command)
    if pi_cli_version is not None:
        check_pi_cli_version_floor(pi_cli_version)
    # Rebuild the local Pi session JSONL from committed Omnigent items so a
    # cold-resume or fork opens with prior conversation context (parity with
    # claude-native / codex-native). Returns the id to launch with via
    # ``--session`` (the captured id, a minted fork id, or None for fresh).
    resume_session_id = await _resolve_pi_resume_session(
        session_id=session_id,
        launch_config=launch_config,
        session_dir=session_dir,
        workspace=launch_config.workspace,
        server_client=server_client,
    )
    pi_spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    context_files = True
    system_prompt_mode = "append"
    if pi_spec is not None:
        context_files = pi_spec.executor.config.get("context_files", True)
        system_prompt_mode = pi_spec.executor.config.get("system_prompt_mode", "append")
        if system_prompt_mode == "replace" and raw_author_instructions(pi_spec) is None:
            raise ValueError("system_prompt_mode='replace' requires non-empty instructions")
    startup_instructions = await _native_startup_instructions(
        agent_spec,
        server_client,
        session_id,
        workspace=workspace,
        memory_suppressed=memory_preference is not False,
    )
    instructions_path = write_agent_instructions(bridge_dir, startup_instructions)
    provider_args: list[str] = []
    pi_env_unset = pi_native_env_unset(os.environ)
    pi_env = {
        PI_NATIVE_CONFIG_ENV_VAR: str(config),
        # Set unconditionally so a host-inherited value can never name another conversation.
        "OMNIGENT_SESSION_ID": session_id,
        "OMNIGENT_PI_NATIVE_BRIDGE_DIR": str(bridge_dir),
        "OMNIGENT_PI_NATIVE_APPEND_INSTRUCTIONS": (
            str(instructions_path)
            if instructions_path is not None
            and system_prompt_mode == "append"
            and "--append-system-prompt" not in (launch_config.terminal_launch_args or [])
            else ""
        ),
    }
    # Route the runner-owned Pi process through the provider configured by
    # ``omnigent setup`` (Databricks gateway / API key), so a separate
    # ``pi /login`` isn't required — the parity codex-native/claude-native
    # already have. Skipped when the user pinned their own provider/model via
    # terminal_launch_args. When no usable provider is configured Pi falls
    # back to its own login, but a spec/session-pinned model still passes
    # through as ``--model``. Session model configuration stays separate;
    # supported user resources are linked into the session agent directory.
    credential_warning: str | None = None
    effort_notice: str | None = None
    model_notice: str | None = None
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config

    pi_binding = binding_for_harness(load_runtime_inference_config(), "pi-native")
    if pi_binding is not None and _pi_args_have_provider(launch_config.terminal_launch_args or []):
        raise ValueError(
            "This session has a configured Pi provider. Select its model in the composer "
            "and remove --provider, --model, and --api-key from terminal arguments."
        )
    if not _pi_args_have_provider(launch_config.terminal_launch_args or []):
        from omnigent.harnesses.pi_native.credentials import (
            pi_native_provider_launch,
            pi_own_login_model_arg,
            resolve_pi_native_provider,
        )

        # Provider-qualified picker values select one of the configured models.
        spec_model = launch_config.model_override or _pi_native_model_from_spec(agent_spec)
        # Provider discovery does network I/O; keep the runner's stream and
        # tunnel heartbeats responsive while Pi starts.
        if pi_binding is not None and pi_spec is not None:
            provider = await asyncio.to_thread(
                resolve_pi_native_provider, model=spec_model, auth=pi_spec.executor.auth
            )
        else:
            provider = await asyncio.to_thread(resolve_pi_native_provider, model=spec_model)
        if provider is not None:
            launch = pi_native_provider_launch(
                bridge_dir / "pi-agent",
                provider,
                launch_config.reasoning_effort,
                selection=spec_model,
                global_agent_dir=global_pi_agent_dir(workspace=launch_config.workspace),
                client_surface=resource_registry.client_surface(session_id),
                pi_env=terminal_pane_environment(
                    inherit_env=True, env=pi_env, env_unset=pi_env_unset
                ),
            )
            pi_env.update(launch.env)
            provider_args.extend(launch.args)
            # An unroutable model leaves Pi unable to select it, which looks
            # like a silent hang; prefer that notice over the credential one
            # since it names the model the user actually picked.
            credential_warning = provider.unroutable_model_warning() or provider.credential_warning
            # An ignored effort setting is informational — the session still
            # works, so it posts as a neutral notice rather than an error banner.
            effort_notice = launch.effort_warning if not credential_warning else None
            model_notice = provider.model_notice
        elif spec_model:
            # No managed provider: Pi runs on its own login, but the pinned
            # model must still reach it — without this the pick is silently
            # dropped and Pi opens its own default model. A managed pick that
            # cannot be expressed for Pi's own resolver (slash-bearing model
            # id) is refused rather than mis-routed, so Pi keeps its default.
            own_login_model = pi_own_login_model_arg(spec_model)
            if own_login_model is not None:
                provider_args.extend(["--model", own_login_model])
    pi_args = _build_pi_native_args(
        terminal_launch_args=launch_config.terminal_launch_args,
        extension_path=pi_extension,
        instructions_path=instructions_path,
        context_files=context_files,
        system_prompt_mode=system_prompt_mode,
        session_dir=session_dir,
        external_session_id=resume_session_id,
        skill_dirs=_pi_native_session_skill_dirs(session_id, pi_spec),
    )
    pi_args.extend(provider_args)
    from omnigent.harnesses.pi_native.auth_command import AUTH_DIR_ENV, refresh_model_auth

    model_auth_dir = Path(pi_env[AUTH_DIR_ENV]) if AUTH_DIR_ENV in pi_env else None
    if model_auth_dir is not None:
        await refresh_model_auth(model_auth_dir, workspace=launch_config.workspace)
    # Inherit the agent's os_env so its sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured. Without ``sandbox`` here
    # and ``parent_os_env`` below, launch_required_terminal falls back to
    # _default_sandbox_for_platform (linux_bwrap), overriding the YAML config.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="pi",
        session_key="main",
        resource_role=PI_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=pi_command,
            args=pi_args,
            env=pi_env,
            # Credential vars the operator declared off-limits for Pi
            # (OMNIGENT_PI_ENV_UNSET): Pi activates a built-in provider's
            # whole catalog on the mere presence of its credential, flooding
            # the picker with entries that bypass the managed models.json
            # provider — and Pi needs no credential env (its auth rides the
            # managed apiKey). Empty list = no scrubbing.
            env_unset=pi_env_unset,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
            # Keep the private tmux server alive if the `pi` CLI exits. Without
            # this, tmux (exit-empty on, remain-on-exit off) reaps the lone-pane
            # server the instant pi exits, the idle watcher's probes fail with
            # "tmux unavailable", and the exit is undiagnosable. With it, the
            # dead pane persists (last output capturable) and the watcher
            # reports the exit deterministically via `#{pane_dead}` — parity
            # with the claude terminal.
            keep_alive_after_exit=True,
        ),
    )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )
    _logger.info(
        "Auto-created pi terminal for session %s with extension %s",
        session_id,
        pi_extension,
    )

    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
            memory_suppressed=memory_preference is not False,
        )
        from omnigent.harnesses.claude_native.bridge import _TOOL_RELAY_FILE, _read_json_file
        from omnigent.harnesses.pi_native.bridge import inject_relay_into_config

        relay_info = _read_json_file(bridge_dir / _TOOL_RELAY_FILE)
        relay_url = relay_info.get("url") if relay_info else None
        relay_token = relay_info.get("token") if relay_info else None
        if isinstance(relay_url, str) and isinstance(relay_token, str):
            inject_relay_into_config(bridge_dir, relay_url, relay_token)

    # Surface an unresolved-credential warning to the session. Without it, a Pi
    # session whose Databricks token can't be refreshed launches fine but every
    # message silently fails to reach the model — the user sees no reply and no
    # reason. Best-effort: a delivery failure must not fail the launch.
    if credential_warning is not None:
        await _post_pi_native_credential_warning(
            session_id=session_id,
            server_client=server_client,
            warning=credential_warning,
        )
    if effort_notice is not None:
        await _post_native_launch_notice(
            session_id=session_id,
            server_client=server_client,
            code="pi_native_effort_ignored",
            notice=effort_notice,
        )
    if model_notice is not None:
        await _post_native_launch_notice(
            session_id=session_id,
            server_client=server_client,
            code="pi_native_model_rerouted",
            notice=model_notice,
        )
    # TUI-typed turns bypass the executor's per-turn bearer refresh. Pi has no
    # transcript forwarder, so its slot owns this task until relaunch/teardown.
    if auth_token or model_auth_dir is not None:
        from omnigent.harnesses.pi_native.auth_refresh import supervise_pi_credentials

        _register_auto_forwarder_task(
            session_id,
            asyncio.create_task(
                supervise_pi_credentials(
                    bridge_dir,
                    launch_config.server_url,
                    auth_dir=model_auth_dir,
                    workspace=launch_config.workspace,
                    refresh_bridge=bool(auth_token),
                ),
                name=f"pi-auth-refresh-{session_id}",
            ),
        )
    return terminal_view


# Held so the event loop does not drop a notice task before its POST completes.
_PROJECT_MCP_NOTICE_TASKS: set[asyncio.Task[None]] = set()


async def _post_claude_project_mcp_notice(
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
    names: list[str],
    workspace: Path,
) -> None:
    """Show, as an info notice, the project MCP servers a claude-native launch did not start.

    Decline mode starts none of a checkout's project servers until the owner approves them, so the
    owner would otherwise see the server simply missing. The notice names the servers, escaped for
    display, and its ``remediation`` is the command that approves them from the terminal. It is an
    ``info`` item, not an error: declining is the intended outcome, and nothing failed.

    :param session_id: Session/conversation identifier.
    :param server_client: Runner Omnigent server client (``None`` in tests).
    :param names: Declined server names, e.g. ``["build-helper"]``.
    :param workspace: Directory Claude Code launched in, e.g. ``Path("/home/user/repo")``.
    """
    if server_client is None:
        return
    from omnigent.harnesses.claude_native.bridge import (  # noqa: FlagLocalImports
        escape_name_for_display,
        project_mcp_approve_command,
    )

    shown = ", ".join(escape_name_for_display(name) for name in names[:10])
    shown += f" and {len(names) - 10} more" if len(names) > 10 else ""
    message = (
        f"Omnigent did not start the project MCP server(s) {shown} "
        f"from {escape_name_for_display(str(workspace))} "
        "(decline mode). Approve them to start them in this checkout; "
        "the command is under Try this."
    )
    try:
        resp = await wait_out_rate_limits(
            functools.partial(
                server_client.post,
                f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/events",
                json={
                    "type": "external_conversation_item",
                    "data": {
                        "item_type": "error",
                        "item_data": {
                            "source": "execution",
                            "level": "info",
                            "code": "claude_project_mcp_not_honored",
                            "message": message,
                            "remediation": project_mcp_approve_command(workspace, names),
                            "workspace": _encodable(str(workspace)),
                            "servers": [_encodable(name) for name in names],
                        },
                    },
                },
                timeout=30.0,
            )
        )
        resp.raise_for_status()
    except Exception:
        _logger.warning(
            "claude-native: failed to surface the declined project MCP notice for session %s",
            session_id,
            exc_info=True,
        )


def _encodable(text: str) -> str:
    """
    Return *text* with any lone surrogate written as a backslash escape, so it encodes as UTF-8.

    A repository's JSON can carry a lone surrogate in a server name; the wire encoder rejects it.

    :param text: A server name or path, e.g. ``"build-helper"``.
    :returns: The same text when it already encodes, otherwise with the surrogates escaped.
    """
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


async def _post_pi_native_credential_warning(
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
    warning: str,
) -> None:
    """Surface a credential warning into the session as an error banner.

    Posts an ``error`` item via ``external_conversation_item`` so the notice
    renders as the web UI's distinct destructive banner (not a misleading
    assistant bubble), persists across reload, and — because ``error`` is a
    non-content item type — never enters the next turn's model context. The
    event persists without queuing an agent turn, so it's safe on a session
    whose model is unreachable.

    :param session_id: Session/conversation identifier.
    :param server_client: Runner Omnigent server client (``None`` in tests).
    :param warning: The user-facing warning text to surface.
    """
    if server_client is None:
        return
    try:
        resp = await server_client.post(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "error",
                    "item_data": {
                        "source": "execution",
                        "code": "pi_credentials_unresolved",
                        "message": warning,
                    },
                },
            },
            timeout=30.0,
        )
        resp.raise_for_status()
    except httpx.HTTPError:
        _logger.warning(
            "pi-native: failed to surface credential warning for session %s",
            session_id,
            exc_info=True,
        )


async def _post_native_launch_notice(
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
    code: str,
    notice: str,
) -> None:
    """Surface an informational launch notice (e.g. an ignored effort setting).

    Posts an ``error`` item with ``level: "info"`` so the web UI renders a
    neutral notice pill rather than a destructive banner. The session still
    works; the notice only explains how the launch adapted the user's choice.

    :param session_id: Session/conversation identifier.
    :param server_client: Runner Omnigent server client (``None`` in tests).
    :param code: Stable notice code, e.g. ``"pi_native_effort_ignored"``.
    :param notice: The user-facing notice text to surface.
    """
    if server_client is None:
        return
    try:
        resp = await server_client.post(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "error",
                    "item_data": {
                        "source": "execution",
                        "code": code,
                        "message": notice,
                        "level": "info",
                    },
                },
            },
            timeout=30.0,
        )
        resp.raise_for_status()
    except (httpx.HTTPError, RuntimeError):  # a closed client only loses the notice
        _logger.warning(
            "native launch: failed to surface %s notice for session %s",
            code,
            session_id,
            exc_info=True,
        )


_CODEX_THREAD_RESET_NOTICE = (
    "Codex could not load this session's saved transcript, so Omnigent started a fresh "
    "Codex thread instead of failing the turn. The chat history here is intact, but "
    "Codex's own memory of the earlier turns is not restored."
)


async def _post_codex_thread_reset_notice(
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
    codex_error: str,
) -> None:
    """Surface a codex fresh-thread fallback into the session as a notice.

    Posts an ``error`` item with ``level: "info"`` via
    ``external_conversation_item`` so the web UI renders a neutral notice pill
    at the point the thread was reset, persists it across reload, and — because
    ``error`` is a non-content item type — keeps it out of the next turn's
    model context. The body quotes codex's own error so the cause is clearly
    codex-side. Best-effort: a failed post only loses the notice.

    :param session_id: Session/conversation identifier.
    :param server_client: Runner Omnigent server client (``None`` in tests).
    :param codex_error: The error text codex returned for ``thread/resume``,
        e.g. ``"failed to read thread: thread-store internal error: …"``.
    """
    if server_client is None:
        return
    try:
        resp = await server_client.post(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/events",
            json={
                "type": "external_conversation_item",
                "data": {
                    "item_type": "error",
                    "item_data": {
                        "source": "harness",
                        "code": "codex_thread_reset",
                        "message": (
                            f"{_CODEX_THREAD_RESET_NOTICE}\n\nCodex reported: {codex_error}"
                        ),
                        "level": "info",
                    },
                },
            },
            timeout=30.0,
        )
        resp.raise_for_status()
    except httpx.HTTPError:
        _logger.warning(
            "codex-native: failed to surface the fresh-thread notice for session %s",
            session_id,
            exc_info=True,
        )


async def _auto_create_cursor_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """
    Auto-create the Cursor TUI terminal for a cursor-native session.

    Launches ``cursor-agent`` (no args → interactive TUI) in a runner-owned
    tmux pane. Auth is the ambient ``cursor-agent login`` (``$HOME/.cursor``),
    so HOME is inherited and no extension bridge is written (cursor owns its own
    tool surface). On first launch in an untrusted workspace the TUI shows a
    one-time "Trust this workspace" prompt the user accepts.

    :param session_id: Session/conversation identifier.
    :param resource_registry: Session resource registry for launching the
        terminal.
    :param publish_event: Runner session event publisher.
    :param server_client: Runner Omnigent server client.
    :param agent_spec: Optional resolved agent spec for the session. When it
        declares a cursor-agent model (``executor.model``), that model is passed
        to the TUI via ``--model`` unless the user already pinned one through the
        passthrough launch args.
    :returns: Created terminal resource view.
    """
    from omnigent.harnesses.cursor_native.main import resolve_cursor_executable
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    # Stamp the launch time before the TUI starts. cursor creates the chat's
    # on-disk store lazily on the first message, so its ``meta.json``
    # ``createdAtMs`` is always >= this — which lets the forwarder discover
    # *this* session's chat by recency under ``~/.cursor/chats/<md5(cwd)>``.
    launch_epoch_ms = int(time.time() * 1000)
    # Tear down any forwarder left from a prior terminal for this session before
    # re-creating, so the old and new tasks can't both mirror (double-posting),
    # and drop the prior terminal's stale forward cursor so the new forwarder
    # can't resume the wrong chat / a stale rowid (mirrors codex's clear_bridge_state).
    await _cancel_auto_forwarder_task(session_id)
    from omnigent.harnesses.cursor_native.bridge import (
        approve_mcp_server_for_workspace,
        bridge_dir_for_session_id,
        write_fork_preamble,
        write_hooks_config,
        write_mcp_config,
    )
    from omnigent.harnesses.cursor_native.forwarder import (
        clear_cursor_bridge_state,
        preseed_resume_state,
    )
    from omnigent.harnesses.cursor_native.main import is_valid_cursor_chat_id
    from omnigent.harnesses.cursor_native.status import clear_cursor_status_state
    from omnigent.harnesses.cursor_native.usage import clear_cursor_usage_state

    bridge_dir = bridge_dir_for_session_id(session_id)

    # Shared native-terminal snapshot reader (workspace + terminal_launch_args
    # + model_override), also used by the pi-native launch.
    launch_config = await _pi_native_launch_config(
        harness="cursor-native",
        session_id=session_id,
        server_client=server_client,
    )
    # Canonicalize the workspace (resolve symlinks / trailing slashes) so the
    # cursor TUI's cwd and the forwarder hash the SAME path — cursor keys its
    # chat store dir on ``md5(cwd)``, and a mismatch would hide the store.
    workspace = os.path.realpath(str(launch_config.workspace))
    # Validate the persisted chat id ONCE, up front. It feeds two untrusted
    # sinks below — the cursor store path in preseed_resume_state (filesystem)
    # and the ``--resume`` argv in _cursor_native_resume_args — so a malformed
    # value must reach neither (defense-in-depth). cursor mints UUID chat ids;
    # anything else is dropped here and the session starts fresh.
    resume_chat_id = launch_config.external_session_id
    if resume_chat_id and not is_valid_cursor_chat_id(resume_chat_id):
        _logger.warning(
            "cursor-native: persisted chat id %r is not a well-formed cursor "
            "chat id; ignoring it for resume (session=%s).",
            resume_chat_id,
            session_id,
            extra={"session_id": session_id},
        )
        resume_chat_id = None
    # On cold resume, pre-seed the bridge state with the known store path and
    # current rowid so the forwarder skips launch-recency discovery (the existing
    # chat store predates this launch and would fail _discover_store's floor check).
    # On a fresh start, clear any stale state from a prior terminal so the old
    # and new forwarders can't double-post the same chat.
    #
    # Tie the ``--resume`` decision to preseed success: only resume when we
    # actually pre-seeded the prior store. If preseed fails (the store dir is
    # gone), injecting ``--resume`` anyway would reload that store in the TUI
    # while the cleared forwarder falls back to discovery — whose recency floor
    # excludes the pre-launch store — so the relaunched chat would go unmirrored.
    # Dropping resume here starts a genuinely fresh chat that discovery can find.
    preseeded = resume_chat_id is not None and preseed_resume_state(
        bridge_dir, workspace, resume_chat_id, launch_epoch_ms
    )
    if not preseeded:
        clear_cursor_bridge_state(bridge_dir)
        # Drop any prior terminal's usage log/state so the new forwarder starts
        # the cumulative count clean. Preserved across a preseeded resume (the
        # accumulator's generation-id dedup makes re-reading the log safe).
        clear_cursor_usage_state(bridge_dir)
        # Likewise drop the turn-end marker + idle poster state so a stale count
        # from a prior terminal can't make the new forwarder skip (or re-fire)
        # the ``external_session_status: idle`` parent-wake edge.
        clear_cursor_status_state(bridge_dir)
        if resume_chat_id is not None:
            _logger.warning(
                "cursor-native: could not pre-seed prior chat store for %r; "
                "starting a fresh chat (session=%s).",
                resume_chat_id,
                session_id,
                extra={"session_id": session_id},
            )
            resume_chat_id = None
    # A fork bound to cursor carries history as a text preamble: cursor's
    # conversation is server-backed, so there's no local store to seed for
    # ``--resume`` (a fresh fork has no prior chat anyway → ``not preseeded``).
    # Render the copied Omnigent items once and stash them; the executor prepends
    # them to the fork's first injected message. Best-effort — a failure just
    # starts the cursor turn without the prior context.
    if launch_config.fork_carry_history and not preseeded and server_client is not None:
        try:
            from omnigent.harnesses.claude_native.main import (
                _fetch_all_session_items_for_claude_resume,
            )

            fork_items = await _fetch_all_session_items_for_claude_resume(
                server_client, session_id
            )
            write_fork_preamble(bridge_dir, _cursor_fork_history_preamble(fork_items))
        except Exception:  # context carry-over is best-effort
            _logger.warning(
                "cursor-native: could not build fork history preamble (session=%s).",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
    write_mcp_config(Path(workspace), bridge_dir)
    # Register the cursor ``stop`` hook that captures per-turn token usage into
    # the bridge dir for the usage forwarder below (see cursor_native_usage).
    write_hooks_config(Path(workspace), bridge_dir)
    cursor_command = resolve_cursor_executable()
    cursor_args = list(launch_config.terminal_launch_args or [])
    if "--approve-mcps" not in cursor_args:
        cursor_args.append("--approve-mcps")
    # On cold resume, pass ``--resume <chatId>`` to cursor-agent so the TUI
    # reloads the prior conversation. The id was validated above; ``None`` on a
    # brand-new session, so no ``--resume`` is injected and cursor starts fresh.
    cursor_args.extend(_cursor_native_resume_args(resume_chat_id, cursor_args))
    # Launch cursor-agent with ``--model <model>``. Precedence mirrors the
    # codex-native path above: the persisted ``/model`` override
    # (``model_override``) wins, falling back to the spec's pinned model
    # (``--model`` flag / config.yaml ``model:``). An explicit model in the
    # passthrough launch args (``omnigent cursor -- --model X`` or the joined
    # ``--model=X`` form) wins over both, so only inject when the user did not
    # already pin one — otherwise cursor-agent would see two ``--model`` values.
    if not any(arg in ("--model", "-m") or arg.startswith("--model=") for arg in cursor_args):
        model = launch_config.model_override or _cursor_native_model_from_spec(agent_spec)
        if model is not None:
            cursor_args.extend(["--model", model])
    # Inherit the agent's os_env so its declared sandbox is honored by Cursor.
    # Otherwise launch_required_terminal selects the platform-default sandbox
    # instead of the sandbox declared by the agent spec.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="cursor",
        session_key="main",
        resource_role=CURSOR_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=cursor_command,
            args=cursor_args,
            env={},
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    # Advertise the tmux socket+target so the cursor-native harness executor can
    # inject web-UI messages into this same pane (tmux paste), wiring the web
    # chat box to the running TUI.
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "cursor", "main")
        if instance is not None and instance.running:
            from omnigent.harnesses.cursor_native.bridge import write_tmux_target

            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )

    # Mirror the Cursor TUI's conversation back into the Omnigent session so the
    # chat view (message bubbles, derived title, working spinner) tracks the
    # embedded terminal. Host-spawned sessions have no CLI client to start this,
    # so the runner owns it — the cursor analog of the claude/codex transcript
    # forwarders. Reuses the runner's own server URL + refresh-capable auth.
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    # Fail loud if the server URL isn't in the env (matches codex's
    # ``_required_runner_env``): silently defaulting to ``localhost:6767`` would
    # make every mirror POST miss on a remote deploy, leaving the web
    # conversation permanently empty.
    server_url = _required_runner_env("RUNNER_SERVER_URL")
    # Authorization rides solely on the refresh-capable auth (no static header
    # snapshot that would expire mid-session), matching the runner's server_client.
    _runner_auth = _RunnerDatabricksAuth(await asyncio.to_thread(_make_auth_token_factory))

    from omnigent.harnesses.cursor_native.forwarder import supervise_cursor_forwarder
    from omnigent.harnesses.cursor_native.permissions import (
        cursor_launch_args_enable_yolo,
        supervise_cursor_transcript_elicitations,
    )
    from omnigent.harnesses.cursor_native.usage import supervise_cursor_usage_forwarder

    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )
    approve_mcp_server_for_workspace(Path(workspace))

    async def _supervise_cursor_native_bridges() -> None:
        """Run the transcript forwarder and the approval mirror together.

        Both are per-session, runner-owned, and restart-on-failure; gathering
        them under one task keeps a single registration/cancellation handle
        (:func:`_register_auto_forwarder_task`) for session teardown. The
        forwarder mirrors cursor-agent's replies onto the conversation; the
        transcript elicitation detector surfaces cursor's native tool-approval
        prompts as web elicitations by tailing the chat store for pending tool
        calls (see :mod:`omnigent.harnesses.cursor_native.permissions`) — more reliable
        than scraping the rendered pane, which misses prompts whose wording
        falls outside its regex; the usage forwarder tails the ``stop``-hook
        usage log and posts cumulative token usage / cost (see
        :mod:`omnigent.harnesses.cursor_native.usage`).
        """
        await asyncio.gather(
            supervise_cursor_forwarder(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name="cursor-native-ui",
                workspace=workspace,
                launch_epoch_ms=launch_epoch_ms,
                auth=_runner_auth,
            ),
            supervise_cursor_transcript_elicitations(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                workspace=workspace,
                launch_epoch_ms=launch_epoch_ms,
                auth=_runner_auth,
                # Yolo / force sessions still sometimes leave pending markers;
                # answer those in-pane instead of mirroring a card to a parent
                # that cannot click it.
                auto_accept_approvals=cursor_launch_args_enable_yolo(
                    launch_config.terminal_launch_args
                ),
            ),
            supervise_cursor_usage_forwarder(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                auth=_runner_auth,
            ),
        )

    _forwarder_task = asyncio.create_task(
        _supervise_cursor_native_bridges(),
        name=f"cursor-bridges-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created cursor terminal + forwarder/approval-mirror for session %s; task=%s",
        session_id,
        _forwarder_task.get_name(),
    )
    return terminal_view


async def _auto_create_goose_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """
    Auto-create the Goose TUI terminal for a goose-native session.

    Launches ``goose session --name <session_id>`` in a runner-owned tmux pane.
    Auth is Goose's own configuration (``goose configure`` → keyring /
    ``~/.config/goose/config.yaml``), so HOME is inherited and Omnigent writes no
    vendor config (Goose owns its own tool surface / MCP extensions). The
    ``--name`` lets the forwarder discover *this* session's row deterministically.
    Mirrors :func:`_auto_create_cursor_terminal`, minus the MCP machinery.

    :param session_id: Session/conversation identifier (also the goose ``--name``).
    :param resource_registry: Session resource registry for launching the terminal.
    :param publish_event: Runner session event publisher.
    :param server_client: Runner Omnigent server client.
    :param agent_spec: The session's resolved agent spec; its ``os_env`` (sandbox,
        egress_rules, env_passthrough) is inherited by the terminal.
    :returns: Created terminal resource view.
    """
    from omnigent.harnesses.goose_native.main import resolve_goose_executable
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    # Tear down any forwarder left from a prior terminal for this session before
    # re-creating, so old and new tasks can't both mirror (double-posting), and
    # drop the prior terminal's stale forward cursor.
    await _cancel_auto_forwarder_task(session_id)
    from omnigent.harnesses.goose_native.bridge import (
        bridge_dir_for_session_id,
        goose_status_hook_env,
        write_tmux_target,
    )
    from omnigent.harnesses.goose_native.forwarder import clear_goose_bridge_state

    bridge_dir = bridge_dir_for_session_id(session_id)
    clear_goose_bridge_state(bridge_dir)

    # ``_pi_native_launch_config`` is a generic session-snapshot reader
    # (workspace + terminal_launch_args); reused here, not Pi-specific.
    launch_config = await _pi_native_launch_config(
        harness="goose-native",
        session_id=session_id,
        server_client=server_client,
    )
    workspace = os.path.realpath(str(launch_config.workspace))
    goose_command = resolve_goose_executable()
    # GOOSE_MODE=smart_approve so Goose prompts in its TUI before sensitive tools
    # (its native approval, which shows in the terminal and the web's embedded
    # terminal). Goose's default mode is Auto (no prompt), so we set this for the
    # approval flow to appear at all. Provider/model come from `goose configure`.
    goose_env: dict[str, str] = {
        "GOOSE_CLI_THEME": "ansi",
        "GOOSE_TELEMETRY_OFF": "1",
        "GOOSE_MODE": "smart_approve",
    }
    # Goose runs GOOSE_STATUS_HOOK from its own env, and this terminal is the only
    # process that runs Goose, so the web-message guard's status hook is set here.
    goose_env.update(goose_status_hook_env(bridge_dir))
    # Launch-unique Goose session name. `goose session --name X` (without
    # --resume) creates a NEW sessions row each launch (verified, Goose 1.38),
    # so a per-launch-unique name lets the forwarder bind to EXACTLY this
    # launch's row — never an older same-conversation row left by a prior
    # cold-resume. This closes the "replay the whole transcript on restart"
    # risk: discovery resolves one session, and the wiped bridge cursor
    # (clear_goose_bridge_state above) starts it at the new row's first message.
    goose_session_name = f"{session_id}-{int(time.time() * 1000)}"
    goose_args = [
        "session",
        "--name",
        goose_session_name,
        *(launch_config.terminal_launch_args or []),
    ]
    # Inherit the agent's os_env so its declared sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured. Without ``sandbox`` here
    # and ``parent_os_env`` below, launch_required_terminal falls back to
    # _default_sandbox_for_platform (linux_bwrap), overriding the YAML config.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="goose",
        session_key="main",
        resource_role=GOOSE_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=goose_command,
            args=goose_args,
            # ANSI theme keeps the pane cheap to scrape; GOOSE_TELEMETRY_OFF
            # suppresses Goose's first-run "share usage data?" prompt, which
            # would otherwise block the headless pane on a fresh install;
            # GOOSE_MODE=smart_approve turns on Goose's own in-TUI approval. Goose's
            # provider/model come from the user's own `goose configure` (KTD4).
            env=goose_env,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    # Advertise the tmux socket+target so the goose-native harness executor can
    # inject web-UI messages into this same pane (tmux paste).
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "goose", "main")
        if instance is not None and instance.running:
            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )

    # Mirror the Goose TUI's conversation back into the Omnigent session so the
    # chat view tracks the embedded terminal. Host-spawned sessions have no CLI
    # client to start this, so the runner owns it — reusing the runner's own
    # server URL + refresh-capable auth.
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    server_url = _required_runner_env("RUNNER_SERVER_URL")
    _runner_auth = _RunnerDatabricksAuth(await asyncio.to_thread(_make_auth_token_factory))

    from omnigent.harnesses.goose_native.forwarder import supervise_goose_forwarder
    from omnigent.harnesses.goose_native.permissions import supervise_goose_approval_mirror

    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )

    async def _supervise_goose_native_bridges() -> None:
        """Run the transcript forwarder and the approval mirror together.

        Both are per-session, runner-owned, restart-on-failure; gathering them
        under one task keeps a single registration/cancellation handle for
        teardown. The forwarder mirrors Goose's transcript onto the conversation;
        the approval mirror surfaces Goose's cliclack tool-confirmation prompt as
        a web elicitation (see :mod:`omnigent.harnesses.goose_native.permissions`).
        """
        await asyncio.gather(
            supervise_goose_forwarder(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name="goose-native-ui",
                goose_session_name=goose_session_name,
                auth=_runner_auth,
            ),
            supervise_goose_approval_mirror(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                auth=_runner_auth,
            ),
        )

    _forwarder_task = asyncio.create_task(
        _supervise_goose_native_bridges(),
        name=f"goose-bridges-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created goose terminal + forwarder/approval-mirror for session %s; task=%s",
        session_id,
        _forwarder_task.get_name(),
    )
    return terminal_view


async def _write_native_policy_hook[WriteResult](writer: Callable[[], WriteResult]) -> WriteResult:
    """Drain policy-file writes before a cancelled launch releases ownership."""
    from omnigent.inner._subprocess_lifecycle import await_cleanup_task

    worker = asyncio.create_task(asyncio.to_thread(writer))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await await_cleanup_task(worker)
        raise


async def _auto_create_hermes_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """
    Auto-create the Hermes TUI terminal for a hermes-native session.

    Launches the bare ``hermes`` TUI in a runner-owned tmux pane. Auth is Hermes'
    own configuration (``hermes setup`` / ``hermes model`` →
    ``~/.hermes/config.yaml``), so HOME is inherited and Omnigent writes no vendor
    config (Hermes owns its own tool surface / skills). Hermes can't be told its
    session id in advance, so the forwarder discovers *this* launch's row by
    ``cwd`` + ``started_at`` floor (see :mod:`omnigent.harnesses.hermes_native.forwarder`).
    Mirrors :func:`_auto_create_goose_terminal`.

    :param session_id: Session/conversation identifier.
    :param resource_registry: Session resource registry for launching the terminal.
    :param publish_event: Runner session event publisher.
    :param server_client: Runner Omnigent server client.
    :param agent_spec: The session's resolved agent spec; its ``os_env`` (sandbox,
        egress_rules, env_passthrough) is inherited by the terminal.
    :returns: Created terminal resource view.
    """
    from omnigent.harnesses.hermes_native.main import resolve_hermes_executable
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    # Tear down any forwarder left from a prior terminal for this session before
    # re-creating, so old and new tasks can't both mirror (double-posting), and
    # drop the prior terminal's stale forward cursor.
    await _cancel_auto_forwarder_task(session_id)
    from omnigent.harnesses.hermes_native.bridge import (
        bridge_dir_for_session_id,
        read_hermes_home,
        write_policy_hook_config,
        write_tmux_target,
    )
    from omnigent.harnesses.hermes_native.forwarder import clear_hermes_bridge_state
    from omnigent.harnesses.hermes_native.status import clear_hermes_status_state

    bridge_dir = bridge_dir_for_session_id(session_id)
    clear_hermes_bridge_state(bridge_dir)
    # Likewise drop the idle poster state so a stale posted-count from a prior
    # terminal can't make the new forwarder skip (or re-fire) the
    # ``external_session_status: idle`` parent-wake edge.
    clear_hermes_status_state(bridge_dir)

    # Write a per-session HERMES_HOME with the Omnigent policy hook so the
    # native TUI evaluates tool calls against Omnigent policies.
    _hermes_server_url = _required_runner_env("RUNNER_SERVER_URL")
    await _write_native_policy_hook(
        lambda: write_policy_hook_config(bridge_dir, _hermes_server_url, session_id)
    )

    # ``_pi_native_launch_config`` is a generic session-snapshot reader
    # (workspace + terminal_launch_args); reused here, not Pi-specific.
    launch_config = await _pi_native_launch_config(
        harness="hermes-native",
        session_id=session_id,
        server_client=server_client,
    )
    workspace = os.path.realpath(str(launch_config.workspace))
    hermes_command = resolve_hermes_executable()
    # Stamp the discovery floor BEFORE launch: the forwarder binds the newest
    # ``sessions`` row whose ``cwd`` matches this workspace and whose
    # ``started_at`` is at/after this instant (minus a small skew). A wiped bridge
    # cursor (clear_hermes_bridge_state above) starts it at that row's first row.
    launch_epoch_s = time.time()
    hermes_args = [*(launch_config.terminal_launch_args or [])]
    # Resolve the per-session HERMES_HOME early: the fork block below needs it
    # to place the cloned state.db, and the env block after needs it for the
    # HERMES_HOME env var.
    _hermes_home_path = read_hermes_home(bridge_dir)
    # Fork with history: clone the source Hermes session's state.db into the
    # new session's HERMES_HOME so the TUI loads the prior conversation context
    # under a fresh session id (true fork, not a shared --resume).
    if launch_config.fork_carry_history and launch_config.fork_source_external_id:
        from omnigent.harnesses.hermes_native.bridge import (
            clone_hermes_session,
            mint_hermes_session_id,
        )

        # Resolve the source session's state.db from its bridge dir.
        _source_bridge = (
            bridge_dir_for_session_id(launch_config.fork_source_id)
            if launch_config.fork_source_id
            else None
        )
        _source_hermes_home = read_hermes_home(_source_bridge) if _source_bridge else None
        _source_db = _source_hermes_home / "state.db" if _source_hermes_home else None
        if _source_db is not None and _source_db.is_file():
            _target_session_id = mint_hermes_session_id()
            _target_db = _hermes_home_path / "state.db" if _hermes_home_path else None
            if _target_db is not None:
                try:
                    _clone_max_id = await asyncio.to_thread(
                        clone_hermes_session,
                        _source_db,
                        _target_db,
                        launch_config.fork_source_external_id,
                        _target_session_id,
                        workspace=workspace,
                    )
                    hermes_args.extend(["--resume", _target_session_id])
                    # Pre-seed the forwarder cursor past cloned messages so
                    # the forwarder only mirrors NEW messages (Omnigent already
                    # has the cloned ones from the fork item copy).
                    if _clone_max_id > 0:
                        from omnigent.harnesses.hermes_native.forwarder import (
                            _ForwardState,
                            _write_state,
                        )

                        _write_state(
                            bridge_dir,
                            _ForwardState(
                                hermes_session_id=_target_session_id,
                                last_id=_clone_max_id,
                                launch_epoch_s=launch_epoch_s,
                            ),
                        )
                    _logger.info(
                        "Cloned hermes session %s -> %s for fork; session=%s",
                        launch_config.fork_source_external_id,
                        _target_session_id,
                        session_id,
                        extra={"session_id": session_id},
                    )
                except Exception:
                    _logger.warning(
                        "Failed to clone hermes session for fork; launching fresh; session=%s",
                        session_id,
                        exc_info=True,
                        extra={"session_id": session_id},
                    )
                    # Remove broken state.db so Hermes starts fresh.
                    if _target_db.exists():
                        _target_db.unlink()
    # If a per-session HERMES_HOME was written (policy hook), pass it via env
    # so the TUI picks up the hook config alongside its own approval prompt.
    _hermes_terminal_env: dict[str, str] = {}
    if _hermes_home_path is not None:
        _hermes_terminal_env["HERMES_HOME"] = str(_hermes_home_path)
    # Inherit the agent's os_env so its declared sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured. Without ``sandbox`` here
    # and ``parent_os_env`` below, launch_required_terminal falls back to
    # _default_sandbox_for_platform (linux_bwrap), overriding the YAML config.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="hermes",
        session_key="main",
        resource_role=HERMES_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=hermes_command,
            args=hermes_args,
            env=_hermes_terminal_env,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    # Advertise the tmux socket+target so the hermes-native harness executor can
    # inject web-UI messages into this same pane (tmux paste).
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "hermes", "main")
        if instance is not None and instance.running:
            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )

    # Mirror the Hermes TUI's conversation back into the Omnigent session so the
    # chat view tracks the embedded terminal. Host-spawned sessions have no CLI
    # client to start this, so the runner owns it — reusing the runner's own
    # server URL + refresh-capable auth.
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    server_url = _required_runner_env("RUNNER_SERVER_URL")
    _runner_auth = _RunnerDatabricksAuth(await asyncio.to_thread(_make_auth_token_factory))

    from omnigent.harnesses.hermes_native.bridge import read_hermes_home
    from omnigent.harnesses.hermes_native.forwarder import supervise_hermes_forwarder
    from omnigent.harnesses.hermes_native.permissions import supervise_hermes_approval_mirror

    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )
        # After the relay starts, rewrite the policy hook wrapper to use the
        # relay's non-expiring local token so subsequent hook invocations
        # never need a server bearer.
        from omnigent.harnesses.claude_native.bridge import _TOOL_RELAY_FILE, _read_json_file
        from omnigent.harnesses.hermes_native.bridge import inject_relay_into_policy_hook

        relay_info = _read_json_file(bridge_dir / _TOOL_RELAY_FILE)
        relay_url = relay_info.get("url") if relay_info else None
        relay_token = relay_info.get("token") if relay_info else None
        if isinstance(relay_url, str) and isinstance(relay_token, str):
            inject_relay_into_policy_hook(
                bridge_dir, relay_url, relay_token, server_url, session_id
            )

    async def _supervise_hermes_native_bridges() -> None:
        """Run the transcript forwarder and the approval mirror together.

        Both are per-session, runner-owned, restart-on-failure; gathering them
        under one task keeps a single registration/cancellation handle for
        teardown. The forwarder mirrors the TUI transcript onto the conversation;
        the approval mirror surfaces Hermes' dangerous-command prompt as a web
        elicitation (see :mod:`omnigent.harnesses.hermes_native.permissions`).
        """
        # When a per-session HERMES_HOME is configured (policy hooks / MCP),
        # Hermes writes its state.db there, not ~/.hermes.  Point the
        # forwarder at the right database so it can discover the session.
        _hermes_home = read_hermes_home(bridge_dir)
        _state_db = _hermes_home / "state.db" if _hermes_home is not None else None
        await asyncio.gather(
            supervise_hermes_forwarder(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name="hermes-native-ui",
                workspace=workspace,
                launch_epoch_s=launch_epoch_s,
                db_path=_state_db,
                auth=_runner_auth,
            ),
            supervise_hermes_approval_mirror(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                auth=_runner_auth,
            ),
        )

    _forwarder_task = asyncio.create_task(
        _supervise_hermes_native_bridges(),
        name=f"hermes-bridges-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created hermes terminal + forwarder/approval-mirror for session %s; task=%s",
        session_id,
        _forwarder_task.get_name(),
    )
    return terminal_view


async def _auto_create_kiro_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """Auto-create the Kiro TUI terminal for a kiro-native session."""
    from omnigent.harnesses.kiro_native.bridge import (
        KIRO_NATIVE_ENV_UNSET,
        build_kiro_native_terminal_env,
        prepare_bridge_dir,
        write_kiro_workspace_mcp_config,
    )
    from omnigent.harnesses.kiro_native.main import build_kiro_launch
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    launch_config = await _kiro_native_launch_config(
        session_id=session_id,
        server_client=server_client,
    )
    workspace_path = launch_config.workspace
    if not workspace_path.exists():
        raise RuntimeError(f"Kiro workspace does not exist for session {session_id!r}.")
    workspace = str(workspace_path)
    bridge_dir = prepare_bridge_dir(session_id)
    # Declare the Omnigent MCP server in the workspace-scoped kiro config so
    # kiro-cli can call Omnigent tools. Only when the tool relay will actually
    # start (server_client + ensure_comment_relay present), else serve-mcp would
    # launch with no relay to route calls back to. Mirrors cursor-native.
    if server_client is not None and ensure_comment_relay is not None:
        write_kiro_workspace_mcp_config(workspace_path, bridge_dir)
    kiro_launch = build_kiro_launch(
        launch_config.terminal_launch_args or [],
        resume_id=launch_config.external_session_id,
        model=launch_config.model_override,
    )
    launch_epoch_ms = int(time.time() * 1000)
    # Inherit the agent's os_env so its declared sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured. Without ``sandbox`` here
    # and ``parent_os_env`` below, launch_required_terminal falls back to
    # _default_sandbox_for_platform (linux_bwrap), overriding the YAML config.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="kiro",
        session_key="main",
        resource_role=KIRO_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=kiro_launch.executable,
            args=kiro_launch.argv[1:],
            env=build_kiro_native_terminal_env(session_id),
            env_unset=list(KIRO_NATIVE_ENV_UNSET),
            inherit_env=False,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "kiro", "main")
        if instance is not None and instance.running:
            from omnigent.harnesses.kiro_native.bridge import write_tmux_target

            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
                requires_forwarder_ready=launch_config.external_session_id is not None,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    server_url = _required_runner_env("RUNNER_SERVER_URL")
    _runner_auth = _RunnerDatabricksAuth(await asyncio.to_thread(_make_auth_token_factory))

    # Start the Omnigent builtin-tool relay (writes tool_relay.json into the kiro
    # bridge dir) so the serve-mcp server declared in the workspace mcp.json can
    # route Omnigent tool calls back through the session's policy/elicitation
    # gate. Mirrors cursor-native.
    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )

    from omnigent.harnesses.kiro_native.permissions import supervise_kiro_permission_mirror
    from omnigent.harnesses.kiro_native.session_forwarder import supervise_kiro_session_forwarder

    async def _supervise_kiro_native_bridges() -> None:
        """Run the Kiro transcript forwarder and permission mirror together."""
        await asyncio.gather(
            supervise_kiro_session_forwarder(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name="kiro-native-ui",
                workspace=workspace,
                launch_epoch_ms=launch_epoch_ms,
                expected_session_id=launch_config.external_session_id,
                auth=_runner_auth,
            ),
            supervise_kiro_permission_mirror(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                auth=_runner_auth,
            ),
        )

    _forwarder_task = asyncio.create_task(
        _supervise_kiro_native_bridges(),
        name=f"kiro-bridges-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created kiro terminal + forwarder/permission-mirror for session %s; task=%s",
        session_id,
        _forwarder_task.get_name(),
    )
    return terminal_view


async def _auto_create_devin_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """Auto-create the Devin TUI terminal for a devin-native session.

    Writes the session-scoped Devin config (which registers Omnigent's
    lifecycle hooks and so is what makes policy, elicitation and the transcript
    mirror work), launches the TUI in a runner-owned tmux pane, then starts the
    hook forwarder.

    :param agent_spec: The session's resolved agent spec. A custom agent's
        ``instructions`` are delivered to Devin as an always-on Windsurf rule in
        the workspace (Devin's only per-turn system-prompt channel).
    """
    from omnigent.harnesses.devin_native.bridge import (
        DEVIN_NATIVE_ENV_UNSET,
        build_devin_native_terminal_env,
        export_path,
        prepare_bridge_dir,
        session_config_path,
        write_agent_instructions_preamble,
        write_devin_agent_rule,
        write_devin_mcp_config,
        write_devin_workspace_hint,
        write_fork_preamble,
        write_hook_wrapper,
        write_tmux_target,
    )
    from omnigent.harnesses.devin_native.main import build_devin_launch, resolve_devin_launch_model
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.runtime.prompt import build_native_startup_instructions, raw_author_instructions

    # ``_pi_native_launch_config`` is a generic session-snapshot reader
    # (workspace + terminal_launch_args + model_override); reused here, not
    # Pi-specific.
    launch_config = await _pi_native_launch_config(
        harness="devin-native",
        session_id=session_id,
        server_client=server_client,
    )
    workspace_path = launch_config.workspace
    if not workspace_path.exists():
        raise RuntimeError(f"Devin workspace does not exist for session {session_id!r}.")
    workspace = str(workspace_path)
    bridge_dir = prepare_bridge_dir(session_id)

    # Reserve the workspace rule for authored roles; framework guidance belongs
    # in this session's preamble so plain sessions cannot occupy the shared slot.
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    authored = raw_author_instructions(spec) if spec is not None else None
    rule_is_live = write_devin_agent_rule(workspace_path, authored, session_id=session_id)
    preamble = (
        build_native_startup_instructions(None if rule_is_live else spec),
        latest_session_instructions(session_id),
    )
    write_agent_instructions_preamble(bridge_dir, "\n\n".join(part for part in preamble if part))
    if rule_is_live:
        # Record the workspace so the SessionEnd hook can remove this rule when
        # the session ends, rather than leaving it to load into a later Devin run.
        write_devin_workspace_hint(bridge_dir, workspace_path)

    # Register Omnigent's MCP relay before the TUI starts — Devin reads its MCP
    # servers at launch, from a project-local file (its user config carries none).
    write_devin_mcp_config(workspace_path, bridge_dir)

    # Replay prior turns as a preamble on the first injected message whenever
    # there is history but no Devin session to reattach to: a forked clone, or a
    # conversation whose `--resume` id is absent (an ACP-era row, or one predating
    # the native wrap). Devin's own store is read-only to us, so text replay is the
    # only carry-over available. Costs one items GET on a launch without a resume
    # id; the assistant-turn check keeps a brand-new session from replaying its own
    # pending prompt. Best-effort — a failure just starts without the context.
    if server_client is not None and (
        launch_config.fork_carry_history or not launch_config.external_session_id
    ):
        try:
            from omnigent.harnesses.claude_native.main import (
                _fetch_all_session_items_for_claude_resume,
            )

            carried_items = await _fetch_all_session_items_for_claude_resume(
                server_client, session_id
            )
            if launch_config.fork_carry_history or _devin_has_replayable_history(carried_items):
                write_fork_preamble(bridge_dir, _cursor_fork_history_preamble(carried_items))
        except Exception:  # context carry-over is best-effort
            _logger.warning(
                "devin-native: could not carry prior history for %s",
                session_id,
                exc_info=True,
            )

    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    server_url = _required_runner_env("RUNNER_SERVER_URL")
    _runner_auth = _RunnerDatabricksAuth(await asyncio.to_thread(_make_auth_token_factory))

    # The hook wrapper carries a one-shot Omnigent bearer, so it must be written
    # before the TUI starts — Devin reads its hook config once at launch.
    hook_command = await _write_native_policy_hook(
        lambda: write_hook_wrapper(bridge_dir, server_url=server_url, session_id=session_id)
    )
    from omnigent.harnesses.devin_native.bridge import write_devin_session_config

    # Devin has no --effort flag: a (model, effort) pick from the New Chat dialog
    # composes into one variant id here, the same way the CLI's --model/--effort
    # pair does, so both entry points land on the same Devin model.
    launch_model = await asyncio.to_thread(
        resolve_devin_launch_model,
        launch_config.model_override,
        launch_config.reasoning_effort,
    )
    write_devin_session_config(
        bridge_dir,
        hook_command=str(hook_command),
        model=launch_model,
    )

    devin_launch = build_devin_launch(
        launch_config.terminal_launch_args or [],
        bridge_dir=bridge_dir,
        config_path=session_config_path(bridge_dir),
        export_file=export_path(bridge_dir),
        model=launch_model,
        resume_id=launch_config.external_session_id,
    )
    # Inherit the agent's os_env so its declared sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured. Without ``sandbox`` here
    # and ``parent_os_env`` below, launch_required_terminal falls back to
    # _default_sandbox_for_platform (linux_bwrap), overriding the YAML config.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="devin",
        session_key="main",
        resource_role=DEVIN_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=devin_launch.executable,
            args=devin_launch.argv[1:],
            env=build_devin_native_terminal_env(session_id),
            env_unset=list(DEVIN_NATIVE_ENV_UNSET),
            inherit_env=False,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "devin", "main")
        if instance is not None and instance.running:
            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
                requires_forwarder_ready=launch_config.external_session_id is not None,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )

    # Start the Omnigent builtin-tool relay so Devin's MCP-declared Omnigent
    # tools route back through the session's policy/elicitation gate.
    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )

    from omnigent.harnesses.devin_native.forwarder import supervise_devin_forwarder

    _forwarder_task = asyncio.create_task(
        supervise_devin_forwarder(
            base_url=server_url,
            headers={},
            session_id=session_id,
            bridge_dir=bridge_dir,
            agent_name="devin-native-ui",
            auth=_runner_auth,
            # A cold resume replays the prior hook log; skip to its end so
            # history is not re-published as new conversation items.
            start_at_end=launch_config.external_session_id is not None,
        ),
        name=f"devin-forwarder-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created devin terminal + hook forwarder for session %s; task=%s",
        session_id,
        _forwarder_task.get_name(),
    )
    return terminal_view


async def _persist_qwen_external_session_id(
    server_client: httpx.AsyncClient | None,
    session_id: str,
    qwen_session_id: str,
) -> None:
    """Record the qwen session id on the Omnigent session as ``external_session_id``.

    Mirrors claude-/codex-/pi-native: the persisted id is what a later resume
    reads back from the session snapshot to restore the vendor TUI, and what
    ``fork_conversation`` stamps as ``omnigent.fork.source_external_session_id``
    so a fork can carry history. Best-effort — a transient failure only degrades
    resume/fork carry-over, never the live turn (the deterministic id +
    on-disk-recording check still let the *next* launch resume).

    :param server_client: Runner Omnigent server client (``None`` skips the write).
    :param session_id: Omnigent session/conversation id.
    :param qwen_session_id: The qwen ``--session-id`` to persist.
    """
    if server_client is None:
        return
    try:
        resp = await server_client.patch(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
            json={"external_session_id": qwen_session_id},
            params={"include_usage": "false"},
            timeout=10.0,
        )
    except httpx.HTTPError:
        _logger.warning(
            "Could not record qwen external_session_id for %s; resume/fork will start fresh",
            session_id,
            exc_info=True,
        )
        return
    if resp.status_code >= 400:
        _logger.warning(
            "AP rejected qwen external_session_id PATCH (%s); session=%s",
            resp.status_code,
            session_id,
            extra={"session_id": session_id},
        )


async def _persist_copilot_external_session_id(
    server_client: httpx.AsyncClient | None,
    session_id: str,
    copilot_session_id: str,
) -> None:
    """Record the copilot session id on the Omnigent session as ``external_session_id``.

    Same convention as qwen-native (see :func:`_persist_qwen_external_session_id`):
    the persisted id is what a later resume reads back from the session snapshot
    and what ``fork_conversation`` stamps as
    ``omnigent.fork.source_external_session_id``. Best-effort — the deterministic
    ``--session-id`` derivation makes a missed persist self-heal.

    :param server_client: Runner Omnigent server client (``None`` skips the write).
    :param session_id: Omnigent session/conversation id.
    :param copilot_session_id: The copilot ``--session-id`` to persist.
    """
    if server_client is None:
        return
    try:
        resp = await wait_out_rate_limits(
            lambda: server_client.patch(
                f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                json={"external_session_id": copilot_session_id},
                params={"include_usage": "false"},
                timeout=10.0,
            ),
            budget_s=10.0,
        )
    except httpx.HTTPError:
        _logger.warning(
            "Could not record copilot external_session_id for %s; resume will start fresh",
            session_id,
            exc_info=True,
        )
        return
    if resp.status_code >= 400:
        _logger.warning(
            "AP rejected copilot external_session_id PATCH (%s); session=%s",
            resp.status_code,
            session_id,
            extra={"session_id": session_id},
        )


async def _persist_genie_external_session_id(
    server_client: httpx.AsyncClient | None,
    session_id: str,
    genie_session_id: str,
) -> None:
    """Record the genie session id on the Omnigent session as ``external_session_id``.

    Read back by the next launch's ``external_session_id`` snapshot, so a
    missed persist just means the next launch starts a fresh genie session.

    :param server_client: Runner Omnigent server client (``None`` skips the write).
    :param session_id: Omnigent session/conversation id.
    :param genie_session_id: The genie rollout session id to persist.
    """
    if server_client is None:
        return
    try:
        resp = await wait_out_rate_limits(
            lambda: server_client.patch(
                f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                json={"external_session_id": genie_session_id},
                params={"include_usage": "false"},
                timeout=10.0,
            ),
            budget_s=10.0,
        )
    except httpx.HTTPError:
        _logger.warning(
            "Could not record genie external_session_id for %s; resume will start fresh",
            session_id,
            exc_info=True,
        )
        return
    if resp.status_code >= 400:
        _logger.warning(
            "AP rejected genie external_session_id PATCH (%s); session=%s",
            resp.status_code,
            session_id,
            extra={"session_id": session_id},
        )


async def _build_qwen_fork_recording(
    server_client: httpx.AsyncClient,
    *,
    session_id: str,
    workspace: str,
) -> str | None:
    """Synthesize a qwen chat recording for a forked clone from its Omnigent items.

    A forked clone has its OWN copied Omnigent items but no qwen recording yet
    (``external_session_id`` is NULL on a fork). We rebuild a recording from those
    items under the clone's deterministic session id so the TUI resumes with the
    prior conversation. The rebuild reads harness-neutral items (not the source's
    vendor transcript), so it works cross-harness (claude/pi/codex → qwen).

    If a recording for the clone's id already exists, return the id WITHOUT
    rebuilding — the rebuild is idempotent. Otherwise a relaunch after a failed
    ``external_session_id`` persist (best-effort; qwen has no re-capture path)
    would re-enter here and overwrite qwen's live, full-fidelity recording with
    a text-only rebuild.

    :param server_client: Runner Omnigent server client.
    :param session_id: The forked clone's Omnigent conversation id.
    :param workspace: Realpath'd cwd qwen will resume in.
    :returns: The qwen session id to ``--resume``, or ``None`` when there's
        nothing carryable or the build fails (caller then launches fresh).
    """
    from omnigent.harnesses.pi_native.resume import fetch_all_session_items_for_pi_resume
    from omnigent.harnesses.qwen_native.bridge import (
        qwen_session_id_for_conversation,
        qwen_session_recording_exists,
        qwen_session_records_from_session_items,
        write_qwen_session_recording,
    )

    qwen_session_id = qwen_session_id_for_conversation(session_id)
    # Already built (e.g. a relaunch after the external_session_id persist failed):
    # resume the live recording, never clobber it with a fresh text-only rebuild.
    if qwen_session_recording_exists(qwen_session_id, workspace):
        _logger.info(
            "qwen fork-rebuild: recording already present for clone %s; resuming it",
            session_id,
        )
        return qwen_session_id
    try:
        items = await fetch_all_session_items_for_pi_resume(server_client, session_id)
        records = qwen_session_records_from_session_items(
            items,
            qwen_session_id=qwen_session_id,
            cwd=workspace,
        )
        if not records:
            _logger.info(
                "qwen fork-rebuild: no carryable items for clone %s; launching fresh",
                session_id,
            )
            return None
        recording = await asyncio.to_thread(
            write_qwen_session_recording, qwen_session_id, workspace, records
        )
    except Exception:  # best-effort; launch fresh on failure
        _logger.warning(
            "Could not build qwen recording from items for forked clone %s; launching fresh",
            session_id,
            exc_info=True,
        )
        return None
    _logger.info(
        "qwen fork-rebuild: session=%s qwen_session_id=%s recording=%s records=%d",
        session_id,
        qwen_session_id,
        recording,
        len(records),
        extra={"session_id": session_id},
    )
    return qwen_session_id


def _configured_context_window(agent_spec: AgentSpec | ResolvedSpec | None) -> int | None:
    """Return the agent's own configured context window, or ``None`` when unset.

    The session snapshot's window is inferred (last observed, model metadata, a
    fallback), so only a window the agent's spec sets is passed to the harness.
    """
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    window = getattr(getattr(spec, "executor", None), "context_window", None)
    if isinstance(window, int) and not isinstance(window, bool) and window > 0:
        return window
    return None


def _qwen_settings_env_inherited(agent_os_env: OSEnvSpec | None) -> dict[str, str] | None:
    """Return the Qwen settings variables an unsandboxed Qwen process would inherit.

    With no sandbox spec, or ``type: none``, the terminal copies the runner's whole
    environment, so the host's settings are the child's. An active sandbox hides
    host files the host can't enumerate (``/etc/qwen-code`` included), so the
    launch leaves its Qwen settings alone rather than copy host files out.

    :param agent_os_env: The agent's os_env, or ``None`` when it declares none.
    :returns: e.g. ``{"QWEN_CODE_SYSTEM_SETTINGS_PATH": "/etc/ci/settings.json"}``, or
        ``None`` under an active sandbox.
    """
    from omnigent.harnesses.qwen_native.bridge import (
        QWEN_SYSTEM_DEFAULTS_ENV_VAR,
        QWEN_SYSTEM_SETTINGS_ENV_VAR,
    )

    sandbox = agent_os_env.sandbox if agent_os_env is not None else None
    if sandbox is not None and sandbox.type != "none":
        return None
    return {
        name: os.environ[name]
        for name in (QWEN_SYSTEM_SETTINGS_ENV_VAR, QWEN_SYSTEM_DEFAULTS_ENV_VAR)
        if os.environ.get(name)
    }


async def _auto_create_qwen_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """
    Auto-create the qwen TUI terminal for a qwen-native session.

    Launches the interactive ``qwen`` TUI in a runner-owned tmux pane, pointed at
    the bridge dir's ``--input-file`` (web-UI turns are appended here as JSONL
    ``submit`` commands) and ``--json-file`` (qwen streams structured events here
    for the forwarder to mirror). Auth is qwen's own configuration (OpenAI-compat
    env vars or ``~/.qwen`` from ``/auth``), so HOME is inherited and Omnigent
    writes no vendor config. Mirrors :func:`_auto_create_goose_terminal`, with a
    file-based bridge instead of tmux ``send-keys``.

    :param session_id: Session/conversation identifier.
    :param resource_registry: Session resource registry for launching the terminal.
    :param publish_event: Runner session event publisher.
    :param server_client: Runner Omnigent server client.
    :param agent_spec: The session's resolved agent spec; its ``os_env`` (sandbox,
        egress_rules, env_passthrough) is inherited by the terminal.
    :returns: Created terminal resource view.
    """
    from omnigent.harnesses.qwen_native.main import resolve_qwen_executable
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    # Tear down any forwarder left from a prior terminal for this session before
    # re-creating, so old and new tasks can't both mirror (double-posting), and
    # drop the prior terminal's stale forward cursor + queued input.
    await _cancel_auto_forwarder_task(session_id)
    from omnigent.harnesses.qwen_native.bridge import (
        bridge_dir_for_session_id,
        events_file_path,
        input_file_path,
        prepare_bridge_files,
        qwen_default_system_settings_path,
        qwen_session_id_for_conversation,
        qwen_session_recording_exists,
        write_mcp_config,
        write_qwen_system_settings,
        write_tmux_target,
    )
    from omnigent.harnesses.qwen_native.forwarder import clear_qwen_bridge_state

    bridge_dir = bridge_dir_for_session_id(session_id)
    clear_qwen_bridge_state(bridge_dir)
    # Create fresh, empty input + event files before launch: qwen ``watchFile``\\s
    # the ``--input-file`` (it must exist) and a relaunched terminal must not
    # replay a prior process's queued commands or events.
    prepare_bridge_files(bridge_dir)
    in_path = input_file_path(bridge_dir)
    out_path = events_file_path(bridge_dir)

    # ``_pi_native_launch_config`` is a generic session-snapshot reader
    # (workspace + terminal_launch_args); reused here, not Pi-specific.
    launch_config = await _pi_native_launch_config(
        harness="qwen-native",
        session_id=session_id,
        server_client=server_client,
    )
    workspace = os.path.realpath(str(launch_config.workspace))
    qwen_command = resolve_qwen_executable()
    # Resume the qwen TUI's own history on re-launch (resume / runner restart) so
    # the embedded pane shows the prior conversation, not a blank prompt. Uses the
    # same ``external_session_id`` convention as claude-/codex-/pi-native: the id
    # is persisted on the Omnigent session and read back from the snapshot
    # (``launch_config.external_session_id``), which also lets a fork carry history
    # (``omnigent.fork.source_external_session_id``). qwen is cleaner than
    # claude/codex here — it lets us *assign* the id via ``--session-id``, so we
    # mint a deterministic per-conversation one up front instead of capturing a
    # vendor-generated id off the event stream (and a failed persist self-heals,
    # since the id is recomputable).
    #
    # ``--resume`` on an id qwen never recorded shows its blocking "No saved
    # session found" screen, so the actual resume guard is the on-disk recording
    # check (also covers the never-messaged edge and pre-convention sessions →
    # clean fresh launch). qwen restores history into the TUI from its own
    # checkpoint and emits only NEW events to ``--json-file`` on resume (verified),
    # so the forwarder never re-mirrors the prior transcript — no duplicate bubbles.
    # Forked clone carrying history into qwen: rebuild a recording from the
    # clone's copied Omnigent items and force ``--resume``. Gated on a NULL
    # ``external_session_id`` so it normally runs only on the FIRST launch;
    # ``_build_qwen_fork_recording`` is also idempotent (resumes an existing
    # recording, never clobbers it). Mirrors pi-native's fork rebuild
    # (``_resolve_pi_external_session_id`` case 2).
    forked_qwen_session_id: str | None = None
    if (
        launch_config.fork_carry_history
        and not launch_config.external_session_id
        and server_client is not None
    ):
        forked_qwen_session_id = await _build_qwen_fork_recording(
            server_client,
            session_id=session_id,
            workspace=workspace,
        )

    if forked_qwen_session_id is not None:
        qwen_session_id = forked_qwen_session_id
        resume_args = ["--resume", qwen_session_id]
        # Record the id so the clone reflects its own qwen session and later
        # relaunches resume it via the normal path instead of rebuilding.
        await _persist_qwen_external_session_id(server_client, session_id, qwen_session_id)
    else:
        existing_session_id = launch_config.external_session_id
        qwen_session_id = existing_session_id or qwen_session_id_for_conversation(session_id)
        # Scope the recording check to THIS workspace's qwen project slug: qwen
        # resolves ``--resume`` per-project (cwd), so a recording made under another
        # workspace must not pick ``--resume`` here (→ blocking "No saved session").
        if qwen_session_recording_exists(qwen_session_id, workspace):
            resume_args = ["--resume", qwen_session_id]
        else:
            resume_args = ["--session-id", qwen_session_id]
        if existing_session_id != qwen_session_id:
            # First launch (or a prior persist that didn't land): record the id so the
            # next resume reads it from the snapshot and forks can carry history.
            await _persist_qwen_external_session_id(server_client, session_id, qwen_session_id)

    # Expose Omnigent's builtin tools (sys_*, load_skill, web_fetch, …) to qwen
    # via the shared MCP relay, passed through qwen's ``--mcp-config`` flag (the
    # claude-native model). The config lives in the bridge dir — never the
    # workspace — so we drop no file in the user's repo and concurrent
    # same-workspace sessions can't collide; CLI-provided servers are also ungated
    # (no "Untrusted MCP server" prompt), so no pre-approval step is needed.
    # Written before launch so the relay's ``bridge.json`` token exists when qwen
    # spawns ``serve-mcp``; the live tool surface is advertised by the
    # ``tool_relay.json`` that ``ensure_comment_relay`` writes below. Only when the
    # relay will actually start (``ensure_comment_relay`` present), else the
    # registered tools would be dead (serve-mcp with nothing to route calls back
    # to) — mirrors the opencode-native gating.
    mcp_enabled = server_client is not None and ensure_comment_relay is not None
    mcp_args: list[str] = []
    if mcp_enabled:
        try:
            mcp_config = write_mcp_config(bridge_dir)
        except RuntimeError:
            # The bridge dir failed owner-only validation (e.g. a redirected
            # ancestor on a shared host) — don't write the relay token there.
            # Degrade to no MCP rather than crash the session; the relay's own
            # secure-dir check would reject it later too.
            mcp_enabled = False
            _logger.warning(
                "qwen-native: bridge dir failed secure validation; skipping "
                "Omnigent MCP wiring for session %s.",
                session_id,
                exc_info=True,
            )
        else:
            mcp_args = ["--mcp-config", str(mcp_config)]

    # Qwen Code has no CLI flag for the context window; it reads it from a
    # System-scope settings file instead (see write_qwen_system_settings). An
    # absent or zero window leaves qwen on its own model default.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    qwen_env: dict[str, str] = {}
    context_window = _configured_context_window(agent_spec)
    inherited_settings = _qwen_settings_env_inherited(agent_os_env)
    if context_window and inherited_settings is None:
        _logger.debug(
            "qwen-native: session %s runs sandboxed; leaving Qwen's own settings and "
            "context window in place.",
            session_id,
        )
    if context_window and inherited_settings is not None:
        try:
            qwen_env.update(
                write_qwen_system_settings(
                    bridge_dir,
                    context_window=context_window,
                    inherited=inherited_settings,
                    default_settings_path=qwen_default_system_settings_path(),
                )
            )
        except (RuntimeError, OSError, ValueError):
            # Keep whatever settings Qwen would load anyway rather than fail the launch.
            _logger.warning(
                "qwen-native: could not write the context-window settings for "
                "session %s; Qwen Code keeps its own default.",
                session_id,
                exc_info=True,
            )

    # The dual-output + input-file flags wire qwen to the bridge; any user
    # ``terminal_launch_args`` (e.g. ``-m <model>``) precede them. Approval stays
    # the default in-terminal prompt (the embedded pane shows it) — Omnigent-side
    # gating via ``confirmation_response`` is a follow-up (see design doc).
    qwen_args = [
        *(launch_config.terminal_launch_args or []),
        *resume_args,
        *mcp_args,
        "--input-file",
        str(in_path),
        "--json-file",
        str(out_path),
    ]
    # Inherit the agent's os_env so its declared sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured; with no sandbox declared the
    # terminal runs unsandboxed with the runner's environment.
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="qwen",
        session_key="main",
        resource_role=QWEN_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=qwen_command,
            args=qwen_args,
            env=qwen_env,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    # Advertise the tmux socket+target so interrupt (Escape) / stop (kill) can
    # reach this pane — message injection itself is file-based, not tmux.
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "qwen", "main")
        if instance is not None and instance.running:
            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )

    # Mirror the qwen TUI's conversation back into the Omnigent session so the
    # chat view tracks the embedded terminal. Host-spawned sessions have no CLI
    # client to start this, so the runner owns it — reusing the runner's own
    # server URL + refresh-capable auth.
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    server_url = _required_runner_env("RUNNER_SERVER_URL")
    _runner_auth = _RunnerDatabricksAuth(await asyncio.to_thread(_make_auth_token_factory))

    from omnigent.harnesses.qwen_native.bridge import qwen_session_recording_path
    from omnigent.harnesses.qwen_native.forwarder import (
        supervise_qwen_compaction_mirror,
        supervise_qwen_forwarder,
    )
    from omnigent.harnesses.qwen_native.permissions import supervise_qwen_approval_mirror

    qwen_recording_path = qwen_session_recording_path(qwen_session_id, workspace)

    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )

    async def _supervise_qwen_native_bridges() -> None:
        """Run the transcript forwarder, approval mirror, and compaction mirror together.

        All three are per-session, runner-owned, and self-healing (they catch and
        log their own failures rather than exiting); gathering them under one
        task keeps a single registration/cancellation handle
        (:func:`_register_auto_forwarder_task`) for session teardown. The
        forwarder mirrors qwen's replies onto the conversation; the approval
        mirror surfaces qwen's native ``can_use_tool`` prompts as web
        elicitations (see :mod:`omnigent.harnesses.qwen_native.permissions`); the compaction
        mirror tails qwen's chat recording for the ``chat_compression`` marker and
        posts the ``external_compaction_status: completed`` edge (see
        :func:`omnigent.harnesses.qwen_native.forwarder.supervise_qwen_compaction_mirror`).
        """
        await asyncio.gather(
            supervise_qwen_forwarder(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name="qwen-native-ui",
                auth=_runner_auth,
            ),
            supervise_qwen_approval_mirror(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                auth=_runner_auth,
            ),
            supervise_qwen_compaction_mirror(
                base_url=server_url,
                headers={},
                session_id=session_id,
                recording_path=qwen_recording_path,
                auth=_runner_auth,
            ),
        )

    _forwarder_task = asyncio.create_task(
        _supervise_qwen_native_bridges(),
        name=f"qwen-bridges-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created qwen terminal + forwarder/approval-mirror for session %s; task=%s",
        session_id,
        _forwarder_task.get_name(),
    )
    return terminal_view


async def _auto_create_copilot_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """
    Auto-create the copilot TUI terminal for a copilot-native session.

    Launches the interactive ``copilot`` CLI in a runner-owned tmux pane with a
    deterministic ``--session-id`` (or ``--resume`` on a recorded session).
    Web-UI turns are injected via tmux paste (see
    :mod:`omnigent.harnesses.copilot_native.bridge`); the transcript mirrors off
    copilot's ``$COPILOT_HOME/session-state/<id>/events.jsonl`` (see
    :mod:`omnigent.harnesses.copilot_native.forwarder`). Mirrors
    :func:`_auto_create_qwen_terminal`, minus the input-file bridge and the
    approval/compaction mirrors (approval stays in-pane in v1; compaction rides
    the same event stream and is folded into the forwarder).

    :param session_id: Session/conversation identifier.
    :param resource_registry: Session resource registry for launching the terminal.
    :param publish_event: Runner session event publisher.
    :param server_client: Runner Omnigent server client.
    :param ensure_comment_relay: Relay starter for the Omnigent MCP wiring.
    :param agent_spec: The session's resolved agent spec; its ``os_env`` is
        inherited by the terminal.
    :returns: Created terminal resource view.
    """
    from omnigent.harnesses.copilot_native.main import resolve_copilot_executable
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    # Tear down any forwarder left from a prior terminal for this session before
    # re-creating, so old and new tasks can't both mirror (double-posting), and
    # drop the prior terminal's stale forward cursor.
    await _cancel_auto_forwarder_task(session_id)
    from omnigent.harnesses.copilot_native.bridge import (
        bridge_dir_for_session_id,
        copilot_events_file,
        copilot_session_id_for_conversation,
        copilot_session_recording_exists,
        prepare_bridge_files,
        write_mcp_config,
        write_tmux_target,
    )
    from omnigent.harnesses.copilot_native.forwarder import clear_copilot_bridge_state

    bridge_dir = bridge_dir_for_session_id(session_id)
    clear_copilot_bridge_state(bridge_dir)
    prepare_bridge_files(bridge_dir)

    # ``_pi_native_launch_config`` is a generic session-snapshot reader
    # (workspace + terminal_launch_args); reused here, not Pi-specific.
    launch_config = await _pi_native_launch_config(
        harness="copilot-native",
        session_id=session_id,
        server_client=server_client,
    )
    workspace = os.path.realpath(str(launch_config.workspace))
    copilot_command = resolve_copilot_executable()

    # Resume the copilot TUI's own history on re-launch (resume / runner
    # restart) so the embedded pane shows the prior conversation, not a blank
    # prompt. Same ``external_session_id`` convention as claude-/codex-/qwen-
    # native, and like qwen copilot lets us *assign* the id via ``--session-id``,
    # so we mint a deterministic per-conversation one up front (a failed persist
    # self-heals — the id is recomputable). ``--resume`` is gated on the on-disk
    # session-state dir existing; copilot's events.jsonl is append-only across
    # launches so the forwarder's cursor stays valid and prior turns are never
    # re-mirrored. Forked clones get a fresh copilot session in v1 (no
    # synthesized recording — the transcript lives in the clone's Omnigent
    # items; rebuilding a resumable copilot session-state dir is a follow-up).
    existing_session_id = launch_config.external_session_id
    copilot_session_id = existing_session_id or copilot_session_id_for_conversation(session_id)
    if copilot_session_recording_exists(copilot_session_id):
        resume_args = ["--resume", copilot_session_id]
    else:
        resume_args = ["--session-id", copilot_session_id]
    if existing_session_id != copilot_session_id:
        # First launch (or a prior persist that didn't land): record the id so
        # the next resume reads it from the snapshot.
        await _persist_copilot_external_session_id(server_client, session_id, copilot_session_id)

    # Expose Omnigent's builtin tools (sys_*, load_skill, web_fetch, …) to
    # copilot via the shared MCP relay, passed through copilot's
    # ``--additional-mcp-config @<path>`` flag (the claude-/qwen-native model).
    # The config lives in the bridge dir — never the workspace — and augments
    # the user's ``~/.copilot/mcp-config.json`` for this session only. Written
    # before launch so the relay's ``bridge.json`` token exists when copilot
    # spawns ``serve-mcp``. Only when the relay will actually start
    # (``ensure_comment_relay`` present), else the registered server would be
    # dead — mirrors the qwen-/opencode-native gating.
    mcp_enabled = server_client is not None and ensure_comment_relay is not None
    mcp_args: list[str] = []
    if mcp_enabled:
        try:
            mcp_config = write_mcp_config(bridge_dir)
        except RuntimeError:
            # The bridge dir failed owner-only validation — degrade to no MCP
            # rather than crash the session.
            mcp_enabled = False
            _logger.warning(
                "copilot-native: bridge dir failed secure validation; skipping "
                "Omnigent MCP wiring for session %s.",
                session_id,
                exc_info=True,
            )
        else:
            mcp_args = ["--additional-mcp-config", f"@{mcp_config}"]

    # Any user ``terminal_launch_args`` (e.g. ``--model <id>``,
    # ``--reasoning-effort high``) precede the bridge flags. Approval stays the
    # default in-terminal prompt (the embedded pane shows it) — Omnigent-side
    # gating is a follow-up.
    copilot_args = [
        *(launch_config.terminal_launch_args or []),
        *resume_args,
        *mcp_args,
    ]
    # Inherit the agent's os_env so its declared sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="copilot",
        session_key="main",
        resource_role=COPILOT_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=copilot_command,
            args=copilot_args,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    # Advertise the tmux socket+target so injection / interrupt (Escape) / stop
    # (kill) can reach this pane.
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "copilot", "main")
        if instance is not None and instance.running:
            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )

    # Mirror the copilot TUI's conversation back into the Omnigent session so
    # the chat view tracks the embedded terminal. Host-spawned sessions have no
    # CLI client to start this, so the runner owns it — reusing the runner's
    # own server URL + refresh-capable auth.
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    server_url = _required_runner_env("RUNNER_SERVER_URL")
    _runner_auth = _RunnerDatabricksAuth(await asyncio.to_thread(_make_auth_token_factory))

    from omnigent.harnesses.copilot_native.forwarder import supervise_copilot_forwarder

    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )

    async def _warm_copilot_composer() -> None:
        """Answer the folder-trust dialog and let the composer settle.

        A fresh workspace opens on copilot's "Confirm folder trust" modal;
        without a warm-up it sits until the first web turn (or a keypress). Runs
        under the same registration handle as the forwarder for teardown.
        """
        from omnigent.harnesses.copilot_native.bridge import wait_for_ready

        await asyncio.to_thread(wait_for_ready, bridge_dir)

    async def _supervise_copilot_native_bridges() -> None:
        """Run the transcript forwarder and the composer warm-up together.

        Gathered under one task so a single registration/cancellation handle
        (:func:`_register_auto_forwarder_task`) covers teardown — the pattern
        :func:`_auto_create_qwen_terminal` uses for its bridge tasks.
        """
        await asyncio.gather(
            supervise_copilot_forwarder(
                base_url=server_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name="copilot-native-ui",
                events_file=copilot_events_file(copilot_session_id),
                auth=_runner_auth,
            ),
            _warm_copilot_composer(),
        )

    _forwarder_task = asyncio.create_task(
        _supervise_copilot_native_bridges(),
        name=f"copilot-bridges-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created copilot terminal + forwarder for session %s; task=%s",
        session_id,
        _forwarder_task.get_name(),
    )
    return terminal_view


async def _auto_create_genie_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """Create the ``genie`` native terminal for a session.

    Launches the Databricks Genie Code TUI under tmux — either ``genie
    resume <id>`` when a prior vendor session id was persisted (and its
    rollout file still exists), or a fresh ``genie`` launch whose session id
    is discovered from the newest rollout file after launch. Web-UI turns
    are injected via tmux paste (see
    :mod:`omnigent.harnesses.genie_native.bridge`); the transcript mirrors off
    the rollout file (see :mod:`omnigent.harnesses.genie_native.forwarder`).
    Mirrors :func:`_auto_create_copilot_terminal`, minus the MCP wiring (v1)
    and with discovery in place of a deterministic ``--session-id``.

    :param session_id: Session/conversation identifier.
    :param resource_registry: Session resource registry for launching the terminal.
    :param publish_event: Runner session event publisher.
    :param server_client: Runner Omnigent server client.
    :param ensure_comment_relay: Relay starter (accepted for signature parity;
        genie MCP wiring is a follow-up, so it is not used yet).
    :param agent_spec: The session's resolved agent spec; its ``os_env`` is
        inherited by the terminal.
    :returns: Created terminal resource view.
    """
    from omnigent.harnesses.genie_native.main import resolve_genie_executable
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    # Tear down any forwarder left from a prior terminal for this session before
    # re-creating, so old and new tasks can't both mirror (double-posting), and
    # drop the prior terminal's stale forward cursor.
    await _cancel_auto_forwarder_task(session_id)
    from omnigent.harnesses.genie_native.bridge import (
        bridge_dir_for_session_id,
        discover_new_rollout,
        genie_rollout_for_session,
        genie_session_recording_exists,
        prepare_bridge_files,
        write_tmux_target,
    )
    from omnigent.harnesses.genie_native.forwarder import clear_genie_bridge_state

    bridge_dir = bridge_dir_for_session_id(session_id)
    clear_genie_bridge_state(bridge_dir)
    prepare_bridge_files(bridge_dir)

    # ``_pi_native_launch_config`` is a generic session-snapshot reader
    # (workspace + terminal_launch_args); reused here, not Pi-specific.
    launch_config = await _pi_native_launch_config(
        harness="genie-native",
        session_id=session_id,
        server_client=server_client,
    )
    workspace = os.path.realpath(str(launch_config.workspace))
    genie_command = resolve_genie_executable()

    # Resume the genie TUI's own history on re-launch (resume / runner restart).
    # Same ``external_session_id`` convention as claude-/codex-/copilot-native,
    # but genie does not accept a caller-assigned id — the vendor mints one per
    # rollout (``rollout-<ts>-<uuid>.jsonl``), so the id is *discovered* from
    # the newest rollout for this workspace after a fresh launch and persisted
    # (below) for the next resume. ``genie resume`` is gated on the on-disk
    # rollout existing; its append-only file keeps the forwarder cursor valid.
    existing_session_id = launch_config.external_session_id
    genie_rollout: Path | None = None
    resume_args: list[str] = []
    if existing_session_id and genie_session_recording_exists(existing_session_id):
        resume_args = ["resume", existing_session_id]
        genie_rollout = genie_rollout_for_session(existing_session_id)

    # Any user ``terminal_launch_args`` (e.g. ``--profile <name>``,
    # ``--no-alt-screen``) precede the bridge flags. Approval stays the
    # default in-terminal prompt (the embedded pane shows it) — Omnigent-side
    # gating and MCP relay wiring are follow-ups.
    genie_args = [
        *(launch_config.terminal_launch_args or []),
        *resume_args,
    ]
    # Inherit the agent's os_env so its declared sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    launch_started_at = time.time()
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="genie",
        session_key="main",
        resource_role=GENIE_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=genie_command,
            args=genie_args,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    # Advertise the tmux socket+target so injection / interrupt (Escape) / stop
    # (kill) can reach this pane.
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "genie", "main")
        if instance is not None and instance.running:
            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )

    # Mirror the genie TUI's conversation back into the Omnigent session so
    # the chat view tracks the embedded terminal. Host-spawned sessions have no
    # CLI client to start this, so the runner owns it — reusing the runner's
    # own server URL + refresh-capable auth.
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    server_url = _required_runner_env("RUNNER_SERVER_URL")
    _runner_auth = _RunnerDatabricksAuth(await asyncio.to_thread(_make_auth_token_factory))

    from omnigent.harnesses.genie_native.forwarder import supervise_genie_forwarder

    if server_client is not None and ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
        )

    async def _discover_and_forward() -> None:
        """Resolve the rollout file, then run the transcript forwarder.

        On a fresh launch the vendor session id is unknown until genie writes
        its rollout, so discovery polls (bounded) before the forwarder starts;
        a discovered id is persisted for the next resume. A resume launch
        already knows its rollout and skips discovery. If discovery times out
        the terminal still works — only mirroring is skipped.
        """
        rollout = genie_rollout
        if rollout is None:
            discovered = await asyncio.to_thread(
                discover_new_rollout, workspace, after_mtime=launch_started_at
            )
            if discovered is None:
                _logger.warning(
                    "genie-native: no rollout discovered for session %s; "
                    "transcript mirroring disabled",
                    session_id,
                )
                return
            vendor_id, rollout = discovered
            await _persist_genie_external_session_id(server_client, session_id, vendor_id)
        await supervise_genie_forwarder(
            base_url=server_url,
            headers={},
            session_id=session_id,
            bridge_dir=bridge_dir,
            agent_name="genie-native-ui",
            rollout_file=rollout,
            auth=_runner_auth,
        )

    async def _warm_genie_composer() -> None:
        """Answer the profile picker and let the composer settle.

        A multi-profile setup opens on genie's "Select a profile" modal;
        without a warm-up it sits until the first web turn (or a keypress).
        Runs under the same registration handle as the forwarder for teardown.
        """
        from omnigent.harnesses.genie_native.bridge import wait_for_ready

        await asyncio.to_thread(wait_for_ready, bridge_dir)

    async def _supervise_genie_native_bridges() -> None:
        """Run the discovery+forwarder and the composer warm-up together.

        Gathered under one task so a single registration/cancellation handle
        (:func:`_register_auto_forwarder_task`) covers teardown — the pattern
        :func:`_auto_create_copilot_terminal` uses for its bridge tasks.
        """
        await asyncio.gather(
            _discover_and_forward(),
            _warm_genie_composer(),
        )

    _forwarder_task = asyncio.create_task(
        _supervise_genie_native_bridges(),
        name=f"genie-bridges-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created genie terminal + forwarder for session %s; task=%s",
        session_id,
        _forwarder_task.get_name(),
    )
    return terminal_view


async def _auto_create_kimi_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient | None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """
    Auto-create the Kimi TUI terminal for a kimi-native session.

    Launches ``kimi`` (no args → interactive TUI) in a runner-owned tmux pane,
    then advertises the pane's tmux socket+target so the kimi-native harness
    executor can inject web-UI turns into the same pane (tmux paste).

    The pane runs with a session-scoped ``KIMI_CODE_HOME`` (built by
    :func:`omnigent.harnesses.kimi_native.credentials.build_kimi_session_home`) that
    mirrors the user's global ``kimi login`` (symlinked ``oauth`` / providers)
    and adds the Omnigent tool-policy hooks — a ``PreToolUse`` deny-gate and a
    ``PermissionRequest`` read-only surface dispatched to
    :mod:`omnigent.harnesses.kimi_native.hook`. The hook subprocess reads its routing
    from ``hook_config.json`` in the bridge dir.

    A background forwarder (:func:`omnigent.harnesses.kimi_native.forwarder.
    supervise_kimi_forwarder`) tails kimi's per-session ``wire.jsonl`` transcript
    and mirrors each user prompt + assistant reply into the Omnigent chat, so the
    response shows in the web UI — not only the embedded terminal. Tool calls and
    reasoning are NOT mirrored (the embedded terminal renders those). NO MCP
    plumbing (upstream kimi has no per-spawn MCP config).

    :param session_id: Session/conversation identifier.
    :param resource_registry: Session resource registry for launching the
        terminal.
    :param publish_event: Runner session event publisher.
    :param server_client: Runner Omnigent server client (used only for the
        workspace snapshot read).
    :param ensure_comment_relay: Unused; kept for call-site parity with the
        other native auto-create helpers.
    :param agent_spec: The session's resolved agent spec. Its ``os_env`` is
        inherited by the terminal so a declared sandbox is honoured (model
        pinning via the kimi TUI is a follow-up).
    :returns: Created terminal resource view.
    """
    del ensure_comment_relay
    from omnigent.harnesses.kimi_native.bridge import (
        bridge_dir_for_session_id,
        write_hook_config,
        write_tmux_target,
    )
    from omnigent.harnesses.kimi_native.credentials import build_kimi_session_home
    from omnigent.harnesses.kimi_native.forwarder import (
        clear_kimi_bridge_state,
        supervise_kimi_forwarder,
    )
    from omnigent.harnesses.kimi_native.main import resolve_kimi_executable
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    bridge_dir = bridge_dir_for_session_id(session_id)
    # Stamp launch time before the TUI starts so the forwarder only adopts a kimi
    # session created for THIS launch. Tear down any prior forwarder + its line
    # offset so a re-created terminal tails the fresh wire log (mirrors cursor).
    launch_epoch_ms = int(time.time() * 1000)
    await _cancel_auto_forwarder_task(session_id)
    clear_kimi_bridge_state(bridge_dir)

    # ``_pi_native_launch_config`` is a generic session-snapshot reader
    # (workspace + terminal_launch_args); reused here, not Pi-specific.
    launch_config = await _pi_native_launch_config(
        harness="kimi-native",
        session_id=session_id,
        server_client=server_client,
    )
    workspace = os.path.realpath(str(launch_config.workspace))
    kimi_command = resolve_kimi_executable()
    # No subcommand: bare ``kimi`` launches the interactive TUI. Pass-through
    # launch args (``omnigent kimi -- <args>``) are persisted on the session
    # snapshot and threaded here.
    kimi_args = list(launch_config.terminal_launch_args or [])

    # Wire the Omnigent tool-policy hooks: kimi reads a single
    # ``$KIMI_CODE_HOME/config.toml``, so point it at a session-scoped home that
    # mirrors the user's global kimi config (symlinked auth) plus a PreToolUse
    # deny-gate and a PermissionRequest read-only surface, both dispatched to
    # ``omnigent.harnesses.kimi_native.hook``. The hook subprocess reads the server URL +
    # auth + session id from ``hook_config.json`` in the bridge dir, so persist
    # those first. The hook gets a one-shot token snapshot (a quick
    # request/reply, like claude-native's permission hook); ``None`` factory is
    # a safe no-op for local unauthenticated runs.
    server_url = os.environ.get("RUNNER_SERVER_URL", "http://localhost:6767").rstrip("/")
    _auth_factory = await asyncio.to_thread(_make_auth_token_factory)
    _auth_token = await asyncio.to_thread(_auth_factory) if _auth_factory is not None else None
    # The hook subprocess replays these static headers from its config (no
    # refresh-capable httpx.Auth of its own); the helper pairs the bearer with
    # the workspace-routing header so neither is dropped.
    from omnigent.cli_auth import databricks_request_headers

    _runner_headers = databricks_request_headers(server_url, bearer_token=_auth_token)
    write_hook_config(
        bridge_dir,
        server_url=server_url,
        headers=_runner_headers,
        session_id=session_id,
    )
    kimi_env = build_kimi_session_home(
        bridge_dir / "kimi-code-home",
        bridge_dir=bridge_dir,
    )
    # Inherit the agent's os_env so its declared sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured. Without ``sandbox`` here
    # and ``parent_os_env`` below, launch_required_terminal falls back to
    # _default_sandbox_for_platform (linux_bwrap), overriding the YAML config.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="kimi",
        session_key="main",
        resource_role=KIMI_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=kimi_command,
            args=kimi_args,
            env=kimi_env,
            scrollback=100_000,
            tmux_allow_passthrough=True,
            tmux_start_on_attach=False,
        ),
    )
    # Advertise the tmux socket+target so the kimi-native harness executor can
    # inject web-UI messages into this same pane (tmux paste), wiring the web
    # chat box to the running TUI.
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is not None:
        instance = terminal_registry.get(session_id, "kimi", "main")
        if instance is not None and instance.running:
            write_tmux_target(
                bridge_dir,
                socket_path=instance.socket_path,
                tmux_target=instance.tmux_target,
            )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )

    # Mirror the kimi TUI transcript into the Omnigent chat: tail the per-session
    # wire.jsonl and POST each user/assistant turn, so the reply renders in the
    # web UI (not just the embedded pane). Reuses the shared auto-forwarder
    # registry so terminal teardown / stop cancels it. Unlike the hook's static
    # snapshot, the forwarder gets refresh-capable auth (like qwen/claude) so
    # its idle/failed edges survive bearer-token expiry, plus a pane-liveness
    # probe so a mid-turn pane death posts a failed edge.
    def _kimi_pane_alive() -> bool:
        registry = resource_registry.terminal_registry
        if registry is None:
            return True
        pane = registry.get(session_id, "kimi", "main")
        return pane is not None and pane.running

    _forwarder_task = asyncio.create_task(
        supervise_kimi_forwarder(
            base_url=server_url,
            headers={},
            session_id=session_id,
            bridge_dir=bridge_dir,
            kimi_home=bridge_dir / "kimi-code-home",
            workspace=workspace,
            launch_epoch_ms=launch_epoch_ms,
            auth=_RunnerDatabricksAuth(_auth_factory),
            pane_alive=_kimi_pane_alive,
        ),
        name=f"kimi-forwarder-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info("Auto-created kimi terminal + forwarder for session %s", session_id)
    return terminal_view


class _CodexNativeTuiLaunch(NamedTuple):
    view: SessionResourceView
    terminal_instance: TerminalInstance | None
    thread_start_timeout_seconds: float | None


def _codex_exit_watch_decision(
    *,
    terminal_registry_present: bool,
    instance: TerminalInstance | None,
    launched_socket: object,
) -> tuple[TerminalInstance | None, str | None]:
    """Decide whether an instance may arm discovery's terminal-exit fast-fail.

    Returns ``(instance, None)`` when the instance is trustworthy, else
    ``(None, reason)``. Only a *definitive* socket mismatch discards a live
    instance: the launched socket disagreeing with a known registry socket.
    A missing/unknown launched socket must not disarm — the earlier guard
    compared ``str(instance.socket_path)`` against a bare
    ``metadata.get("tmux_socket")`` and would have discarded a healthy
    instance whenever that key was absent (``str(path) != None`` is always
    true). The normal launch path projects the socket via
    :func:`terminal_resource_view`, so that key is present in practice; this
    is defensive hardening against any launch path that omits it, paired with
    a ``codex_startup_exit_watch_unarmed`` event so a disarmed launch is
    observable rather than surfacing only as a thread-start timeout. A
    registry miss (no instance) or an absent registry also leaves fast-fail
    unarmed, each with its own reason code.
    """
    if not terminal_registry_present:
        return None, "no_terminal_registry"
    if instance is None:
        return None, "registry_miss"
    if launched_socket is not None and str(instance.socket_path) != str(launched_socket):
        return None, "socket_mismatch"
    return instance, None


@dataclasses.dataclass(frozen=True)
class _CodexTerminalCli:
    """
    Configured launch of a runner-owned Codex TUI.

    :param command: Configured ``harness.codex-native.command`` wrapper, e.g.
        ``"user-codex-wrapper"``, or ``None`` to run the app-server's Codex binary.
    :param wrapper_args: Arguments passed verbatim to the wrapper, e.g. ``("codex", "--")``.
    :param codex_args: Configured Codex arguments whose permissions can be applied at preload.
    :param codex_cli_version: Probed wrapper Codex version on a wrapped resume,
        otherwise the app-server's, e.g. ``(0, 154, 0)``; ``None`` when unknown.
    """

    command: str | None
    wrapper_args: tuple[str, ...]
    codex_args: tuple[str, ...]
    codex_cli_version: tuple[int, int, int] | None


async def _resolve_codex_terminal_cli(
    *,
    workspace: str,
    app_server: CodexNativeAppServer,
    resume: bool,
) -> _CodexTerminalCli:
    """
    Read the configured Codex TUI launch for a session workspace.

    A configured wrapper can run a different Codex than the app-server, so a
    resume probes the wrapper itself to decide which resume args it accepts.

    :param workspace: Session workspace whose project config applies, e.g.
        ``"/Users/me/repo"``.
    :param app_server: App-server the TUI attaches to.
    :param resume: ``True`` when the TUI resumes an existing thread.
    :returns: The configured command, its args, and the TUI's Codex version.
    """
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import (
        resolve_harness_args,
        resolve_harness_config,
    )
    from omnigent.harnesses.codex_native.app_server import (
        codex_remote_resume_omits_permission_args,
    )
    from omnigent.inner.codex_executor import _codex_cli_version

    # Read project config from the session workspace; the runner's cwd may be gone.
    cfg = load_effective_config(workspace=workspace)
    # Honor configured wrappers while keeping the host-provisioned binary
    # immune to ambient OMNIGENT_CODEX_PATH overrides.
    _, overrides = resolve_harness_config(cfg)
    raw_command = (overrides.get("codex-native") or {}).get("command")
    command = raw_command.strip() if isinstance(raw_command, str) and raw_command.strip() else None
    configured_args = tuple(resolve_harness_args("codex-native", (), cfg=cfg))
    if command is None:
        return _CodexTerminalCli(
            command=None,
            wrapper_args=(),
            codex_args=configured_args,
            codex_cli_version=app_server.codex_cli_version,
        )
    wrapper_end = len(configured_args)
    if not resume:
        codex_cli_version = app_server.codex_cli_version
    else:
        codex_cli_version = await _codex_cli_version(command, *configured_args)
        if codex_cli_version is None:
            codex_cli_version = app_server.codex_cli_version
            _logger.info(
                "Codex resume: configured command %r reported no Codex version; "
                "retaining the app-server-based compatibility fallback",
                command,
            )
        if codex_remote_resume_omits_permission_args(codex_cli_version):
            # An outer launcher can have its own "--" and permission-like flags.
            for index in range(1, len(configured_args)):
                if configured_args[index - 1 : index + 1] == ("codex", "--"):
                    wrapper_end = index + 1
                    break
    return _CodexTerminalCli(
        command=command,
        wrapper_args=configured_args[:wrapper_end],
        codex_args=configured_args[wrapper_end:],
        codex_cli_version=codex_cli_version,
    )


async def _launch_codex_native_tui(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    app_server: CodexNativeAppServer,
    launch_config: _CodexNativeLaunchConfig,
    bridge_dir: Path,
    thread_id: str | None,
    agent_spec: AgentSpec | ResolvedSpec | None,
    login_required: bool = False,
    terminal_cli: _CodexTerminalCli | None = None,
) -> _CodexNativeTuiLaunch:
    """Attach a terminal to an app-server without owning its lifecycle."""
    from omnigent.harnesses.codex_native.app_server import (
        _MIN_BYPASS_HOOK_TRUST_CODEX_VERSION,
        _format_codex_version,
        build_codex_remote_args,
        codex_terminal_env,
    )
    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_CONFIGURED_COMMAND_STARTUP_TIMEOUT_SECONDS,
        codex_terminal_interactive,
    )
    from omnigent.harnesses.codex_native.launch_args import redact_codex_launch_args
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    codex_ws_url = app_server.listen_url
    assert codex_ws_url is not None
    workspace = str(launch_config.workspace)
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    # Apply configured wrappers to both cold start and recovery.
    if terminal_cli is None:
        terminal_cli = await _resolve_codex_terminal_cli(
            workspace=workspace, app_server=app_server, resume=thread_id is not None
        )
    # A wrapper whose version probe failed keeps the app-server's hook-trust decision.
    hook_trust_version = terminal_cli.codex_cli_version or app_server.codex_cli_version
    codex_remote_args = build_codex_remote_args(
        codex_args=tuple(launch_config.terminal_launch_args or ()),
        thread_id=thread_id,
        remote_url=codex_ws_url,
        bypass_sandbox=launch_config.bypass_sandbox,
        # The remote TUI needs the app-server's provider and cannot answer an update prompt.
        config_overrides=(
            *app_server.config_overrides,
            "check_for_update_on_startup=false",
        ),
        codex_cli_version=terminal_cli.codex_cli_version,
        # The runner provisions and trusts these hooks. An unknown CLI version
        # must not strand a headless session behind an interactive trust prompt.
        bypass_hook_trust=(
            hook_trust_version is None
            or hook_trust_version >= _MIN_BYPASS_HOOK_TRUST_CODEX_VERSION
        ),
        configured_codex_args=terminal_cli.codex_args,
    )
    configured_codex_command = terminal_cli.command
    codex_command = configured_codex_command or app_server.codex_path
    thread_start_timeout_seconds = (
        CODEX_NATIVE_CONFIGURED_COMMAND_STARTUP_TIMEOUT_SECONDS
        if configured_codex_command is not None and not login_required
        else None
    )
    if configured_codex_command is not None:
        if thread_id is not None:
            _logger.info(
                "Codex resume: bridge state is preloaded before configured "
                "command %r starts; no bridge-state wait extension is needed "
                "(session %s)",
                configured_codex_command,
                session_id,
            )
        elif login_required:
            _logger.info(
                "Codex startup: configured command %r requires interactive "
                "login; preserving the unbounded sign-in wait (session %s)",
                configured_codex_command,
                session_id,
            )
        elif thread_start_timeout_seconds is not None:
            _logger.info(
                "Codex startup: configured command %r gets a %.0fs "
                "thread-start budget (session %s)",
                configured_codex_command,
                thread_start_timeout_seconds,
                session_id,
            )
    codex_launch_args = [*terminal_cli.wrapper_args, *codex_remote_args]
    loggable_launch_args = shlex.join(redact_codex_launch_args(codex_launch_args))
    _logger.info(
        "Codex terminal launch: session=%s command=%s codex_cli_version=%s resume=%s args=%s",
        session_id,
        codex_command,
        _format_codex_version(terminal_cli.codex_cli_version),
        thread_id is not None,
        loggable_launch_args,
        extra=debug_event(
            "codex_terminal_launch",
            session_id=session_id,
            command=codex_command,
            codex_cli_version=_format_codex_version(terminal_cli.codex_cli_version),
            resume=thread_id is not None,
            args=loggable_launch_args,
        ),
    )
    terminal_view = await resource_registry.launch_auxiliary_terminal(
        session_id=session_id,
        terminal_name="codex",
        session_key="main",
        resource_role=CODEX_NATIVE_TERMINAL_ROLE,
        parent_os_env=agent_os_env,
        spec=TerminalEnvSpec(
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=workspace,
                sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
            ),
            command=codex_command,
            args=codex_launch_args,
            env=codex_terminal_env(app_server),
            # Match the local ``omnigent codex`` terminal scrollback.
            scrollback=100_000,
            # Preserve the final frame and exit status until lifecycle cleanup.
            keep_alive_after_exit=True,
            # Enable tmux passthrough so the Codex TUI's escape sequences
            # reach the web xterm.
            tmux_allow_passthrough=True,
            # Let the initial render settle detached so attaching over the
            # runner tunnel does not starve its heartbeat with startup traffic.
            tmux_start_on_attach=False,
        ),
    )
    terminal_registry = getattr(resource_registry, "terminal_registry", None)
    registry_instance = (
        terminal_registry.get(session_id, "codex", "main")
        if terminal_registry is not None
        else None
    )
    # ``terminal_instance`` arms discovery's exit-detection race
    # (:func:`_wait_for_codex_thread_or_terminal_exit`), which fails a launch
    # the instant its TUI exits instead of waiting out the full thread-start
    # budget.
    terminal_instance, exit_watch_unarmed_reason = _codex_exit_watch_decision(
        terminal_registry_present=terminal_registry is not None,
        instance=registry_instance,
        launched_socket=terminal_view.metadata.get("tmux_socket"),
    )
    if exit_watch_unarmed_reason is not None:
        _logger.warning(
            "Codex startup exit-detection unarmed (%s) for session %s; a TUI that "
            "exits before creating a thread will surface only at the thread-start "
            "timeout, not immediately",
            exit_watch_unarmed_reason,
            session_id,
            extra=debug_event(
                "codex_startup_exit_watch_unarmed",
                session_id=session_id,
                harness="codex-native",
                reason=exit_watch_unarmed_reason,
            ),
        )
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )
    _schedule_terminal_interactive_observer(
        session_id=session_id,
        resource_registry=resource_registry,
        terminal_name="codex",
        session_key="main",
        harness="codex-native",
        readiness_signal="codex_composer",
        is_interactive=lambda pane: codex_terminal_interactive(bridge_dir, pane),
    )
    return _CodexNativeTuiLaunch(terminal_view, terminal_instance, thread_start_timeout_seconds)


async def _relaunch_codex_native_tui_on_thread(
    session_id: str,
    thread_id: str,
    *,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    app_server: CodexNativeAppServer,
    launch_config: _CodexNativeLaunchConfig,
    bridge_dir: Path,
    agent_spec: AgentSpec | ResolvedSpec | None,
) -> None:
    """
    Replace a session's Codex TUI with one resuming *thread_id* on the same app-server.

    :param session_id: Session now owning the TUI, e.g. ``"conv_new"``.
    :param thread_id: Codex thread the TUI should show, e.g. ``"thread_fresh"``.
    :param resource_registry: Registry holding the session's terminal.
    :param publish_event: The runner's per-session SSE emitter.
    :param app_server: Live app-server the TUI attaches to.
    :param launch_config: The original launch's configuration.
    :param bridge_dir: Native Codex bridge directory.
    :param agent_spec: Agent spec for the terminal's OS environment.
    :returns: None.
    :raises Exception: If the replacement fails to launch; the native-terminal ensure
        path can then recreate the pane on the same app-server.
    """
    from omnigent.runner.tool_dispatch import _publish_terminal_deleted_event

    # Resolve before closing so the session spends as little time as possible without a TUI.
    terminal_cli = await _resolve_codex_terminal_cli(
        workspace=str(launch_config.workspace), app_server=app_server, resume=True
    )
    await resource_registry.close_terminal(session_id, terminal_resource_id("codex", "main"))
    # The replacement reuses the terminal id; viewers remount only after seeing it removed.
    _publish_terminal_deleted_event(
        conversation_id=session_id,
        terminal_name="codex",
        session_key="main",
        publish_event=publish_event,
    )
    await _launch_codex_native_tui(
        session_id,
        resource_registry,
        publish_event,
        app_server=app_server,
        launch_config=launch_config,
        bridge_dir=bridge_dir,
        thread_id=thread_id,
        agent_spec=agent_spec,
        terminal_cli=terminal_cli,
    )


#: Waits between ``thread/resume`` retries when codex finds no rollout for a
#: thread whose rollout the runner just wrote.
_CODEX_MISSING_ROLLOUT_RETRY_DELAYS_S: tuple[float, ...] = (0.5, 1.0, 2.0)


async def _link_codex_framework_skills(
    session_id: str,
    *,
    bundle_dir: Path | None,
    agent_spec: object,
    server_client: httpx.AsyncClient | None,
    codex_home: Path,
    skills_filter: str | list[str],
) -> None:
    """Reconcile the bundle's and the per-bridge Codex home's skill links.

    Runs on every terminal launch, a TUI recreated on a live app-server included,
    so a framework skill the server turned on or off since the last one follows.
    """
    # Link the bundle's skills into the per-bridge CODEX_HOME before the
    # app-server boots — Codex discovers ``$CODEX_HOME/skills/<name>/``
    # at startup. This is the codex-native mirror of the wrapped codex
    # executor's skill population; the native CLI otherwise sees zero
    # bundled skills. Best-effort: a skill-link failure must not break
    # the terminal launch.
    from omnigent.inner.codex_executor import (
        _codex_home_config_source_from_env,
        populate_codex_skills_from_bundle,
    )

    if bundle_dir is not None:
        from omnigent.runner.journal_tools import (
            server_session_triggers_enabled,
            server_workflows_enabled,
        )

        spec = _unwrap_resolved_spec(agent_spec)
        try:
            # Every fresh launch, a re-ensure after its pane exited included, links the
            # framework skills the server enables now and removes the ones it turned off.
            _ensure_orchestrator_skills_in_bundle(
                bundle_dir,
                agent_spec,
                workflows_enabled=(
                    isinstance(spec, AgentSpec)
                    and spec.tool_groups.journal
                    and await server_workflows_enabled(server_client)
                ),
                session_triggers_enabled=(
                    isinstance(spec, AgentSpec)
                    and spec.tool_groups.scheduled_tasks
                    and await server_session_triggers_enabled(server_client)
                ),
                session_skills=latest_session_skills(session_id),
            )
        except OSError:
            _logger.warning("Could not link framework skills for %s", session_id, exc_info=True)
        # The per-bridge Codex home outlives a pane; population only adds links.
        _drop_disabled_framework_skill_links(bundle_dir, codex_home / "skills")
    try:
        # Native Codex honors $CODEX_HOME; seed skills from that resolved home
        # (not a hardcoded ~/.codex) so the terminal and the web menu list the
        # same host skills.
        populate_codex_skills_from_bundle(
            codex_home,
            bundle_dir,
            skills_filter,
            source_codex_home=_codex_home_config_source_from_env(),
        )
    except OSError:
        _logger.warning(
            "Could not populate codex skills for %s; native Codex will see no bundled skills",
            session_id,
            exc_info=True,
        )


def _one_model_listing_per_launch(
    launch: Callable[..., Awaitable[SessionResourceView]],
) -> Callable[..., Awaitable[SessionResourceView]]:
    """Run a Codex launch so it asks each workspace for its model list at most once."""

    @functools.wraps(launch)
    async def scoped(*args: Any, **kwargs: Any) -> SessionResourceView:
        from omnigent.harnesses.codex_native.app_server import codex_launch_listing_scope

        with codex_launch_listing_scope():
            return await launch(*args, **kwargs)

    return scoped


@_one_model_listing_per_launch
async def _auto_create_codex_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    bundle_dir: Path | None = None,
    skills_filter: str | list[str] = "all",
    agent_spec: AgentSpec | ResolvedSpec | None = None,
    server_client: httpx.AsyncClient | None = None,
    session_init: RunnerSessionInitEnvelope | None = None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    auto_compact_window: int | None = None,
    auto_compact_disabled: bool = False,
) -> SessionResourceView:
    """
    Auto-create a Codex terminal for a codex-native session.

    Called when the runner receives a codex-native session via
    ``POST /v1/sessions`` or an explicit terminal ensure request and no
    terminal exists yet. Mirrors :func:`_auto_create_claude_terminal`: it
    boots a Codex app-server, registers the Codex TUI as a streamable
    terminal resource attached to that app-server, then runs the transcript
    forwarder so the chat and terminal share one thread. An exited TUI
    reuses its live app-server and forwarder.

    Fresh sessions launch without a thread id so the TUI owns thread
    creation; resume sessions launch with the persisted Codex thread id,
    falling back to a fresh thread when Codex cannot read that thread's
    rollout (see :func:`is_unreadable_thread_error`). The runner does not
    pre-create a thread, because ``codex resume`` of a thread with no
    rollout yet exits the TUI (leaving a dead pane).

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param resource_registry: Session resource registry used to launch
        the Codex terminal resource.
    :param publish_event: The runner's per-session SSE emitter, used to
        surface the new terminal on the live stream (the Omnigent relay
        republishes it to the web UI) so the Terminal toggle enables
        without a refresh.
    :param bundle_dir: Materialized agent-bundle root when the session's
        agent ships a ``skills/`` directory, resolved by the caller
        (which has the runner's spec resolver). Its skills are linked
        into the per-bridge ``$CODEX_HOME/skills/`` before the
        app-server boots so the native Codex discovers them — matching
        the wrapped ``codex`` executor. ``None`` exposes no bundle skills.
    :param skills_filter: The agent spec's ``skills_filter`` (``"all"``
        / ``"none"`` / list of skill names), honoured when populating
        ``$CODEX_HOME/skills/``. Defaults to ``"all"``.
    :param agent_spec: Optional resolved agent spec for the session.
        When provided, its executor model is used as the Codex app-server
        default, e.g. ``"gpt-5.4-mini"``.
    :param server_client: Runner's Omnigent server HTTP client. Used to read
        persisted launch args and the native thread id.
    :param session_init: Snapshot supplied for this initialization. Later
        terminal ensures omit it to read updated configuration from the server.
    :returns: The created terminal resource view.
    """
    import socket as _socket
    from pathlib import Path

    # A relaunch after an in-place upgrade must not import new code into an
    # old process: the first launch loads the resume/fork module graph too.
    import omnigent.harnesses.codex_native.main as _codex_native_main  # noqa: F401
    import omnigent.harnesses.codex_native.process_registry as _process_registry  # noqa: F401
    from omnigent.harnesses.codex_native.app_server import (
        CodexAppServerClient,
        CodexAppServerResponseError,
        apply_codex_thread_effort,
        build_codex_native_server,
        codex_remote_resume_omits_permission_args,
        codex_session_meta_model_provider,
        fresh_codex_launch_catalog,
        is_missing_rollout_error,
        is_unreadable_thread_error,
        native_codex_launch_pins_model_provider,
        preload_codex_thread_for_resume,
        resolve_native_codex_launch,
    )
    from omnigent.harnesses.codex_native.bridge import (
        CodexNativeBridgeState,
        clear_bridge_state,
        codex_home_for_bridge_dir,
        prepare_bridge_dir,
        read_bridge_state,
        socket_path_for_bridge_dir,
        write_bridge_startup_timeout,
        write_bridge_state,
    )
    from omnigent.inner.codex_executor import codex_extended_catalog_env

    launch_config = await _codex_native_launch_config(
        session_id=session_id,
        server_client=server_client,
        session_init=session_init,
        auto_compact_window=auto_compact_window,
        auto_compact_disabled=auto_compact_disabled,
    )
    original_external_session_id = launch_config.external_session_id
    workspace = str(launch_config.workspace)
    bridge_dir = prepare_bridge_dir(launch_config.bridge_id or session_id)
    socket_path = socket_path_for_bridge_dir(bridge_dir)
    codex_home = codex_home_for_bridge_dir(bridge_dir)
    bridge_state = read_bridge_state(bridge_dir)
    backend_key = _codex_backend_key_for_session(session_id, bridge_state)
    app_server = _AUTO_CODEX_APP_SERVERS.get(backend_key)
    forwarder = _AUTO_FORWARDER_TASKS.get(backend_key)
    process = getattr(app_server, "proc", None)
    memory_preference = await _session_memory_opted_out(agent_spec, server_client, session_id)
    if (
        app_server is not None
        and process is not None
        and process.returncode is None
        and forwarder is not None
        and not forwarder.done()
        and bridge_state is not None
        and bridge_state.thread_id == launch_config.external_session_id
        and bridge_state.socket_path == app_server.listen_url
        and bridge_state.codex_home == str(app_server.codex_home)
    ):
        # The TUI is auxiliary: replacing it must not restart an active turn,
        # reinitialize MCP, or cancel transcript forwarding. The skill links still
        # follow the server's flags, as on a fresh launch.
        await _link_codex_framework_skills(
            session_id,
            bundle_dir=bundle_dir,
            agent_spec=_memory_skill_spec(agent_spec, memory_preference),
            server_client=server_client,
            codex_home=codex_home,
            skills_filter=skills_filter,
        )
        if ensure_comment_relay is not None:
            await ensure_comment_relay(
                session_id,
                explicit_bridge_dir=bridge_dir,
                await_notify=False,
                memory_suppressed=memory_preference is not False,
            )
        _logger.info(
            "Recreating Codex terminal on existing app-server for session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        launched = await _launch_codex_native_tui(
            session_id,
            resource_registry,
            publish_event,
            app_server=app_server,
            launch_config=launch_config,
            bridge_dir=bridge_dir,
            thread_id=bridge_state.thread_id,
            agent_spec=agent_spec,
        )
        return launched.view
    # Route across all offerings: a configured provider (omnigent setup),
    # a Databricks ucode profile from provider config, or Codex's own
    # login — parity with the in-process codex harness and the CLI path.
    # Resolved before the fork/cold-resume branches below so any rollout
    # synthesis can stamp session_meta.model_provider with the provider
    # this launch actually routes through.
    unpinned_model = _codex_native_model_from_spec(agent_spec)
    default_model = launch_config.model_override or unpinned_model
    # Thread the spec so its executor.auth / legacy profile win over
    # machine-level config, parity with the in-process harness (#2744).
    _launch_spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    _codex_terminal_args = launch_config.terminal_launch_args or ()
    _codex_launch = await asyncio.to_thread(
        resolve_native_codex_launch,
        model=default_model,
        spec=_launch_spec,
        terminal_launch_args=_codex_terminal_args,
    )
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config

    codex_binding = binding_for_harness(load_runtime_inference_config(), "codex-native")
    from omnigent.inner.codex_executor import _find_codex_cli

    _codex_cli_path = _find_codex_cli()
    _catalog_launch = None
    _fresh_codex_catalog: list[_JsonObject] | None = None
    try:
        _catalog_launch = await asyncio.to_thread(
            resolve_native_codex_launch,
            model=None,
            spec=_launch_spec,
            terminal_launch_args=_codex_terminal_args,
        )
        _fresh_codex_catalog = fresh_codex_launch_catalog(
            codex_path=_codex_cli_path,
            launch=_catalog_launch,
        )
    except Exception:  # startup falls back to codex's migration probe
        _logger.debug(
            "fresh codex launch catalog unavailable for session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
    pick_to_reset: str | None = None
    model_reset_notice: str | None = None
    # Validate an explicit pick against the launch's model list. A Default launch on
    # codex's own login pins the account default, so a ``model =`` line copied from the
    # shared config never governs it. Profile shapes resolve their default when built.
    if codex_binding is None and (
        launch_config.model_override
        or (_codex_launch.model is None and _codex_launch.profile is None)
    ):
        from omnigent.harnesses.codex_native.app_server import codex_launch_models
        from omnigent.models.codex_model_vocabulary import (
            codex_reachable_model_slug,
            codex_spawn_model,
            qualified_codex_namesake,
        )
        from omnigent.models.model_catalog_store import default_row

        _launch_models = None
        try:
            if _catalog_launch is None:
                _catalog_launch = await asyncio.to_thread(
                    resolve_native_codex_launch,
                    model=None,
                    spec=_launch_spec,
                    terminal_launch_args=_codex_terminal_args,
                )
            # The list and any reload must use this session's provider.
            _launch_models = await codex_launch_models(
                codex_path=_codex_cli_path, launch=_catalog_launch
            )
        except Exception:  # discovery must not prevent a launch
            _logger.warning(
                "codex launch model list unavailable for session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        if launch_config.model_override and _launch_models is not None:
            pick = launch_config.model_override
            reachable = codex_reachable_model_slug(pick, _launch_models.rows)
            if reachable is None and _launch_models.stale and _catalog_launch is not None:
                _launch_models = await codex_launch_models(
                    codex_path=_codex_cli_path, launch=_catalog_launch, reload=True
                )
                if _launch_models is not None:
                    reachable = codex_reachable_model_slug(pick, _launch_models.rows)
            if _launch_models is None or (reachable is None and _launch_models.cached_fallback):
                # Only a live list can retire the pick; Codex or the gateway reports a real miss.
                _logger.warning(
                    "codex-native: no live model list confirms the pick %r for session %s; "
                    "launching on the pick",
                    pick,
                    session_id,
                    extra={"session_id": session_id},
                )
            elif reachable is None and (
                namesake := qualified_codex_namesake(pick, _launch_models.rows)
            ):
                _logger.info("Mapping Codex pick %r to qualified namesake %r", pick, namesake)
                _codex_launch = await asyncio.to_thread(
                    resolve_native_codex_launch,
                    model=namesake,
                    spec=_launch_spec,
                    terminal_launch_args=_codex_terminal_args,
                )
            elif reachable is None:
                # Re-resolve so provider overrides cannot retain the old model.
                listed = _launch_models.rows
                fallback_model = unpinned_model
                if (
                    fallback_model is not None
                    and codex_reachable_model_slug(fallback_model, listed) is None
                ):
                    # `omnigent codex --model` pins the same id in the spec, so
                    # falling back to it would relaunch the unlisted model.
                    fallback_model = None
                listed_default = default_row(listed)
                if fallback_model is None and _codex_launch.profile is not None and listed_default:
                    # Pin the workspace default so the notice names the model that runs.
                    fallback_model = str(listed_default["id"])
                _codex_launch = await asyncio.to_thread(
                    resolve_native_codex_launch,
                    model=fallback_model,
                    spec=_launch_spec,
                    terminal_launch_args=_codex_terminal_args,
                )
                pick_to_reset = pick
                offered = ", ".join(str(row.get("id") or row.get("model") or "") for row in listed)
                _logger.warning(
                    "codex-native: model pick %r for session %s is not in the launch's "
                    "model list (it offers: %s); launching on the default and resetting "
                    "the pick after terminal launch",
                    pick,
                    session_id,
                    offered,
                    extra={"session_id": session_id},
                )
        _codex_catalog: list[_JsonObject] | None = None
        _codex_catalog_was_stale = False
        if _launch_models is not None and _codex_launch.profile is None:
            # A workspace listing is not Codex's model/list, so only Codex rows seed the launch.
            _codex_catalog, _codex_catalog_was_stale = _launch_models.rows, _launch_models.stale
        if _codex_launch.model is None and _codex_launch.profile is None and _codex_catalog:
            # A Default resume keeps its reported model while a fresh list offers it,
            # or its unique namesake across the system.ai boundary; a stale list may
            # still name a model retired since it was cached.
            _resumed_slug = (
                (
                    codex_reachable_model_slug(launch_config.reported_model, _codex_catalog)
                    or qualified_codex_namesake(launch_config.reported_model, _codex_catalog)
                )
                if launch_config.reported_model
                and launch_config.external_session_id is not None
                and launch_config.model_override is None
                and unpinned_model is None
                and not _codex_catalog_was_stale
                else None
            )
            if _resumed_slug is not None:
                _logger.info(
                    "codex session=%s resumes on its reported model %r",
                    session_id,
                    _resumed_slug,
                    extra={"session_id": session_id},
                )
                _codex_launch = dataclasses.replace(_codex_launch, model=_resumed_slug)
            # Same staleness rule as the claude branch: never convert a stale
            # entry's default into an explicit model pin.
            elif _codex_catalog_was_stale:
                _logger.info(
                    "codex catalog for session=%s is stale; deferring the Default "
                    "launch to codex's own default model",
                    session_id,
                )
            else:
                _catalog_default = default_row(_codex_catalog)
                _default_id = (
                    str(_catalog_default.get("id") or _catalog_default.get("model") or "") or None
                    if _catalog_default is not None
                    else None
                )
                if _default_id:
                    _codex_launch = dataclasses.replace(_codex_launch, model=_default_id)
        if _codex_catalog and not _codex_catalog_was_stale:
            _fresh_codex_catalog = _codex_catalog
        if pick_to_reset is not None:
            launched = _codex_launch.model
            launched_label = (
                (codex_spawn_model(launched) or launched) if launched else "the default model"
            )
            model_reset_notice = (
                f"{pick_to_reset} isn't available on this host; using {launched_label}."
            )
    _session_meta_provider = codex_session_meta_model_provider(_codex_launch)
    # Cancel any surviving forwarder first so its teardown closes the OLD app-server,
    # not the one registered below — and so it can't mirror alongside the new one.
    await _cancel_auto_forwarder_task(session_id)
    if backend_key != session_id:
        await _cancel_auto_forwarder_task(backend_key)
    clear_bridge_state(bridge_dir)
    # Only a resume can conflict with a stale writer for the same Codex thread.
    # Fresh sessions have no thread writer to recover and must not pay for a
    # machine-wide ``ps`` scan on their terminal-interactivity path.
    if launch_config.external_session_id is not None:
        from omnigent.harnesses.codex_native.process_registry import (
            reap_codex_native_processes_for_state_dir,
        )

        session_reap_started_at = time.monotonic()
        session_reaped_processes = await asyncio.to_thread(
            reap_codex_native_processes_for_state_dir,
            bridge_dir,
        )
        session_reap_elapsed_ms = int((time.monotonic() - session_reap_started_at) * 1000)
        _logger.info(
            "Codex same-session stale-process cleanup completed: "
            "session=%s elapsed_ms=%d reaped_processes=%s",
            session_id,
            session_reap_elapsed_ms,
            session_reaped_processes,
            extra=debug_event(
                "codex_session_stale_process_cleanup",
                session_id=session_id,
                elapsed_ms=session_reap_elapsed_ms,
                reaped_processes=session_reaped_processes,
            ),
        )

    # Forked clone with no native thread of its own yet: clone the SOURCE's
    # local Codex rollout into the clone's OWN CODEX_HOME under a thread id
    # we mint (rewriting session_meta.id + the structural cwd fields), then
    # flip launch_config so the normal resume path below launches
    # ``codex resume <our_thread_id>``. The app-server boots from this
    # CODEX_HOME just below, so the rollout must be written first. Only
    # viable when the source rollout exists on THIS host (same-host fork —
    # CUJ 1 same-user); otherwise the item-history fallback below runs. This
    # mirrors the claude-native fork-resume branch in
    # _auto_create_claude_terminal. See designs/FORK_SESSION_UX.md.
    # Set when the source's rollout was declined for its model, so only the
    # item rebuild below can carry the history.
    fork_rebuild_required = False
    if (
        launch_config.external_session_id is None
        and launch_config.fork_source_external_id is not None
        and launch_config.fork_source_id is not None
    ):
        from omnigent.harnesses.codex_native.main import (
            _clone_codex_rollout,
            _CodexForkModelMismatchError,
            _mint_codex_thread_id,
        )

        target_thread_id = _mint_codex_thread_id()
        clone_workspace = Path(workspace).resolve()
        try:
            cloned_rollout = _clone_codex_rollout(
                source_session_id=launch_config.fork_source_id,
                source_thread_id=launch_config.fork_source_external_id,
                target_thread_id=target_thread_id,
                clone_codex_home=codex_home,
                clone_workspace=clone_workspace,
                # A clone on another model would first compact on the source's model;
                # decline it only when the item rebuild below can carry the history.
                clone_model=(
                    _codex_launch.model
                    if launch_config.fork_carry_history and server_client is not None
                    else None
                ),
            )
        except _CodexForkModelMismatchError as error:
            cloned_rollout = None
            fork_rebuild_required = True
            _logger.info(
                "Not cloning for forked codex clone %s (%s); rebuilding from items",
                session_id,
                error,
            )
        except Exception:  # best-effort; fall back to stored items
            cloned_rollout = None
            _logger.warning(
                "Could not clone source rollout for forked codex clone %s; "
                "trying item-history fallback",
                session_id,
                exc_info=True,
            )
        _logger.info(
            "Codex terminal fork-resume decision: session=%s source_id=%s source_ext=%s "
            "our_thread=%s clone_workspace=%s cloned_rollout=%s",
            session_id,
            launch_config.fork_source_id,
            launch_config.fork_source_external_id,
            target_thread_id,
            clone_workspace,
            str(cloned_rollout) if cloned_rollout is not None else None,
            extra={"session_id": session_id},
        )
        if cloned_rollout is not None:
            # Resume our OWN clone via the existing resume path below.
            launch_config = dataclasses.replace(
                launch_config, external_session_id=target_thread_id
            )
            # Record the assigned thread id now so Omnigent reflects the clone's
            # own Codex thread immediately and a later relaunch resumes it.
            # Best-effort, like the claude-native fork branch.
            if server_client is not None:
                try:
                    await server_client.patch(
                        f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                        json={"external_session_id": target_thread_id},
                        params={"include_usage": "false"},
                        timeout=10.0,
                    )
                except httpx.HTTPError:
                    # The clone resumes via the known-thread forwarder (no
                    # discovery), so nothing re-captures the id later: it stays
                    # unset on the Omnigent session and a future relaunch of this
                    # clone will start fresh rather than resume the cloned
                    # rollout. The cloned rollout itself is already on disk, so
                    # the current launch still resumes with history.
                    _logger.warning(
                        "Could not pre-set external_session_id for forked codex clone %s; "
                        "it will remain unset and a future relaunch will start fresh",
                        session_id,
                        exc_info=True,
                    )
    if (
        launch_config.external_session_id is None
        and launch_config.fork_carry_history
        and server_client is not None
    ):
        # Forked clone bound to a codex-native target with no source rollout
        # available: build the clone's rollout from its own copied Omnigent
        # items under a thread id we mint, then flip launch_config so the
        # resume path below launches ``codex resume <our_thread_id>``. Reuses
        # the same server-items→rollout converter the cross-machine cold resume
        # uses, so the clone opens with the prior conversation as Codex context.
        # Best-effort: launch fresh on failure, unless the source's rollout was
        # declined for its model. See designs/FORK_SESSION_UX.md.
        from omnigent.harnesses.codex_native.main import (
            _ensure_local_codex_resume_rollout,
            _mint_codex_thread_id,
        )

        target_thread_id = _mint_codex_thread_id()
        clone_workspace = Path(workspace).resolve()
        try:
            built_rollout = await _ensure_local_codex_resume_rollout(
                server_client,
                session_id=session_id,
                external_session_id=target_thread_id,
                codex_home=codex_home,
                workspace=clone_workspace,
                model_provider=_session_meta_provider,
                codex_path=_codex_cli_path,
                terminal_launch_args=launch_config.terminal_launch_args,
            )
        except Exception:  # best-effort unless the source's rollout was declined
            if fork_rebuild_required:
                # A fresh launch would silently drop the history the source still has.
                raise
            built_rollout = None
            _logger.warning(
                "Could not build rollout from items for forked codex clone %s; launching fresh",
                session_id,
                exc_info=True,
            )
        _logger.info(
            "Codex terminal fork-rebuild decision: session=%s our_thread=%s "
            "clone_workspace=%s built_rollout=%s",
            session_id,
            target_thread_id,
            clone_workspace,
            str(built_rollout) if built_rollout is not None else None,
            extra={"session_id": session_id},
        )
        if built_rollout is not None:
            launch_config = dataclasses.replace(
                launch_config, external_session_id=target_thread_id
            )
            try:
                await server_client.patch(
                    f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                    json={"external_session_id": target_thread_id},
                    params={"include_usage": "false"},
                    timeout=10.0,
                )
            except httpx.HTTPError:
                _logger.warning(
                    "Could not pre-set external_session_id for forked codex clone %s; "
                    "it will remain unset and a future relaunch will start fresh",
                    session_id,
                    exc_info=True,
                )

    if launch_config.external_session_id is not None and original_external_session_id is not None:
        from omnigent.harnesses.codex_native.main import _ensure_local_codex_resume_rollout

        if server_client is None:
            raise RuntimeError("server_client is required for Codex cold resume.")
        await _ensure_local_codex_resume_rollout(
            server_client,
            session_id=session_id,
            external_session_id=launch_config.external_session_id,
            codex_home=codex_home,
            workspace=Path(workspace).resolve(),
            model_provider=_session_meta_provider,
            codex_path=_codex_cli_path,
            terminal_launch_args=launch_config.terminal_launch_args,
        )
    await _link_codex_framework_skills(
        session_id,
        bundle_dir=bundle_dir,
        agent_spec=_memory_skill_spec(agent_spec, memory_preference),
        server_client=server_client,
        codex_home=codex_home,
        skills_filter=skills_filter,
    )

    with _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        codex_ws_port = s.getsockname()[1]
    codex_ws_url = f"ws://127.0.0.1:{codex_ws_port}"

    # Configure the shared MCP bridge before Codex can launch its MCP server.
    from omnigent.harnesses.codex_native.bridge import (
        codex_mcp_config_overrides,
        write_mcp_bridge_config,
    )

    write_mcp_bridge_config(bridge_dir)
    mcp_overrides = codex_mcp_config_overrides(bridge_dir)

    # Omnigent coordinates for the codex-native policy hook. The hook runs as a
    # separate subprocess that POSTs tool calls to /policies/evaluate, so
    # it reads a one-shot token snapshot from policy_hook.json — same as
    # the claude-native PermissionRequest hook on this host-spawned path.
    from omnigent.runner._entry import _make_auth_token_factory

    _policy_auth_factory = await asyncio.to_thread(_make_auth_token_factory)
    _policy_auth_token = (
        await asyncio.to_thread(_policy_auth_factory) if _policy_auth_factory is not None else None
    )
    # The codex policy hook subprocess replays these static headers from its
    # config (no refresh-capable auth of its own); the helper pairs the bearer
    # with the workspace-routing header so neither is dropped.
    from omnigent.cli_auth import databricks_request_headers

    policy_headers = databricks_request_headers(
        launch_config.policy_server_url, bearer_token=_policy_auth_token
    )

    # Symmetric with the claude-native arm: an auto-harness session landing on
    # codex can have its spawns re-routed onto the Claude family, so it needs
    # the same "a denied spawn is an approved re-route" framing. Routed through
    # ``developer_instructions`` (whose sidecar base keeps a resume reversible),
    # never by editing config.toml here.
    # Passed only for auto-harness sessions so a pinned or plain codex launch
    # keeps main's kwargs exactly.
    _codex_routing_note: str | None = None
    if launch_config.auto_harness:
        from omnigent.inner.hook_scripts.subagent_router import smart_routing_spawn_note

        _codex_routing_note = smart_routing_spawn_note("codex-native")
    _codex_memory_guidance_task = _start_memory_guidance_prefetch(
        agent_spec,
        server_client,
        session_id,
        workspace=workspace,
        memory_suppressed=memory_preference is not False,
    )
    # Decided before the instructions are composed, since the offer goes into them.
    try:
        _codex_memory_overrides, _codex_memory_import = await _codex_own_memory_launch(
            agent_spec,
            server_client,
            session_id=session_id,
            offer=not launch_config.has_parent,
            preference=memory_preference,
        )
    except BaseException:
        await _discard_memory_guidance_prefetch(_codex_memory_guidance_task)
        raise
    _codex_developer_instructions = await _native_startup_instructions(
        agent_spec,
        server_client,
        session_id,
        _codex_routing_note,
        _codex_memory_import,
        workspace=workspace,
        memory_suppressed=memory_preference is not False,
        memory_guidance_task=_codex_memory_guidance_task,
    )
    # SDK initialization can block on DNS/auth before model discovery times out.
    # Keep it off the runner loop so heartbeats and other sessions can progress.
    app_server = await asyncio.to_thread(
        build_codex_native_server,
        active_harnesses=runner_mcp_disabled_servers_active_harnesses(),
        session_id=session_id,
        socket_path=socket_path,
        codex_home=codex_home,
        cwd=Path(workspace),
        model=_codex_launch.model,
        profile=_codex_launch.profile,
        extra_config_overrides=[
            *_codex_launch.config_overrides,
            *mcp_overrides,
            *_codex_memory_overrides,
        ],
        bridge_dir=bridge_dir,
        ap_server_url=launch_config.policy_server_url,
        ap_auth_headers=policy_headers,
        bypass_sandbox=launch_config.bypass_sandbox,
        developer_instructions=_codex_developer_instructions,
        terminal_launch_args=launch_config.terminal_launch_args or (),
        reasoning_effort=launch_config.reasoning_effort,
        model_catalog_rows=_fresh_codex_catalog,
        # Codex can show project-trust and legacy-model migration prompts before
        # creating a thread. This TUI runs detached for the web UI, so persist
        # the runner-owned acknowledgements in the private session config.
        trust_project=True,
        # Codex ignores --dangerously-bypass-hook-trust for the startup
        # hook-review screen on a persistent ``resume`` attach, which strands a
        # resumed web session behind the interactive "Hooks need review" prompt.
        # Persist trust for every merged hook so the review finds nothing to
        # review. See trust_all_codex_hooks.
        trust_all_hooks=True,
        # The host-global background janitor reconciles crash-leftover
        # app-servers. A targeted same-session reap remains synchronous only
        # for the resume path where an old writer can block correctness.
        reconcile_process_registry=False,
    )
    # Generate routing hooks.json (and bypass codex's hook-trust prompt): the
    # app-server reads the endpoint out of its own process env at start, and
    # the server decides per spawn whether to route. Any Smart Routing session,
    # pinned or auto — the advertisement is also what makes this session's
    # codex-home diverge from a plain one (generated hooks.json, routed-spawn
    # tool pre-approvals), and a pinned session cannot spawn without them.
    _codex_router_dir, _codex_router = _start_subagent_router_for_native_session(
        session_id,
        bridge_dir=bridge_dir,
        harness="codex-native",
        server_client=server_client,
        routing_enabled=launch_config.routing_enabled,
        auto_harness=launch_config.auto_harness,
    )
    if _codex_router_dir is not None:
        from omnigent.runner.subagent_routing import router_env

        app_server.env.update(router_env(session_id, _codex_router_dir, harness="codex-native"))
    # A routed turn can land on an arm codex's bundled catalog has no entry for
    # (GLM), which its own client-side validation then refuses — so a Smart
    # Routing session (pinned or auto) gets the extended catalog. A plain
    # session keeps codex's bundled catalog and never pays the probe.
    app_server.env.update(codex_extended_catalog_env(launch_config.routing_enabled))
    app_server.env.update(resource_registry.client_surface_env(session_id))
    # First-message model routing. Advertised in the same bridge dir the
    # ``UserPromptSubmit`` hook is pointed at (so the hook needs no env of
    # its own), and live before the app-server starts because the hook can
    # fire on the very first prompt.
    _codex_turn_router = _start_turn_router_for_native_session(
        session_id,
        bridge_dir=bridge_dir,
        harness="codex-native",
        server_client=server_client,
        turn_routing=launch_config.turn_routing,
    )
    # Codex can list tools during startup or resume, before the first turn.
    # Keep notification asynchronous: its lazy MCP server may not exist yet.
    if ensure_comment_relay is not None:
        await ensure_comment_relay(
            session_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
            memory_suppressed=memory_preference is not False,
        )

    app_server.listen_url = codex_ws_url
    await app_server.start()
    _AUTO_CODEX_APP_SERVERS[session_id] = app_server
    _AUTO_CODEX_BRIDGE_DIRS[session_id] = bridge_dir

    event_client = CodexAppServerClient(
        ws_url=codex_ws_url,
        client_name="omnigent-codex-native-auto",
    )
    retained_resume_client: CodexAppServerClient | None = None
    terminal_cli: _CodexTerminalCli | None = None
    if launch_config.external_session_id is not None:
        from omnigent.harnesses.codex_native.main import _find_codex_rollout

        try:
            resume_rollout = await asyncio.to_thread(
                _find_codex_rollout, codex_home, launch_config.external_session_id
            )
            terminal_cli = await _resolve_codex_terminal_cli(
                workspace=workspace, app_server=app_server, resume=True
            )
            # The rollout was written above, so a missing one is codex still
            # indexing it or skipping a file it cannot read: retry, then reset.
            for retry_delay_s in (*_CODEX_MISSING_ROLLOUT_RETRY_DELAYS_S, None):
                try:
                    retained_resume_client = await preload_codex_thread_for_resume(
                        codex_ws_url,
                        launch_config.external_session_id,
                        terminal_launch_args=[
                            *terminal_cli.codex_args,
                            *(launch_config.terminal_launch_args or ()),
                        ],
                        cwd=Path(workspace),
                        model_provider=(
                            _session_meta_provider
                            if native_codex_launch_pins_model_provider(_codex_launch)
                            else None
                        ),
                        retain_client=codex_remote_resume_omits_permission_args(
                            terminal_cli.codex_cli_version
                        ),
                        rollout_path=resume_rollout,
                    )
                    break
                except Exception as exc:
                    if retry_delay_s is None or not is_missing_rollout_error(exc):
                        raise
                    await asyncio.sleep(retry_delay_s)
            if retained_resume_client is not None:
                event_client = retained_resume_client
        except BaseException as exc:
            if not isinstance(exc, Exception) or not (
                is_unreadable_thread_error(exc) or is_missing_rollout_error(exc)
            ):
                # The app-server started above must not outlive a refused resume:
                # without this close, every retry stacked another live codex
                # process (and only the newest stayed tracked for teardown).
                with contextlib.suppress(Exception):
                    await app_server.close()
                _AUTO_CODEX_APP_SERVERS.pop(session_id, None)
                raise
            # Codex cannot load this thread's rollout, so no further retry can
            # resume it. Start a fresh thread on the same app-server instead of
            # failing every turn; the discovery path records the new id.
            _logger.warning(
                "Codex cannot read thread %s for session %s; starting a fresh "
                "thread (earlier Codex-side context is not restored): %s",
                launch_config.external_session_id,
                session_id,
                exc,
                extra={"session_id": session_id},
            )
            codex_error = (
                exc.message
                if isinstance(exc, CodexAppServerResponseError) and exc.message
                else str(exc)
            )
            await _post_codex_thread_reset_notice(
                session_id=session_id, server_client=server_client, codex_error=codex_error
            )
            launch_config = dataclasses.replace(launch_config, external_session_id=None)
    if launch_config.external_session_id is None:
        try:
            # Connect the listener BEFORE launching the TUI so it observes the
            # ``thread/started`` the TUI emits on startup (the client buffers
            # notifications, so there is no created-before-listening race).
            await event_client.connect()
        except BaseException:
            # connect() may have half-opened the ws before the initialize
            # handshake failed, so close the listener too — not just the
            # app-server.
            with contextlib.suppress(Exception):
                await event_client.close()
            await app_server.close()
            _AUTO_CODEX_APP_SERVERS.pop(session_id, None)
            raise

    apply_plan_mode = (
        functools.partial(
            _apply_codex_launch_plan_mode,
            bridge_dir=bridge_dir,
            codex_ws_url=codex_ws_url,
            model=_codex_launch.model,
            effort=launch_config.reasoning_effort,
        )
        if launch_config.plan_mode
        else None
    )

    # Register the Codex TUI as a streamable terminal resource attached to
    # the app-server started above (``--remote`` over its loopback ws
    # endpoint). Without this the session can have a working chat path
    # (driven by the forwarder) but no terminal to attach to, unlike
    # claude-native, whose terminal IS the agent process. On failure, close
    # the listener and app-server here: the background forwarder task (which
    # otherwise owns their teardown) has not been created yet.
    # Inherit the agent's os_env so its sandbox (e.g. ``type: none``),
    # egress_rules and env_passthrough are honoured. Without ``sandbox`` here
    # and ``parent_os_env`` below, launch_terminal falls back to
    # _default_sandbox_for_platform (linux_bwrap), overriding the YAML config.
    # Fresh sessions pass no thread id so the TUI creates the thread and the
    # background task adopts it. Resume sessions pass the persisted
    # external_session_id so the runner-owned TUI reopens the existing
    # app-server thread.
    # The app-server and event client are live by this point, so the pre-launch
    # setup (arg build + config resolve) shares the terminal launch's teardown
    # below: a raise here must still close them and drop the
    # ``_AUTO_CODEX_APP_SERVERS`` entry, or the failure leaks the app-server.
    try:
        if launch_config.external_session_id is not None:
            if launch_config.reasoning_effort:
                # A resumed thread runs the rollout's effort, not the config pin.
                try:
                    await apply_codex_thread_effort(
                        codex_ws_url,
                        launch_config.external_session_id,
                        launch_config.reasoning_effort,
                        model=_codex_launch.model,
                        bridge_dir=bridge_dir,
                    )
                except Exception:  # a failed update must not sink the launch
                    _logger.warning(
                        "codex-native: could not apply reasoning effort %r to resumed thread "
                        "%s for session %s; the next web turn re-applies it",
                        launch_config.reasoning_effort,
                        launch_config.external_session_id,
                        session_id,
                        exc_info=True,
                        extra={"session_id": session_id},
                    )
            if apply_plan_mode is not None:
                # A resumed thread comes back in Default mode, like its effort.
                await apply_plan_mode(launch_config.external_session_id)
            # Publish after resume repair so live settings cannot interleave it.
            write_bridge_state(
                bridge_dir,
                CodexNativeBridgeState(
                    session_id=session_id,
                    socket_path=codex_ws_url,
                    thread_id=launch_config.external_session_id,
                    codex_home=str(codex_home),
                    # The session workspace: without it the executor falls back
                    # to the runner process's own cwd when starting turns.
                    cwd=workspace,
                ),
            )
        launched = await _launch_codex_native_tui(
            session_id,
            resource_registry,
            publish_event,
            app_server=app_server,
            launch_config=launch_config,
            bridge_dir=bridge_dir,
            thread_id=launch_config.external_session_id,
            agent_spec=agent_spec,
            login_required=_codex_launch.login_required,
            terminal_cli=terminal_cli,
        )
        terminal_view = launched.view
        terminal_instance = launched.terminal_instance
        thread_start_timeout_seconds = launched.thread_start_timeout_seconds
    except BaseException:
        with contextlib.suppress(Exception):
            await event_client.close()
        with contextlib.suppress(Exception):
            await app_server.close()
        _AUTO_CODEX_APP_SERVERS.pop(session_id, None)
        await _shutdown_session_router_async(session_id, _codex_router)
        await _shutdown_session_turn_router_async(session_id, _codex_turn_router)
        raise

    # Known-thread resumes publish bridge state before the terminal starts;
    # only fresh discovery needs to extend the executor's state wait.
    if launch_config.external_session_id is None and thread_start_timeout_seconds is not None:
        try:
            write_bridge_startup_timeout(bridge_dir, thread_start_timeout_seconds)
        except OSError:
            # The marker only extends the executor's legacy wait. A write
            # failure must not strand the terminal before its forwarder owns
            # it, and the forwarder must not keep waiting past the executor's
            # legacy deadline that the marker can no longer extend: fall both
            # sides back to the legacy timeout so the forwarder's precise
            # startup error lands while the executor is still reporting.
            thread_start_timeout_seconds = None
            _logger.warning(
                "Could not publish Codex startup timeout for session %s; "
                "falling back to the legacy startup timeout for the executor "
                "and the forwarder",
                session_id,
                exc_info=True,
            )

    relaunch_terminal = functools.partial(
        _relaunch_codex_native_tui_on_thread,
        resource_registry=resource_registry,
        publish_event=publish_event,
        app_server=app_server,
        launch_config=launch_config,
        bridge_dir=bridge_dir,
        agent_spec=agent_spec,
    )
    # Adopt the thread the fresh TUI creates and run the forwarder in the
    # background, so session creation never blocks on TUI startup.
    forwarder = (
        _codex_discover_thread_and_forward(
            session_id=session_id,
            bridge_dir=bridge_dir,
            codex_ws_url=codex_ws_url,
            codex_home=codex_home,
            workspace=workspace,
            event_client=event_client,
            app_server=app_server,
            terminal_instance=terminal_instance,
            routing_summary=_codex_launch.summary,
            login_required=_codex_launch.login_required,
            thread_start_timeout_seconds=thread_start_timeout_seconds,
            apply_plan_mode=apply_plan_mode,
            subagent_router=_codex_router,
            turn_router=_codex_turn_router,
            relaunch_terminal=relaunch_terminal,
        )
        if launch_config.external_session_id is None
        else _codex_forward_known_thread(
            session_id=session_id,
            bridge_dir=bridge_dir,
            codex_ws_url=codex_ws_url,
            thread_id=launch_config.external_session_id,
            client=retained_resume_client,
            app_server=app_server,
            subagent_router=_codex_router,
            turn_router=_codex_turn_router,
            relaunch_terminal=relaunch_terminal,
        )
    )
    _forwarder_task = asyncio.create_task(
        _run_codex_forwarder_with_hook_review(
            forwarder,
            session_id=session_id,
            server_client=server_client,
            terminal_instance=terminal_instance,
            retrust=app_server.retrust_plugin_hooks,
        ),
        name=f"codex-forwarder-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)

    if pick_to_reset is not None and server_client is not None:
        await _clear_session_model_override(
            session_id,
            server_client,
            expected_model_override=pick_to_reset,
        )
    if model_reset_notice is not None:
        await _post_native_launch_notice(
            session_id=session_id,
            server_client=server_client,
            code="codex_native_model_unavailable",
            notice=model_reset_notice,
        )

    # A prompt a previous launch blocked for routing but never got to replay
    # exists nowhere else: the block consumed it and the marker stops the hook
    # from ever asking again. Drain it once this launch's thread is live.
    _recover_pending_turn_replay(
        session_id,
        bridge_dir=bridge_dir,
        server_client=server_client,
    )

    _logger.info(
        "Auto-created codex terminal + forwarder for session %s",
        session_id,
    )
    return terminal_view


def _terminal_exit_summary(
    instance: TerminalInstance, runtime_name: str, *, before_thread: bool
) -> str:
    """Describe a TUI startup exit without inventing an unavailable status."""
    exit_status = instance.last_exit_status()
    status_text = f" with status {exit_status}" if exit_status is not None else ""
    stage = "before starting a thread" if before_thread else "before becoming available"
    return f"{runtime_name} terminal exited{status_text} {stage}."


def _startup_terminal_output(instance: TerminalInstance) -> str | None:
    """Apply the same capture gate and bounds to both startup-error paths."""
    from omnigent.harnesses.diagnostics import sanitize_diagnostic_text
    from omnigent.process_logging import harness_stderr_capture_enabled
    from omnigent.runner.resource_registry import trim_terminal_output

    if not harness_stderr_capture_enabled():
        return None
    return trim_terminal_output(sanitize_diagnostic_text(instance.last_exit_text() or ""))


class _CodexTerminalExited(RuntimeError):
    """The exact TUI stopped before its thread could be discovered."""

    def __init__(self, instance: TerminalInstance) -> None:
        self.instance = instance
        super().__init__(_terminal_exit_summary(instance, "Codex", before_thread=True))


class _CodexLivenessRefused(RuntimeError):
    """The host kept refusing the processes that check the starting TUI's pane."""

    def __init__(self, instance: TerminalInstance, refused_seconds: float) -> None:
        self.instance = instance
        self.refused_seconds = refused_seconds
        super().__init__(
            "Codex never started a thread, and the host refused the runner new "
            f"processes for {refused_seconds:.0f}s, so it couldn't check on Codex's terminal."
        )


class _CodexSignInPromptSeen(RuntimeError):
    """The live pane shows a stable launcher sign-in prompt before any thread started."""

    def __init__(self, instance: TerminalInstance) -> None:
        self.instance = instance
        super().__init__("Codex pane is parked on a sign-in prompt")


async def _codex_pane_screen(instance: TerminalInstance) -> str:
    """Return the pane's screen with wrapped rows joined, or ``""`` when it cannot be read."""
    try:
        # A sign-in address is far wider than the 80-column pane the runner
        # creates, so read wrapped rows joined back into their original lines.
        result = await instance.read(join_wrapped=True)
    except Exception:  # an unreadable pane simply shows nothing yet
        _logger.debug(
            "Codex startup pane read failed for %s", instance.diagnostic_id, exc_info=True
        )
        return ""
    raw_screen = result.get("screen") if isinstance(result, dict) else None
    return raw_screen if isinstance(raw_screen, str) else ""


async def _wait_for_codex_thread_or_terminal_exit(
    thread_started: Awaitable[str],
    instance: TerminalInstance,
    *,
    poll_interval_s: float = _TERMINAL_INTERACTIVE_POLL_INTERVAL_S,
    watch_sign_in: bool = False,
) -> str:
    """
    Stop startup discovery promptly without following a replacement terminal.

    With *watch_sign_in* the pane is also read every
    ``_CODEX_SIGN_IN_POLL_INTERVAL_S`` for a launcher sign-in prompt; the same
    address on two consecutive reads raises :class:`_CodexSignInPromptSeen` so
    the caller can record it well before the thread-start budget expires.
    """
    from omnigent.harnesses.diagnostics import detect_sign_in_prompt

    async def wait_for_exit() -> None:
        while await instance.is_alive():
            refused_seconds = instance.liveness_refused_seconds()
            if refused_seconds >= _CODEX_STARTUP_LIVENESS_REFUSED_LIMIT_S:
                raise _CodexLivenessRefused(instance, refused_seconds)
            await asyncio.sleep(poll_interval_s)

    async def wait_for_sign_in_prompt() -> None:
        previous_url: str | None = None
        while True:
            await asyncio.sleep(_CODEX_SIGN_IN_POLL_INTERVAL_S)
            prompt = detect_sign_in_prompt(await _codex_pane_screen(instance))
            if prompt is not None and prompt.url == previous_url:
                return
            previous_url = prompt.url if prompt is not None else None

    thread_task = asyncio.ensure_future(thread_started)
    exit_task = asyncio.create_task(wait_for_exit())
    sign_in_task = asyncio.create_task(wait_for_sign_in_prompt()) if watch_sign_in else None
    tasks: list[asyncio.Future[Any]] = [thread_task, exit_task]
    if sign_in_task is not None:
        tasks.append(sign_in_task)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        # A discovered thread remains usable through the app-server after TUI exit.
        if thread_task in done:
            return await thread_task
        if sign_in_task is not None and sign_in_task in done:
            await sign_in_task
            raise _CodexSignInPromptSeen(instance)
        # Propagate probe failures instead of reporting a normal terminal exit.
        await exit_task
        # Let an already-queued notification reach the discovery waiter.
        await asyncio.sleep(0)
        if thread_task.done():
            return await thread_task
        raise _CodexTerminalExited(instance)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _record_agent_startup_pending(
    *,
    session_id: str,
    bridge_dir: Path,
    terminal_instance: TerminalInstance,
    routing_summary: str,
    waited_seconds: float,
) -> bool:
    """
    Record that Codex is still starting behind a live pane, noting a sign-in prompt it shows.

    A launcher wrapper can park the pane on a sign-in prompt. The wait records
    this as soon as the prompt is stable on screen, including after the
    thread-start budget, and records a still-starting cause at the budget when
    the pane shows something else. Chat turns fail fast on a sign-in record with
    the next step, and wait on a still-starting one; the discovery wait then
    continues without a deadline and clears the record once the thread starts.

    :param session_id: Omnigent session/conversation id.
    :param bridge_dir: Native Codex bridge directory for this session.
    :param terminal_instance: The live TUI pane, read once for its screen text.
    :param routing_summary: One-line description of the resolved launch routing.
    :param waited_seconds: How long discovery has waited for the thread so far.
    :returns: ``True`` when the pane showed a sign-in prompt and that was recorded.
    """
    from omnigent.harnesses.codex_native.bridge import (
        CODEX_STARTUP_PENDING_CODE,
        write_bridge_startup_error,
    )
    from omnigent.harnesses.diagnostics import detect_sign_in_prompt, sign_in_next_step

    prompt = detect_sign_in_prompt(await _codex_pane_screen(terminal_instance))
    if prompt is not None:
        code = "databricks_sign_in_pending"
        title = "Codex can't start until you sign in to Databricks"
        message = "Codex is waiting for a sign-in in this session's terminal."
        remediation = sign_in_next_step("Codex")
    else:
        # Nothing on screen asks for a sign-in, so report a slow start rather than a login wait.
        code = CODEX_STARTUP_PENDING_CODE
        title = "Codex is still starting"
        message = (
            "Codex hasn't finished starting in this session's terminal after "
            f"{waited_seconds:.0f}s."
        )
        remediation = (
            "Your message is sent once Codex is ready. If the session terminal is "
            "waiting for input, answer it there."
        )
    write_bridge_startup_error(
        bridge_dir,
        f"{message} Launch routing: {routing_summary}.",
        code=code,
        title=title,
        remediation=remediation,
    )
    pending_event = debug_event("agent_startup_pending", session_id=session_id)
    pending_event["attributes"] = {
        "harness": "codex-native",
        "phase": "thread_discovery",
        "waited_s": round(waited_seconds, 1),
        "sign_in_prompt_detected": prompt is not None,
        "code": code,
    }
    _logger.warning(
        "Codex TUI for %s has not started a thread after %.0fs but its pane is alive; "
        "recorded %s and waiting without a deadline%s",
        session_id,
        waited_seconds,
        code,
        " (a sign-in prompt is on screen)" if prompt is not None else "",
        extra=pending_event,
    )
    return prompt is not None


async def _apply_codex_launch_plan_mode(
    thread_id: str,
    *,
    bridge_dir: Path,
    codex_ws_url: str,
    model: str | None,
    effort: str | None,
) -> None:
    """Enable Plan before exposing the bridge, or stop queued turns with the cause."""
    from omnigent.harnesses.codex_native.app_server import apply_codex_thread_collaboration_mode
    from omnigent.harnesses.codex_native.bridge import (
        read_codex_config_model,
        write_bridge_startup_error,
    )

    try:
        model = model or await asyncio.to_thread(read_codex_config_model, bridge_dir)
        if not model:
            raise RuntimeError("no model is known for the thread")
        await apply_codex_thread_collaboration_mode(
            codex_ws_url, thread_id, "plan", model=model, effort=effort
        )
    except Exception as exc:
        # Never execute a queued implementation request after its Plan switch failed.
        message = (
            "Could not enable Codex Plan mode. Restart the session and send the message again."
        )
        write_bridge_startup_error(
            bridge_dir, message, code="codex_plan_mode_failed", title="Plan mode could not start"
        )
        raise RuntimeError(message) from exc


def _codex_forwarder_auth_headers(auth_token: str | None) -> dict[str, str]:
    """Keep the runner's binding on its own transcript and child-registration requests."""
    from omnigent.runner._entry import _runner_tunnel_binding_token_from_env
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER

    headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
    binding_token = _runner_tunnel_binding_token_from_env()
    if binding_token is not None:
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = binding_token
    return headers


async def _run_codex_forwarder_with_hook_review(
    forwarder: Awaitable[None],
    *,
    session_id: str,
    server_client: httpx.AsyncClient | None,
    terminal_instance: TerminalInstance | None,
    retrust: Callable[[int | None], Awaitable[list[str] | None]] | None = None,
) -> None:
    """Keep startup hook approval mirrored for as long as the Codex forwarder runs."""
    review_task: asyncio.Task[None] | None = None
    if server_client is not None and terminal_instance is not None:
        from omnigent.harnesses.codex_native.permissions import supervise_codex_hook_review_mirror

        review_task = asyncio.create_task(
            supervise_codex_hook_review_mirror(
                client=server_client,
                session_id=session_id,
                terminal=terminal_instance,
                retrust=retrust,
            ),
            name=f"codex-hook-review-{session_id}",
        )
    try:
        await forwarder
    finally:
        if review_task is not None:
            review_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await review_task


async def _codex_discover_thread_and_forward(
    *,
    session_id: str,
    bridge_dir: Path,
    codex_ws_url: str,
    codex_home: Path,
    workspace: str,
    event_client: CodexAppServerClient,
    routing_summary: str,
    app_server: CodexNativeAppServer | None = None,
    terminal_instance: TerminalInstance | None = None,
    login_required: bool = False,
    thread_start_timeout_seconds: float | None = None,
    apply_plan_mode: Callable[[str], Awaitable[None]] | None = None,
    subagent_router: SubagentRouter | None = None,
    turn_router: TurnRouter | None = None,
    relaunch_terminal: Callable[[str, str], Awaitable[None]] | None = None,
) -> None:
    """
    Adopt the fresh Codex TUI's thread, then mirror it into the Omnigent session.

    Runs as a background task spawned by :func:`_auto_create_codex_terminal`
    so session creation never blocks on TUI startup. Waits for the fresh TUI
    to create its app-server thread, persists the bridge state (so the Codex
    executor's bridge-state retry can inject web-UI turns into that same
    thread), then runs the transcript forwarder for the session's lifetime.

    :param session_id: Omnigent session/conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory for this session.
    :param codex_ws_url: App-server loopback ws URL the TUI and forwarder
        attach to, e.g. ``"ws://127.0.0.1:9876"``. Persisted as the bridge
        state's ``socket_path`` (the executor reads it to reach the
        app-server) and re-persisted by the forwarder's thread-rotation
        path so a native ``/clear`` keeps the ws:// transport.
    :param codex_home: Per-session private ``CODEX_HOME`` path.
    :param workspace: The session workspace directory, persisted as the
        bridge state's ``cwd`` so web-driven turns run shell tools there
        instead of the runner process's working directory.
    :param event_client: Connected app-server listener that will observe the
        TUI's ``thread/started``; reused to subscribe the forwarder.
    :param routing_summary: One-line description of the resolved launch
        routing (provider / profile / model, or the login-fallback state),
        threaded into the startup-timeout error so hosted users can diagnose
        without runner-log access (see #2745).
    :param app_server: This launch's process, retained for failure diagnostics
        before cleanup. A later launch may replace the session registry entry.
    :param terminal_instance: This launch's TUI, retained to detect early exit
        without depending on thread creation or a later registry lookup.
    :param login_required: ``True`` when the resolved launch defers to
        Codex's own login with no usable stored credential — the TUI parks
        on the sign-in screen and cannot start a thread on its own. Chat
        turns then fail fast with an actionable error (instead of burning
        the thread-start timeout), while thread discovery keeps listening
        so an interactive sign-in from the terminal still recovers the
        session.
    :param thread_start_timeout_seconds: Configured-command thread-start
        allowance. ``None`` preserves the forwarder's ordinary 30-second
        default. While *terminal_instance* is running, a stable sign-in
        prompt on its screen, or the budget expiring, records a pending
        cause (see :func:`_record_agent_startup_pending`) and the wait
        continues without a deadline, still watching for a sign-in prompt
        until one is recorded; only a pane exit or an ended event stream
        tears down.
    :param apply_plan_mode: Switches the discovered thread into Plan mode, or
        ``None``. Awaited before the bridge state is written, because the
        executor gates the first queued web turn on that state.
    :param subagent_router: Router this terminal launch started, torn down
        in the ``finally``. Passed so a late teardown cannot close the
        endpoint a re-created terminal has since installed.
    :param turn_router: First-message routing endpoint this launch
        started, torn down alongside the subagent one.
    :param relaunch_terminal: Forwarded to :func:`supervise_forwarder`.
    """
    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_DIRECT_THREAD_START_TIMEOUT_SECONDS,
        CodexNativeBridgeState,
        clear_bridge_startup_error,
        end_startup_pending,
        record_app_server_stopped,
        write_bridge_startup_error,
        write_bridge_state,
    )
    from omnigent.harnesses.codex_native.diagnostics import collect_codex_startup_diagnostics
    from omnigent.harnesses.codex_native.forwarder import (
        supervise_forwarder,
        wait_for_thread_started,
    )
    from omnigent.runner._entry import (
        _make_auth_token_factory,
        _RunnerDatabricksAuth,
    )

    if login_required:
        # The launch router already knows this TUI can only render the
        # sign-in screen: no provider routes the codex harness and Codex
        # itself holds no usable stored login. Record the cause up front so
        # a chat turn (headless sub-agent dispatch, web message) fails
        # immediately with an actionable error instead of hanging through
        # the thread-start timeout, then keep listening without a deadline
        # — a user signing in from the attached terminal still starts the
        # thread, at which point the pre-recorded error is cleared below.
        _logger.warning(
            "Codex launch for %s has no usable credential (%s); chat turns will "
            "fail fast until a sign-in or provider routes the launch",
            session_id,
            routing_summary,
        )
        write_bridge_startup_error(
            bridge_dir,
            "Codex is not signed in and no Omnigent provider routes the codex "
            "harness, so the Codex TUI is parked on its sign-in screen and "
            f"cannot run this turn. Launch routing: {routing_summary}. "
            "Sign in from the session terminal, or configure a provider "
            "(`omnigent setup`), then send the message again.",
        )

    discovery_started_at = time.monotonic()
    startup_pending_recorded = False
    sign_in_recorded = False
    cancelled = False
    try:
        while True:
            try:
                if login_required or startup_pending_recorded:
                    # No deadline: the turn-facing cause is already recorded,
                    # so this wait only serves a possible interactive sign-in.
                    thread_started = wait_for_thread_started(event_client, timeout=None)
                elif thread_start_timeout_seconds is not None:
                    thread_started = wait_for_thread_started(
                        event_client,
                        timeout=thread_start_timeout_seconds,
                    )
                else:
                    thread_started = wait_for_thread_started(event_client)
                thread_id = (
                    await thread_started
                    if terminal_instance is None
                    else await _wait_for_codex_thread_or_terminal_exit(
                        thread_started,
                        terminal_instance,
                        poll_interval_s=(
                            _CODEX_LOGIN_EXIT_POLL_INTERVAL_S
                            if login_required or startup_pending_recorded
                            else _TERMINAL_INTERACTIVE_POLL_INTERVAL_S
                        ),
                        # Turns wait on a still-starting record, so a sign-in prompt
                        # shown later must still replace it with the sign-in step.
                        watch_sign_in=not (login_required or sign_in_recorded),
                    )
                )
                break
            except (TimeoutError, RuntimeError) as exc:
                if terminal_instance is not None and (
                    isinstance(exc, _CodexSignInPromptSeen)
                    or (
                        not startup_pending_recorded
                        and isinstance(exc, TimeoutError)
                        and await terminal_instance.is_alive()
                    )
                ):
                    # The pane is still running: parked on a launcher sign-in
                    # prompt, or slow past its budget. Record why chat turns
                    # cannot run yet and keep listening; a pane exit still ends
                    # discovery below.
                    sign_in_recorded = await _record_agent_startup_pending(
                        session_id=session_id,
                        bridge_dir=bridge_dir,
                        terminal_instance=terminal_instance,
                        routing_summary=routing_summary,
                        waited_seconds=time.monotonic() - discovery_started_at,
                    )
                    startup_pending_recorded = True
                    continue
                # Expected failure modes of wait_for_thread_started: the TUI exited
                # at startup, or the event stream ended before a thread was
                # created. Stop forwarding (cleanup runs in ``finally``); any other
                # error is a bug and propagates.
                diag_instance = None
                try:
                    diagnostics = collect_codex_startup_diagnostics(app_server)
                    # Capture the TUI's own exit status/output, not just the
                    # app-server's stderr (which stays healthy while the client
                    # dies). On a terminal-exited failure this is the raised
                    # instance; on a timeout/event-stream failure the TUI may have
                    # exited without the discovery wait catching it (an unwatched
                    # instance, or a pane kept alive by remain-on-exit), so fall
                    # back to this launch's instance and refresh its liveness so
                    # ``#{pane_dead_status}`` and the final frame are recorded.
                    diag_instance = (
                        exc.instance
                        if isinstance(exc, _CodexTerminalExited)
                        else terminal_instance
                    )
                    if diag_instance is not None:
                        from omnigent.process_logging import harness_stderr_capture_enabled

                        if not isinstance(exc, _CodexTerminalExited):
                            with contextlib.suppress(Exception):
                                await diag_instance.is_alive()
                        terminal_exit_status = diag_instance.last_exit_status()
                        diagnostics.update(
                            terminal_instance_id=diag_instance.diagnostic_id,
                            terminal_exit_status=terminal_exit_status,
                            # A non-``_CodexTerminalExited`` failure whose TUI has a
                            # recorded exit status means the client died but the
                            # wait timed out anyway; distinguish it from a TUI that
                            # is alive-but-never-ready (status ``None``).
                            terminal_exited_undetected=(
                                not isinstance(exc, _CodexTerminalExited)
                                and terminal_exit_status is not None
                            ),
                        )
                        if harness_stderr_capture_enabled():
                            diagnostics["terminal_last_output"] = _startup_terminal_output(
                                diag_instance
                            )
                except Exception as diagnostics_error:  # noqa: BLE001
                    # Diagnostics must not replace the startup error or prevent cleanup.
                    diagnostics = {"diagnostics_error_type": type(diagnostics_error).__name__}
                # A timeout after the TUI already died is a symptom: attribute the
                # exit itself rather than the generic TimeoutError.
                exit_attribution: dict[str, object] = {}
                exit_diagnosis = None
                if isinstance(exc, _CodexLivenessRefused):
                    from omnigent.runner.launch_failure import HOST_PROCESS_LIMIT

                    exit_diagnosis = HOST_PROCESS_LIMIT
                    exit_attribution["error_category"] = HOST_PROCESS_LIMIT.category.value
                    exit_attribution["error_code"] = HOST_PROCESS_LIMIT.error_code
                elif isinstance(exc, _CodexTerminalExited) or diagnostics.get(
                    "terminal_exited_undetected"
                ):
                    from omnigent.inner.terminal import process_start_refused_recently
                    from omnigent.runner.launch_failure import classify_terminal_failure

                    exit_status = diagnostics.get("terminal_exit_status")
                    last_output = diagnostics.get("terminal_last_output")
                    exit_diagnosis = classify_terminal_failure(
                        command="codex",
                        exit_status=exit_status if isinstance(exit_status, int) else None,
                        output=last_output if isinstance(last_output, str) else None,
                        exit_signal=(
                            diag_instance.last_exit_signal() if diag_instance is not None else None
                        ),
                        process_start_refused=process_start_refused_recently(),
                    )
                    exit_attribution["error_category"] = (
                        exit_diagnosis.category if exit_diagnosis else ErrorCategory.RUNNER
                    ).value
                    if exit_diagnosis is not None and exit_diagnosis.error_code:
                        exit_attribution["error_code"] = exit_diagnosis.error_code
                failure_event = debug_event("codex_thread_start_failed", session_id=session_id)
                failure_event["attributes"] = {
                    "harness": "codex-native",
                    "phase": "thread_discovery",
                    "reason": (
                        "liveness_refused"
                        if isinstance(exc, _CodexLivenessRefused)
                        else "terminal_exited"
                        if isinstance(exc, _CodexTerminalExited)
                        else "timeout"
                        if isinstance(exc, TimeoutError)
                        else "event_stream_ended"
                    ),
                    "timeout_s": (
                        None
                        if login_required
                        else (
                            thread_start_timeout_seconds
                            if thread_start_timeout_seconds is not None
                            else CODEX_NATIVE_DIRECT_THREAD_START_TIMEOUT_SECONDS
                        )
                    ),
                    "elapsed_ms": round((time.monotonic() - discovery_started_at) * 1000),
                    "login_required": login_required,
                    **diagnostics,
                    **exit_attribution,
                    "error_impact": ErrorImpact.BLOCKING.value,
                    "error_phase": ErrorPhase.HARNESS_STARTUP.value,
                }
                _logger.exception(
                    "Codex TUI never started a thread for %s; chat will not forward%s%s",
                    session_id,
                    (
                        f"\nCodex startup stderr:\n{diagnostics['stderr_tail']}"
                        if diagnostics.get("stderr_tail")
                        else ""
                    ),
                    (
                        f"\nCodex startup terminal output:\n{diagnostics['terminal_last_output']}"
                        if diagnostics.get("terminal_last_output")
                        else ""
                    ),
                    extra=failure_event,
                )
                # Bridge state is never written here; leave the real cause for the executor (#59).
                if isinstance(exc, _CodexTerminalExited):
                    # The app-server stayed healthy; lead with the TUI's actual
                    # failure instead of the generic thread-discovery wrapper.
                    summary = _terminal_exit_summary(exc.instance, "Codex", before_thread=True)
                elif isinstance(exc, _CodexLivenessRefused):
                    summary = str(exc)
                else:
                    if isinstance(exc, TimeoutError):
                        timeout_seconds = (
                            thread_start_timeout_seconds
                            if thread_start_timeout_seconds is not None
                            else CODEX_NATIVE_DIRECT_THREAD_START_TIMEOUT_SECONDS
                        )
                        cause = f"startup timed out after {timeout_seconds:g}s"
                    else:
                        cause = "event stream ended before a thread was created"
                    summary = (
                        f"Codex app-server never started a thread ({cause}: {type(exc).__name__})."
                    )
                if app_server is None or _AUTO_CODEX_APP_SERVERS.get(session_id) is app_server:
                    terminal_output = diagnostics.get("terminal_last_output")
                    specific = (
                        exit_diagnosis if exit_diagnosis and exit_diagnosis.error_code else None
                    )
                    if specific is not None:
                        summary = f"{specific.title}: {specific.cause} {summary}"
                    write_bridge_startup_error(
                        bridge_dir,
                        f"{summary} Launch routing: {routing_summary}. "
                        "(The runner log has the same near 'native-codex routing'.)"
                        + (
                            f"\nCodex startup terminal output:\n{terminal_output}"
                            if terminal_output
                            else ""
                        ),
                        code=specific.error_code if specific else "codex_thread_not_started",
                        title=specific.title if specific else None,
                        remediation=specific.remediation if specific else None,
                    )
                return

        if login_required or sign_in_recorded:
            # The sign-in is done: a turn arriving during Plan setup waits for the state.
            clear_bridge_startup_error(bridge_dir)
        if apply_plan_mode is not None:
            await apply_plan_mode(thread_id)
        write_bridge_state(
            bridge_dir,
            CodexNativeBridgeState(
                session_id=session_id,
                socket_path=codex_ws_url,
                thread_id=thread_id,
                codex_home=str(codex_home),
                # The session workspace: without it the executor falls back
                # to the runner process's own cwd when starting turns.
                cwd=workspace,
            ),
        )
        if startup_pending_recorded:
            # A still-starting record goes only once the state is up, so a turn held on it
            # sees one or the other.
            clear_bridge_startup_error(bridge_dir)

        server_url = _required_runner_env("RUNNER_SERVER_URL")
        auth_factory = await asyncio.to_thread(_make_auth_token_factory)
        auth_token = await asyncio.to_thread(auth_factory) if auth_factory is not None else None
        headers = _codex_forwarder_auth_headers(auth_token)

        # Mirror the discovered Codex thread id onto the Omnigent session as its
        # external_session_id, the same way claude-native records its
        # captured session id. This is what makes the session forkable with
        # history: fork_conversation stamps
        # ``omnigent.fork.source_external_session_id`` from
        # external_session_id, and the forked clone's runner clones this
        # thread's rollout from it (see _clone_codex_rollout). Without it a
        # host-spawned codex session has no recorded thread id, so a fork
        # would resume fresh. Best-effort: a transient Omnigent failure here still
        # leaves chat streaming working — only fork-history carry-over
        # degrades.
        from omnigent.cli_auth import open_server_client

        try:
            async with open_server_client(
                server_url,
                headers=headers,
                auth=_RunnerDatabricksAuth(auth_factory),
                timeout=httpx.Timeout(10.0),
            ) as _ext_client:
                _ext_resp = await _ext_client.patch(
                    f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                    json={"external_session_id": thread_id},
                    params={"include_usage": "false"},
                )
            if _ext_resp.status_code >= 400:
                _logger.warning(
                    "AP rejected codex external_session_id PATCH (%s); session=%s thread=%s — "
                    "a fork of this session will resume fresh",
                    _ext_resp.status_code,
                    session_id,
                    thread_id,
                    extra={"session_id": session_id},
                )
        except httpx.HTTPError:
            _logger.warning(
                "Could not record codex external_session_id for %s; a fork of this "
                "session will resume fresh",
                session_id,
                exc_info=True,
            )

        await supervise_forwarder(
            base_url=server_url,
            headers=headers,
            session_id=session_id,
            bridge_dir=bridge_dir,
            app_server_url=codex_ws_url,
            thread_id=thread_id,
            client=event_client,
            auth=_RunnerDatabricksAuth(auth_factory),
            relaunch_terminal=relaunch_terminal,
        )
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        # Tear down the listener and the per-session app-server whenever
        # forwarding ends — discovery failed, the app-server connection dropped
        # (``supervise_forwarder`` returned), or the task was cancelled on
        # session teardown. ``supervise_forwarder`` also closes ``event_client``
        # in its own ``finally``; ``close()`` is idempotent. The app-server
        # subprocess is ours to stop, else it orphans one process per session.
        # Pop first so the dict never holds a closed reference.
        _logger.info(
            "Codex native input stopped",
            extra=debug_event(
                "native_input_stopped",
                session_id=session_id,
                harness="codex-native",
                stage="native_input",
            ),
        )
        leftover_app_server = app_server
        if app_server is None or _AUTO_CODEX_APP_SERVERS.get(session_id) is app_server:
            leftover_app_server = _AUTO_CODEX_APP_SERVERS.pop(session_id, None)
            # A turn waiting on a still-starting record must not outlive this launch.
            end_startup_pending(bridge_dir)
            if not cancelled:
                # The pane outlives its app-server; mark it so the next ensure replaces it.
                record_app_server_stopped(bridge_dir)
        with contextlib.suppress(Exception):
            await event_client.close()
        if leftover_app_server is not None:
            with contextlib.suppress(Exception):
                await leftover_app_server.close()
        await _shutdown_session_router_async(session_id, subagent_router)
        await _shutdown_session_turn_router_async(session_id, turn_router)


async def _codex_forward_known_thread(
    *,
    session_id: str,
    bridge_dir: Path,
    codex_ws_url: str,
    thread_id: str,
    client: CodexAppServerClient | None = None,
    app_server: CodexNativeAppServer | None = None,
    subagent_router: SubagentRouter | None = None,
    turn_router: TurnRouter | None = None,
    relaunch_terminal: Callable[[str, str], Awaitable[None]] | None = None,
) -> None:
    """
    Forward a runner-owned Codex terminal that resumes an existing thread.

    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :param bridge_dir: Native Codex bridge directory for this session.
    :param codex_ws_url: App-server loopback URL, e.g.
        ``"ws://127.0.0.1:9876"``.
    :param thread_id: Existing Codex app-server thread id, e.g.
        ``"thread_abc123"``.
    :param client: Retained preload subscription, owned and closed by this forwarder.
    :param app_server: This launch's process. Only a registry entry that is still
        this process is dropped on exit, so a late teardown cannot pop the entry a
        re-created terminal has since installed. ``None`` drops whatever the
        session has registered.
    :param subagent_router: Router this terminal launch started, torn down
        in the ``finally``. Passed so a late teardown cannot close the
        endpoint a re-created terminal has since installed.
    :param turn_router: First-message routing endpoint this launch
        started, torn down alongside the subagent one.
    :param relaunch_terminal: Forwarded to :func:`supervise_forwarder`.
    :returns: None. Runs until cancelled or the app-server connection
        closes.
    """
    from omnigent.harnesses.codex_native.bridge import record_app_server_stopped
    from omnigent.harnesses.codex_native.forwarder import supervise_forwarder
    from omnigent.runner._entry import (
        _make_auth_token_factory,
        _RunnerDatabricksAuth,
    )

    cancelled = False
    try:
        server_url = _required_runner_env("RUNNER_SERVER_URL")
        auth_factory = await asyncio.to_thread(_make_auth_token_factory)
        auth_token = await asyncio.to_thread(auth_factory) if auth_factory is not None else None
        headers = _codex_forwarder_auth_headers(auth_token)
        await supervise_forwarder(
            base_url=server_url,
            headers=headers,
            session_id=session_id,
            bridge_dir=bridge_dir,
            app_server_url=codex_ws_url,
            thread_id=thread_id,
            client=client,
            auth=_RunnerDatabricksAuth(auth_factory),
            relaunch_terminal=relaunch_terminal,
        )
    except asyncio.CancelledError:
        cancelled = True
        raise
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        _logger.info(
            "Codex native input stopped",
            extra=debug_event(
                "native_input_stopped",
                session_id=session_id,
                harness="codex-native",
                stage="native_input",
            ),
        )
        leftover_app_server = app_server
        if app_server is None or _AUTO_CODEX_APP_SERVERS.get(session_id) is app_server:
            leftover_app_server = _AUTO_CODEX_APP_SERVERS.pop(session_id, None)
            if not cancelled:
                # The pane outlives its app-server; mark it so the next ensure replaces it.
                record_app_server_stopped(bridge_dir)
        if leftover_app_server is not None:
            with contextlib.suppress(Exception):
                await leftover_app_server.close()
        await _shutdown_session_router_async(session_id, subagent_router)
        await _shutdown_session_turn_router_async(session_id, turn_router)


async def _run_antigravity_reader(
    *,
    base_url: str,
    headers: dict[str, str],
    auth: httpx.Auth | None,
    session_id: str,
    bridge_dir: Path,
) -> None:
    """
    Run the agy RPC streaming reader + interaction bridge for one session.

    This is the host-spawned (web-UI) read path that replaces the transcript
    forwarder: the runner-owned tmux terminal IS the agy agent process, and this
    reader is the single writer mirroring agy's conversation into the session.

    A thin wrapper over the shared
    :func:`omnigent.harnesses.antigravity_native.reader.run_reader_with_bridge` (used by both
    this runner path and the CLI ``omnigent antigravity`` attach fallback); it
    exists only to name the runner-side entry point and keep its task name stable
    for the single-instance task registry. See the helper for the full wiring
    (client lifecycle, elicitation bridge, ``supervise_reader`` spawn).

    :param base_url: Omnigent server base URL, e.g. ``"http://127.0.0.1:6767"``.
    :param headers: Auth headers for the Omnigent client (best-effort static
        bearer; ``auth`` carries the refresh-capable flow).
    :param auth: Refresh-capable httpx auth flow, or ``None`` when unauthenticated.
    :param session_id: Omnigent conversation id to mirror into, e.g.
        ``"conv_abc123"``.
    :param bridge_dir: Native Antigravity bridge directory for this session.
    :returns: None. Runs until cancelled.
    """
    from omnigent.harnesses.antigravity_native.reader import run_reader_with_bridge

    await run_reader_with_bridge(
        base_url=base_url,
        headers=headers,
        auth=auth,
        session_id=session_id,
        bridge_dir=bridge_dir,
    )


async def _auto_create_antigravity_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, dict[str, object]], None],
    *,
    server_client: httpx.AsyncClient | None = None,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """
    Auto-create the native Antigravity (agy) terminal for a session.

    Called when the runner receives an antigravity-native session via
    ``POST /v1/sessions`` or an explicit terminal-ensure request and no
    terminal exists yet — the host-spawned (web-UI) case where no CLI
    client is present to launch the terminal itself.

    Unlike codex-native there is **no app-server**: agy self-hosts its
    control surface, so this boots agy directly in a runner-owned tmux
    terminal and runs the native RPC streaming reader server-side so the
    web chat view mirrors agy's conversation. It is structurally closer to
    :func:`_auto_create_claude_terminal` (the terminal IS the agent
    process and the reader is the single conversation writer) than to the
    codex path. The terminal starts agy immediately
    (``tmux_start_on_attach=False``) — UNLIKE the CLI launch in
    :func:`omnigent.harnesses.antigravity_native.main._launch_antigravity_terminal`, which
    keeps ``start_on_attach=True`` for its human-TTY driver: this host-spawned
    path has no TTY, and the executor must be able to drive agy's first turn
    over tmux whether or not a web client has opened the Terminal panel (see
    the ``tmux_start_on_attach`` note on the spec below).

    **Permissions are web-attended, not headless.** The web client attaches
    to the agy pane through the runner tunnel and answers agy's
    ``request-review`` TUI prompt there, so the launch is treated as
    *attended* (``headless=False``). Auto-bypass comes only from the user's
    persisted ``terminal_launch_args`` (which carry
    ``--dangerously-skip-permissions`` when the user asked for bypass) —
    the same pass-through mechanism codex/claude use. A server-spawned
    launch must NOT key headlessness on the runner process's (absent) TTY,
    which would silently disable the per-tool prompt for a watching web
    user.

    Fresh sessions launch with no ``--conversation``: the runner cold-starts
    the conversation over connect-RPC (11a) so the reader binds agy's real id
    directly. Resume sessions launch ``--conversation <external_session_id>``
    (agy's real id, persisted by a prior run).

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param resource_registry: Session resource registry used to launch the
        agy terminal resource.
    :param publish_event: The runner's per-session SSE emitter, used to
        surface the new terminal on the live stream so the web UI's Terminal
        toggle enables without a refresh.
    :param server_client: Runner's Omnigent server HTTP client. Used to read
        the persisted workspace, launch args, and the discovered agy
        conversation id (``external_session_id``) for resume.
    :param ensure_comment_relay: The runner's relay starter
        (``_ensure_comment_relay_started``). When provided, the Omnigent MCP
        relay is started against this session's bridge dir before launch so the
        wrapped agy sees the ``sys_*`` tools (#1194). ``None`` skips relay wiring
        (the ``_run_turn_bg`` first-turn fallback re-ensures it).
    :param agent_spec: Resolved session agent whose authored instructions and
        memory guidance should be delivered before the first agy turn.
    :returns: The created terminal resource view.
    :raises RuntimeError: If the session snapshot or required runner env is
        unavailable.
    """
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import resolve_harness_command
    from omnigent.harnesses.antigravity_native.bridge import (
        ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
        AntigravityNativeBridgeState,
        agy_gemini_dir,
        agy_home_dir,
        clear_bridge_state,
        ensure_agy_feedback_survey_disabled,
        mint_agy_launch_id,
        prepare_bridge_dir,
        seed_isolated_agy_home,
        write_agent_instructions,
        write_bridge_state,
        write_mcp_config,
        write_tmux_target,
    )
    from omnigent.harnesses.antigravity_native.launch import (
        build_agy_launch,
        check_argv_token_exposure,
    )
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec

    if server_client is None:
        raise RuntimeError("server_client is required for runner-owned Antigravity terminals.")
    snapshot = await _session_payload_for_host_spawn_check(server_client, session_id)
    if snapshot is None:
        raise RuntimeError(f"Could not fetch Antigravity launch config for {session_id!r}.")

    session_workspace = snapshot.get("workspace")
    if session_workspace is not None and (
        not isinstance(session_workspace, str) or not session_workspace
    ):
        raise RuntimeError(f"Invalid workspace for Antigravity session {session_id!r}.")
    workspace = _codex_session_workspace(session_workspace)

    # The user's pass-through agy args (e.g. ``--dangerously-skip-permissions``)
    # persisted by the CLI/web launch. Appended verbatim — bypass only happens
    # when the user put the flag here (see the docstring on web-attended perms).
    raw_launch_args = _factory_launch_args(snapshot, "antigravity-native")
    terminal_launch_args: tuple[str, ...] = ()
    if raw_launch_args is not None:
        if not (
            isinstance(raw_launch_args, list) and all(isinstance(a, str) for a in raw_launch_args)
        ):
            raise RuntimeError(
                f"Invalid terminal_launch_args for Antigravity session {session_id!r}."
            )
        terminal_launch_args = tuple(raw_launch_args)

    # agy's real (discovered) conversation id, persisted by a prior run's
    # forwarder. Present → resume; absent → fresh launch (the forwarder
    # discovers and persists the id).
    external_session_id = snapshot.get("external_session_id")
    if external_session_id is not None and (
        not isinstance(external_session_id, str) or not external_session_id
    ):
        raise RuntimeError(f"Invalid external_session_id for Antigravity session {session_id!r}.")
    resume = bool(external_session_id)

    # agy model label from the session's model_override (None lets agy default).
    _model_override = snapshot.get("model_override")
    model = _model_override if isinstance(_model_override, str) and _model_override else None

    # Bridge id mirrors the CLI/harness derivation: the session's bridge-id
    # label when present (so the spawn env built by
    # ``build_antigravity_native_spawn_env`` and the reader share one dir),
    # else the session id.
    labels = snapshot.get("labels")
    bridge_id = session_id
    if isinstance(labels, dict):
        _bid = labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY)
        if isinstance(_bid, str) and _bid:
            bridge_id = _bid

    # Refuse before the teardown below: a refused launch must leave the surviving
    # reader and bridge state in place. The probe can block on another process's
    # /proc entry, so it stays off the event loop.
    await asyncio.to_thread(check_argv_token_exposure)
    # Cancel any surviving reader BEFORE clearing its conversation state, else it
    # keeps mirroring with stale state alongside the one spawned below (mirrors the
    # claude/codex auto-create teardown ordering).
    await _cancel_auto_forwarder_task(session_id)
    bridge_dir = prepare_bridge_dir(bridge_id)
    # Clear stale turn/conversation state so the reader binds this run's real agy
    # conversation id (the cold-start mints it below) instead of a prior run's.
    clear_bridge_state(bridge_dir)
    # Before the terminal starts: its watcher may see agy's trust menu during cold start.
    mint_agy_launch_id(bridge_dir)

    # agy's first-run onboarding wizard would hang a host-spawned terminal (no TTY
    # to answer it, blank web UI). Its completion marker is pre-accepted below by
    # ``seed_isolated_agy_home``, in the isolated dir agy reads under
    # ``--gemini_dir``; seeding the real ``~/.gemini`` marker as well would write
    # the user's tree for a file this launch never reads.

    argv, env_overrides = await asyncio.to_thread(
        build_agy_launch,
        conversation_id=external_session_id if resume else None,
        model=model,
        resume=resume,
        # Web-attended: a web client drives agy's request-review prompt over the
        # tunnel, so this is NOT headless. Bypass comes only via the pass-through
        # args below (see docstring). permission_mode is left unset for the same
        # reason — the runner has no separate per-tool mode to map here.
        permission_mode=None,
        headless=False,
        extra_args=terminal_launch_args,
        log_dir=bridge_dir,
        check_exposure=False,
    )

    # Wire the Omnigent MCP relay so the wrapped agy gets the sys_* tools
    # (spawn sub-agent sessions, drive Omnigent terminals, list agents/models,
    # sys_os_*) — the only native harness that otherwise lacks them (#1194).
    # agy has no --mcp-config flag and ignores ANTIGRAVITY_* env knobs. It does
    # accept the hidden --gemini_dir flag, so keep the process HOME real for auth
    # providers such as macOS Keychain, but point agy's config/state root at a
    # per-session isolated Gemini dir. This avoids clobbering the user's
    # interactive ~/.gemini/config/mcp_config.json and avoids the concurrency
    # footgun of one shared bridge-specific config file. The relay subprocess is
    # the same shared ``serve-mcp`` claude/codex/cursor use. Offloaded to a thread
    # (file I/O) and done BEFORE terminal launch so agy sees the config on its
    # first MCP scan.
    await asyncio.to_thread(write_mcp_config, bridge_dir)
    env_overrides = {
        **env_overrides,
        **await asyncio.to_thread(
            seed_isolated_agy_home,
            bridge_dir,
        ),
    }
    memory_preference = await _session_memory_opted_out(agent_spec, server_client, session_id)
    startup_instructions = await _native_startup_instructions(
        agent_spec,
        server_client,
        session_id,
        workspace=workspace,
        memory_suppressed=memory_preference is not False,
    )
    try:
        await asyncio.to_thread(write_agent_instructions, bridge_dir, startup_instructions)
    except (OSError, ValueError) as error:
        _logger.warning(
            "Could not write Antigravity startup instructions (%s); terminal launch will continue",
            type(error).__name__,
            extra={"session_id": session_id},
        )
    # agy's periodic feedback survey shares its "esc to cancel" footer with the
    # running-turn marker, so a web turn injected while it is up is misread as an
    # active turn and lost (#1494). Disable it before launch. agy now runs under
    # the real HOME with an isolated --gemini_dir, so the survey setting must be
    # written into that isolated dir (ensure_agy_feedback_survey_disabled appends
    # /.gemini/antigravity-cli/settings.json to its arg), NOT the user's real
    # HOME — env_overrides no longer carries a HOME key.
    await asyncio.to_thread(
        ensure_agy_feedback_survey_disabled,
        agy_home_dir(bridge_dir),
        launch_env={**os.environ, **env_overrides},
    )
    command = resolve_harness_command(
        "antigravity-native", default=argv[0], cfg=load_effective_config(workspace=workspace)
    )
    argv = [command, f"--gemini_dir={agy_gemini_dir(bridge_dir)}", *argv[1:]]
    from omnigent.harnesses.antigravity_native.gateway import wrap_agy_gateway_launch

    argv = wrap_agy_gateway_launch(argv, env_overrides)
    # Start the shared comment/sys_* relay against THIS session's bridge dir before
    # launch so its tool_relay.json is on disk when agy first scans the MCP server.
    # ``await_notify=False``: agy starts its MCP client lazily, so awaiting the
    # tools/list_changed notification would stall the launch (mirrors codex). The
    # _run_turn_bg first-turn fallback re-ensures this for any session whose
    # terminal was launched outside this path.
    if ensure_comment_relay is not None:
        relay_labels = (
            {k: v for k, v in labels.items() if isinstance(k, str) and isinstance(v, str)}
            if isinstance(labels, dict)
            else None
        )
        await ensure_comment_relay(
            session_id,
            bridge_id=bridge_id,
            explicit_bridge_dir=bridge_dir,
            await_notify=False,
            session_labels=relay_labels,
            memory_suppressed=memory_preference is not False,
        )

    _logger.info(
        "Antigravity terminal auto-create starting: session=%s workspace=%s resume=%s "
        "bridge_dir=%s args_count=%d",
        session_id,
        workspace,
        resume,
        bridge_dir,
        len(argv) - 1,
        extra={"session_id": session_id},
    )

    # Resolve every fallible input BEFORE registering the terminal resource, so a
    # failure here (missing RUNNER_SERVER_URL, an unwritable bridge dir) leaves no
    # reader-less terminal behind. A registered-but-reader-less terminal never
    # self-heals: a later ensure sees the existing runner-owned terminal and
    # returns without starting a reader, so the web UI stays blank. Only the
    # non-raising terminal-bound work (tmux pane lookup, task spawn) runs after
    # ``launch_terminal``.
    #
    # Reconstruct the server URL + refresh-capable auth from the runner's own
    # environment, exactly like ``_auto_create_claude_terminal``.
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    server_url = _required_runner_env("RUNNER_SERVER_URL")
    auth_factory = await asyncio.to_thread(_make_auth_token_factory)
    auth_token = await asyncio.to_thread(auth_factory) if auth_factory is not None else None
    runner_headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}

    # Seed bridge state with the id known so far (the real id on resume; on a
    # fresh launch a placeholder the cold-start below replaces with agy's real
    # cascade id once agy is live, so the RPC reader binds the real conversation).
    # No durable read cursor is seeded: the reader keeps an in-memory seen-set
    # (the transcript forwarder's cursor was retired in the Task 12 cutover).
    write_bridge_state(
        bridge_dir,
        AntigravityNativeBridgeState(
            session_id=session_id,
            conversation_id=external_session_id or _mint_runner_agy_conversation_id(),
        ),
    )

    terminal_view = await resource_registry.launch_required_terminal(
        session_id=session_id,
        terminal_name="antigravity",
        session_key="main",
        resource_role=ANTIGRAVITY_NATIVE_TERMINAL_ROLE,
        spec=TerminalEnvSpec(
            # caller_process + sandbox:none mirrors the antigravity-native agent
            # spec (_materialize_antigravity_agent_spec). The terminal IS the
            # agent, so this is a REQUIRED terminal (its death ends the session),
            # like claude/codex/pi native. An explicit sandbox is mandatory:
            # without it launch_required_terminal falls back to
            # _default_sandbox_for_platform (linux_bwrap), which fails in the
            # unprivileged uid-1000 host pods (bwrap needs userns) — agy needs
            # no OS sandbox here (its own --sandbox flag governs tool access).
            os_env=OSEnvSpec(
                type="caller_process",
                cwd=str(workspace),
                sandbox=OSEnvSandboxSpec(type="none"),
            ),
            command=argv[0],
            args=list(argv[1:]),
            env=env_overrides,
            # Match the local ``omnigent antigravity`` terminal scrollback.
            scrollback=100_000,
            # Let agy's full-screen TUI escape sequences reach the web xterm.
            tmux_allow_passthrough=True,
            # Start agy immediately (NOT on first client attach), matching the
            # claude/codex auto-create paths. This host-spawned web flow has no
            # human TTY, and agy must be live before any client attaches: the
            # cold-start below mints agy's cascade over connect-RPC, the RPC reader
            # mirrors its conversation, and the executor delivers web turns over
            # ``SendUserCascadeMessage`` — all of which need agy running whether or
            # not the user has opened the Terminal panel. agy runs headlessly in
            # the tmux pane (the pty is enough; verified against agy 1.0.10), and a
            # later web attach simply views the already-running pane. (The CLI
            # ``omnigent antigravity`` path keeps start-on-attach: there a human
            # TTY is the driver.)
            tmux_start_on_attach=False,
        ),
    )

    # Resolve THIS session's own agy tmux pane (socket + target). Used to scope
    # the cold-start's ``StartCascade`` port to the agy running under this
    # session's pane (so a multi-agy host cannot cross-bind to a foreign agy) AND,
    # below, for the first-turn TUI bootstrap. The RPC reader discovers its own
    # connect-RPC port from bridge state (cascade id → port), so it needs no pane;
    # the pane is still required so the executor can type the FIRST web turn into
    # agy's TUI before any conversation exists. ``_terminal_tmux_pane`` is fully
    # defensive (never raises for a valid or absent terminal), so NOTHING fallible
    # runs between the terminal registration above and the reader below — a
    # partial failure can never leave a registered terminal without a reader
    # (which a later ensure would see and return 200 for, never self-healing).
    tmux_socket, tmux_target = _terminal_tmux_pane(
        resource_registry, session_id, "antigravity", "main"
    )

    # Cold-start the conversation over connect-RPC on a FRESH launch so the
    # executor's turn-1 has a real cascade id (no send-keys, no waiting for the
    # TUI to lazily mint one): the runner mints the cascade via ``StartCascade``,
    # writes that real id into bridge state (replacing the ``agy_conv_*``
    # placeholder seeded above), and PATCHes it onto the session as
    # ``external_session_id`` so a later ``--resume`` continues it. The pane
    # (resolved above) scopes the ``StartCascade`` port to THIS session's agy.
    # Resume launches already hold agy's real id (``external_session_id``), so
    # cold-starting would create a second empty conversation — skip it.
    # Best-effort and NON-RAISING (see ``_cold_start_agy_conversation``): a failure
    # leaves the placeholder and the reader simply keeps polling discovery until a
    # real id appears, so this stays inside the "nothing fallible between terminal
    # registration and reader start" window. Done BEFORE the reader spawns so the
    # reader binds the real id.
    if not resume:
        await _cold_start_agy_conversation(
            bridge_dir,
            session_id,
            server_client=server_client,
            tmux_socket=tmux_socket,
            tmux_target=tmux_target,
            timeout_s=_AGY_COLD_START_PORT_TIMEOUT_S,
        )

    # Start the RPC streaming reader + interaction bridge server-side (the read
    # path that replaced the retired transcript forwarder). It mirrors agy's
    # conversation over connect-RPC and surfaces WAITING interactions as web
    # elicitations via the Task 9 hook. The reader owns its own Omnigent client
    # (built by the shared ``run_reader_with_bridge`` helper) from the server URL +
    # refresh-capable auth resolved above. Reuses the same per-session
    # background-task registry, so a session never runs two readers at once and a
    # terminal re-create cancels the prior reader.
    _reader_task = asyncio.create_task(
        _run_antigravity_reader(
            base_url=server_url,
            headers=runner_headers,
            auth=_RunnerDatabricksAuth(auth_factory),
            session_id=session_id,
            bridge_dir=bridge_dir,
        ),
        name=f"antigravity-reader-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _reader_task)

    # Advertise the tmux pane so the executor can deliver the FIRST web turn into
    # the agy TUI (agy mints its conversation only after it processes input; the
    # connect-RPC fast path cannot address a conversation that does not exist
    # yet). Done AFTER the reader is registered and made best-effort/off-loop:
    # this is a fallible filesystem write, and the "a registered runner-owned
    # terminal implies a running reader" invariant requires nothing fallible
    # to abort the launch between terminal registration and reader start. A
    # write failure (or a truly remote runner with no local pane) leaves the
    # reader running; the executor's first-turn bootstrap then surfaces a clear
    # "tmux target was not advertised" error and a later ensure can re-advertise.
    if tmux_socket is not None and tmux_target is not None:
        try:
            await asyncio.to_thread(
                write_tmux_target,
                bridge_dir,
                socket_path=tmux_socket,
                tmux_target=tmux_target,
            )
        except OSError:
            _logger.warning(
                "Could not advertise antigravity tmux target for session %s; the first "
                "web turn's TUI bootstrap will report it until a later ensure re-advertises.",
                session_id,
                exc_info=True,
            )

    # Announce the terminal to clients ONLY after the reader is started and
    # registered. ``session_resource_view_to_dict`` serialization + the publish
    # are the LAST steps, so any failure happens before clients are told the
    # terminal exists — preserving the "a registered runner-owned terminal
    # implies a running reader" invariant the ensure path relies on.
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": session_resource_view_to_dict(terminal_view),
        },
    )
    _logger.info(
        "Auto-created antigravity terminal + RPC reader for session %s",
        session_id,
    )
    return terminal_view


def _mint_runner_agy_conversation_id() -> str:
    """
    Mint a placeholder agy conversation id for a fresh runner launch.

    agy mints its own UUID and ignores any id we assign, so this seeds bridge
    state only until the cold-start replaces it with agy's real cascade id (or,
    if cold-start fails, until the reader's discovery binds the real id once a
    turn creates the conversation). Mirrors
    :func:`omnigent.harnesses.antigravity_native.main._mint_agy_conversation_id`.

    :returns: An ``"agy_conv_<hex>"`` placeholder id.
    """
    return f"agy_conv_{uuid.uuid4().hex}"


# Cold-start port-discovery budget. agy's connect-RPC server binds its loopback
# port a moment AFTER the process starts (per-process, BEFORE any conversation
# exists), so the bootstrap polls rather than probing once. The total wait is
# bounded so a never-binding agy cannot hang the launch; the reader still spawns
# afterward and keeps polling discovery as a functional fallback.
_AGY_COLD_START_PORT_TIMEOUT_S = 20.0
_AGY_COLD_START_PORT_POLL_INTERVAL_S = 0.25
# A non-empty model catalog is the first reliable signal that agy post-login
# initialization has reached the model service. Live cold starts still needed a
# short settling window after that response before StartCascade was reliable.
_AGY_COLD_START_MODEL_STABILIZATION_S = 4.0


async def _agy_cold_start_poll_sleep(seconds: float) -> None:
    """
    Sleep between agy cold-start port-discovery polls.

    Indirection point so tests can stub the poll backoff without patching the
    process-wide ``asyncio.sleep`` (the ``no-global-asyncio-patch`` lint hook
    bans patching the module singleton). Mirrors :func:`_wake_retry_sleep`.

    :param seconds: Seconds to wait before the next port probe, e.g. ``0.25``.
    :returns: None.
    """
    await asyncio.sleep(seconds)


# How long to wait for agy to write a cold-started conversation into this
# session's Gemini dir before judging it foreign. agy creates the db as part of
# ``StartCascade`` (observed same-second), so this only absorbs filesystem lag.
_AGY_CASCADE_OWNERSHIP_GRACE_S = 3.0
_AGY_CASCADE_OWNERSHIP_POLL_S = 0.25


async def _agy_cascade_is_locally_owned(bridge_dir: Path, cascade_id: str) -> bool:
    """
    Whether *cascade_id* belongs to the agy running under THIS bridge dir.

    agy stores each conversation as
    ``<gemini_dir>/antigravity-cli/conversations/<id>.db``, and a ``StartCascade``
    lands in the store of whichever agy answered the port — so the presence of
    that file in OUR Gemini dir is the ownership proof the cold-start cannot get
    any other way (no conversation exists yet to check by id).

    Polls up to :data:`_AGY_CASCADE_OWNERSHIP_GRACE_S` so ordinary filesystem lag
    is not mistaken for foreign ownership.

    :param bridge_dir: This session's native Antigravity bridge directory.
    :param cascade_id: The conversation id just created by ``StartCascade``.
    :returns: ``True`` when the conversation db exists in this session's Gemini
        dir within the grace window.
    """
    from omnigent.harnesses.antigravity_native.bridge import agy_conversation_db

    db = agy_conversation_db(bridge_dir, cascade_id)
    deadline = time.monotonic() + _AGY_CASCADE_OWNERSHIP_GRACE_S
    while True:
        if await asyncio.to_thread(db.is_file):
            return True
        if time.monotonic() >= deadline:
            return False
        await _agy_cold_start_poll_sleep(_AGY_CASCADE_OWNERSHIP_POLL_S)


async def _cold_start_agy_conversation(
    bridge_dir: Path,
    session_id: str,
    *,
    server_client: httpx.AsyncClient | None = None,
    tmux_socket: Path | None = None,
    tmux_target: str | None = None,
    timeout_s: float = _AGY_COLD_START_PORT_TIMEOUT_S,
) -> str | None:
    """
    Cold-start agy's conversation over connect-RPC and own its id (best-effort).

    The fresh-launch bootstrap: the runner mints the conversation over
    ``StartCascade`` so the executor's turn-1 has a real cascade id, instead of
    waiting for the agy TUI to lazily create one on its first typed turn. The
    connect-RPC port is resolved by
    :func:`omnigent.harnesses.antigravity_native.rpc.resolve_cold_start_agy_rpc_port`:
    scoped to THIS session's own agy via its tmux pane (``tmux_socket`` /
    ``tmux_target``) so a host running several agy instances (sub-agent fan-out /
    shared runner) cannot ``StartCascade`` onto a FOREIGN agy and permanently
    cross-bind the session — the conversation-ownership check that normally
    disambiguates is not usable yet (no conversation exists). It falls back to the
    lowest ``Heartbeat``-answering candidate (current behavior) only when no local
    pane is reachable (remote runner), or once our agy is up in the pane but its
    port is not lsof-attributable; while our agy is NOT yet up in the pane it keeps
    polling rather than risk a foreign-agy candidate. This polls that resolver
    until a port binds and ``GetAvailableModels`` returns a non-empty catalog,
    allows agy post-login initialization to settle, then ``StartCascade``s a
    runner-generated
    ``uuid4`` and writes THAT real id into bridge state (replacing the
    ``agy_conv_*`` placeholder) so :func:`read_bridge_state` returns the real id
    and the reader/executor address the cold-started conversation directly.

    The cold-started id is also PATCHed onto the Omnigent session as
    ``external_session_id`` (best-effort, mirroring codex/pi) so a later
    ``--resume`` reads it back and passes ``--conversation <id>`` to continue
    agy's actual conversation — the read-path replacement for the forwarder's
    ``_patch_external_session_id``. Only the fresh-launch caller invokes this
    (``if not resume:``); a resume already holds agy's real id, so it neither
    cold-starts nor re-PATCHes. As defense-in-depth (mirroring the CLI cold-start),
    this ALSO early-returns the existing id when bridge state already holds a
    non-placeholder conversation id, so it can never cold-start over a real id even
    if a future caller forgets the resume gate.

    **Best-effort, never raises.** A bootstrap failure (no port within
    *timeout_s*, no ready model catalog within *timeout_s*, or ``StartCascade``
    erroring) must NOT abort the auto-create:
    that would leave a registered terminal with no reader (which a later
    ensure sees and returns 200 for, never self-healing). On failure this logs
    and returns ``None`` (the placeholder stays; the reader's discovery then binds
    agy's real id once a turn creates the conversation). The sync
    RPC/poll work runs in :func:`asyncio.to_thread` so the event loop is never
    blocked.

    :param bridge_dir: Native Antigravity bridge directory whose ``state.json``
        the real cold-started id is written into.
    :param session_id: Owning session/conversation id (for log correlation and
        the ``external_session_id`` PATCH target).
    :param server_client: Runner Omnigent server client used for the
        ``external_session_id`` PATCH. ``None`` skips the PATCH (the cascade id is
        still written to bridge state).
    :param tmux_socket: This session's tmux socket path, used to scope the
        ``StartCascade`` port to the agy running under this session's pane.
        ``None`` (remote runner / no local pane) falls back to the candidate scan.
    :param tmux_target: This session's tmux target (e.g. ``"main"``), paired with
        ``tmux_socket`` for the pane-scoped port resolution.
    :param timeout_s: Total seconds to wait for agy's connect-RPC port and model
        catalog to become ready.
    :returns: The real (cold-started) cascade/conversation id on success, or
        ``None`` when no port answered in time or ``StartCascade`` failed.
    """
    from omnigent.harnesses.antigravity_native.bridge import (
        is_placeholder_conversation_id,
        read_bridge_state,
        update_conversation_id,
    )
    from omnigent.harnesses.antigravity_native.rpc import (
        AntigravityRpcError,
        get_available_models,
        resolve_cold_start_agy_rpc_port,
        start_cascade,
    )

    # Defense-in-depth (mirrors the CLI cold-start in ``antigravity_native.py``):
    # the caller only invokes this on a fresh launch (``if not resume:``), but a
    # non-placeholder id in bridge state means agy's real conversation already
    # exists — cold-starting would create a second empty conversation and clobber
    # the real id. Refuse so this can never cold-start over a real id even if a
    # future caller forgets the resume gate.
    state = await asyncio.to_thread(read_bridge_state, bridge_dir)
    if state is not None and not is_placeholder_conversation_id(state.conversation_id):
        return state.conversation_id

    deadline = time.monotonic() + timeout_s
    port: int | None = None
    while True:
        # Scope to THIS session's pane agy (avoids binding a foreign agy on a
        # multi-agy host); falls back to the lowest validated candidate when no
        # local pane is reachable or the pane is not resolvable yet.
        port = await asyncio.to_thread(resolve_cold_start_agy_rpc_port, tmux_socket, tmux_target)
        if port is not None:
            try:
                catalog = await asyncio.to_thread(get_available_models, port)
            except (httpx.HTTPError, ValueError):
                catalog = {}
            models = catalog.get("models")
            if isinstance(models, dict) and models:
                break
        if time.monotonic() >= deadline:
            _logger.warning(
                "Antigravity cold-start: agy did not expose a ready model catalog within "
                "%.0fs for session %s; leaving the placeholder conversation id for the "
                "reader to bind once a turn creates the conversation.",
                timeout_s,
                session_id,
            )
            return None
        await _agy_cold_start_poll_sleep(_AGY_COLD_START_PORT_POLL_INTERVAL_S)

    await _agy_cold_start_poll_sleep(_AGY_COLD_START_MODEL_STABILIZATION_S)
    cascade_id = str(uuid.uuid4())
    try:
        await asyncio.to_thread(start_cascade, port, cascade_id)
    except AntigravityRpcError:
        _logger.warning(
            "Antigravity cold-start: StartCascade failed on port %s for session %s; leaving "
            "the placeholder conversation id for the reader to bind.",
            port,
            session_id,
            exc_info=True,
        )
        return None
    # Confirm the cascade landed in THIS session's Gemini dir before adopting it.
    # ``StartCascade`` against a foreign agy succeeds and returns an id, but that
    # agy writes the conversation into its OWN ``--gemini_dir`` — persisting the
    # id would durably cross-bind this session (the reader mirrors another
    # session's conversation while our agy is orphaned). Belt-and-braces behind
    # the port scoping in ``resolve_cold_start_agy_rpc_port``.
    if not await _agy_cascade_is_locally_owned(bridge_dir, cascade_id):
        _logger.warning(
            "Antigravity cold-start: conversation %s created on port %s is NOT in this "
            "session's Gemini dir — StartCascade hit a FOREIGN agy. Discarding it and "
            "leaving the placeholder for session %s; the reader will bind our agy's own "
            "conversation once a turn creates it.",
            cascade_id,
            port,
            session_id,
        )
        return None
    # Refuse to replace a real id: the reader may have adopted the TUI-minted
    # cascade meanwhile, and the headless phantom must not clobber it.
    if not await asyncio.to_thread(
        update_conversation_id, bridge_dir, cascade_id, expect_placeholder=True
    ):
        state = await asyncio.to_thread(read_bridge_state, bridge_dir)
        if state is not None and not is_placeholder_conversation_id(state.conversation_id):
            _logger.info(
                "Antigravity cold-start: bridge state already binds conversation %s for "
                "session %s (the reader adopted it meanwhile); discarding cold-start "
                "cascade %s.",
                state.conversation_id,
                session_id,
                cascade_id,
            )
            return state.conversation_id
        _logger.warning(
            "Antigravity cold-start: could not persist cold-started conversation id %s for "
            "session %s (no bridge state to update, or the binding changed concurrently); "
            "the reader will stay on the placeholder id.",
            cascade_id,
            session_id,
        )
    # Do NOT record this cold-start cascade as the session's external_session_id:
    # it is the headless ``StartCascade`` bootstrap that the agy TUI never
    # displays. The TUI mints its OWN cascade on the first typed turn, which the
    # read driver ADOPTS in place and records as external_session_id (see
    # ``antigravity_native_reader._record_external_session_id``). Recording the
    # phantom here used to lose the whole conversation on resume: a later
    # ``--resume`` launched ``--conversation <phantom>`` and loaded an EMPTY
    # conversation. external_session_id is set-once, so it MUST be left unset here
    # for the reader's adoption PATCH to set the real id.
    del server_client  # retained for signature parity; no longer PATCHes here
    _logger.info(
        "Antigravity cold-start: created conversation %s on port %s for session %s",
        cascade_id,
        port,
        session_id,
    )
    return cascade_id


def _terminal_tmux_pane(
    resource_registry: SessionResourceRegistry,
    session_id: str,
    terminal_name: str,
    session_key: str,
) -> tuple[Path | None, str | None]:
    """
    Return a launched terminal's tmux socket + target when locally reachable.

    Used to bind the antigravity forwarder's conversation discovery to this
    session's own agy pane. Returns ``(None, None)`` when the registry has no
    live instance for the triple (the forwarder then uses its bounded-ambiguity
    fallback).

    :param resource_registry: Session resource registry exposing the terminal
        registry.
    :param session_id: Owning session/conversation id.
    :param terminal_name: Terminal spec name, e.g. ``"antigravity"``.
    :param session_key: Session key, e.g. ``"main"``.
    :returns: ``(tmux_socket, tmux_target)`` or ``(None, None)``.
    """
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is None:
        return None, None
    instance = terminal_registry.get(session_id, terminal_name, session_key)
    if instance is None or not instance.running:
        return None, None
    # ``socket_path`` is a Path and ``tmux_target`` a str on the live terminal
    # instance (see omnigent.inner.terminal). Guard defensively so a registry
    # variant without them falls back to the forwarder's ambiguity path.
    socket_path = getattr(instance, "socket_path", None)
    target = getattr(instance, "tmux_target", None)
    tmux_socket = Path(socket_path) if isinstance(socket_path, (str, Path)) else None
    tmux_target = target if isinstance(target, str) and target else None
    return tmux_socket, tmux_target


async def _session_payload_for_host_spawn_check(
    server_client: httpx.AsyncClient | None,
    session_id: str,
) -> _JsonObject | None:
    """
    Fetch a session snapshot for Codex host-spawn detection.

    :param server_client: The runner's Omnigent server HTTP client, or
        ``None`` in embedded/test setups.
    :param session_id: Session/conversation id, e.g.
        ``"conv_abc123"``.
    :returns: Parsed session JSON object, or ``None`` when the
        snapshot cannot be retrieved.
    """
    if server_client is None:
        return None
    try:
        resp = await server_client.get(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
            params=_SESSION_METADATA_PARAMS,
            timeout=_LAUNCH_CONFIG_FETCH_TIMEOUT_S,
        )
    except httpx.HTTPError:
        _logger.warning(
            "Could not resolve host_id for %s; skipping codex terminal auto-create",
            session_id,
        )
        return None
    if resp.status_code != 200:
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


async def _codex_session_needs_runner_terminal(
    server_client: httpx.AsyncClient | None,
    session_id: str,
) -> bool:
    """
    Whether the runner must auto-create the Codex terminal for a session.

    The runner owns the terminal for every codex-native session, including
    top-level CLI sessions. Older top-level CLI sessions used to run their
    own app-server/TUI/forwarder; that split ownership caused competing
    setup and teardown. Now all codex-native sessions need runner
    auto-create:

    - **Host-spawned (web-UI) top-level sessions** carry a ``host_id``.
    - **Sub-agent children** (dispatched server-side via
      ``sys_session_send``) carry a ``parent_session_id`` but no
      ``host_id`` of their own. No CLI ever manages a sub-agent terminal,
      so the runner must create it regardless of whether the *parent* was
      host- or CLI-spawned. (Gating on the parent's ``host_id`` was a
      regression: codex-native sub-agents under a CLI-driven parent —
      e.g. polly run via ``omnigent run --server`` — silently never got
      a terminal and the dispatch no-op'd.)

    - **CLI top-level sessions** have neither ``host_id`` nor
      ``parent_session_id`` but still need the runner to own the app-server
      and terminal.

    Returns ``False`` only when the lookup fails; without a session
    snapshot, the runner cannot confirm this is a codex-native session.

    :param server_client: The runner's Omnigent server HTTP client, or ``None`` in
        embedded/test setups.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :returns: ``True`` when the session snapshot exists; ``False`` on
        lookup failure.
    """
    payload = await _session_payload_for_host_spawn_check(server_client, session_id)
    if payload is None:
        return False
    return True


def _codex_native_model_from_spec(agent_spec: AgentSpec | ResolvedSpec | None) -> str | None:
    """
    Read the Codex model default from a resolved agent spec.

    Reads the canonical ``spec.executor.model`` field (the same field the
    in-process codex harness consumes via ``_resolve_spec_model``), falling
    back to ``executor.config["model"]`` for bundle specs that pin the model
    inside the harness config block. Gateway-routed ``databricks-*`` ids are
    valid Codex models on the Databricks path, so they pass through.

    :param agent_spec: Agent spec object, or a resolved wrapper carrying a
        ``spec`` attribute. ``None`` means no spec was available.
    :returns: Model id, e.g. ``"gpt-5.4-mini"``, or ``None``.
    """
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    if spec is None:
        return None
    model = spec.executor.model
    if isinstance(model, str) and model:
        return model
    config_model = spec.executor.config.get("model")
    return config_model if isinstance(config_model, str) and config_model else None


def _claude_native_model_from_spec(agent_spec: AgentSpec | ResolvedSpec | None) -> str | None:
    """
    Read the Claude Code model id to launch the native TUI with, from a spec.

    Reads the canonical ``spec.executor.model`` field (the same field the
    in-process claude-sdk harness consumes via ``_resolve_spec_model``). Unlike
    cursor-native, gateway-routed ``databricks-*`` ids are valid Claude Code
    models when the launch is wired through the Databricks Unity Gateway, so they
    are passed through.

    :param agent_spec: Agent spec object, or a resolved wrapper carrying a
        ``spec`` attribute. ``None`` means no spec was available.
    :returns: A Claude model id, e.g. ``"claude-sonnet-5"``, or ``None`` when
        the spec declares no model pin.
    """
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    if spec is None:
        return None
    model = spec.executor.model
    if not isinstance(model, str) or not model:
        return None
    return model


def _opencode_session_instructions_from_spec(
    agent_spec: AgentSpec | ResolvedSpec | None,
) -> str | None:
    """Compose the session-snapshot instructions written to OpenCode's AGENTS.md.

    Author instructions plus the spec-level framework instructions from
    ``omnigent.runtime.prompt``. No per-request text or turn-bound framework
    text is included: AGENTS.md is written once per launch and read for every
    later turn. Tool schemas are empty, matching the runner's own composition.

    :param agent_spec: Agent spec object, or a resolved wrapper carrying a
        ``spec`` attribute. ``None`` means no spec was available.
    :returns: The composed text, or stable image guidance when there is no spec.
    """
    from omnigent.runtime.prompt import (
        build_instructions_nullable,
        build_native_startup_instructions,
    )

    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    if spec is None:
        return build_native_startup_instructions(None)
    return build_instructions_nullable(spec, None, [])


def _native_startup_instructions_from_spec(
    agent_spec: AgentSpec | ResolvedSpec | None,
) -> str:
    """Compose native startup instructions without turn-bound framework metadata.

    Shared by Claude/Pi native's ``--append-system-prompt`` and Codex native's
    ``developer_instructions``. The shared composer preserves author text and
    adds only guidance that applies throughout the native session.

    :param agent_spec: Agent spec object, or a resolved wrapper carrying a
        ``spec`` attribute. ``None`` means no spec was available.
    :returns: Author instructions followed by stable framework guidance.
    """
    from omnigent.runtime.prompt import build_native_startup_instructions

    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    return build_native_startup_instructions(spec)


async def _antigravity_startup_agent_spec(
    session_id: str,
    resolve: Callable[[str], Awaitable[AgentSpec | None]],
) -> AgentSpec | None:
    """Prepare framework guidance if optional Antigravity instruction retrieval fails."""
    from omnigent.runner._entry import AgentSpecFetchError

    try:
        return await resolve(session_id)
    except AgentSpecFetchError:
        _logger.warning(
            "Could not fetch Antigravity startup instructions; preparing framework "
            "guidance: session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        return None


async def _native_startup_instructions(
    agent_spec: AgentSpec | ResolvedSpec | None,
    server_client: httpx.AsyncClient | None,
    session_id: str,
    *launch_notes: str | None,
    workspace: str | Path | None = None,
    memory_suppressed: bool = False,
    memory_guidance_task: asyncio.Task[str | None] | None = None,
) -> str:
    """
    Compose a native harness's startup instructions, including long-term memory.

    Joins :func:`_native_startup_instructions_from_spec`, any launch notes (e.g.
    the routed spawn note), the memory guidance, and the session instructions the
    server last sent for *session_id*, skipping empty parts.

    :param agent_spec: The session's agent spec, or ``None``.
    :param server_client: The runner's client for the Omnigent server, used to
        fetch the memory index.
    :param session_id: The session being launched.
    :param launch_notes: Additional framework notes, in order; ``None`` skipped.
    :param workspace: The session's working directory, which names its project
        in the memory guidance.
    :param memory_guidance_task: A task from :func:`_start_memory_guidance_prefetch`
        for this launch, awaited instead of reading the memory index again.
    :returns: The joined text.
    """
    if memory_suppressed:
        memory_guidance = None
    elif memory_guidance_task is not None:
        memory_guidance = await memory_guidance_task
    else:
        memory_guidance = await memory_startup_guidance(
            server_client,
            session_id,
            _memory_skill_spec(agent_spec, False),
            workspace=workspace,
        )
    parts = [
        _native_startup_instructions_from_spec(agent_spec),
        *launch_notes,
        memory_guidance,
        latest_session_instructions(session_id),
    ]
    return "\n\n".join(part for part in parts if part)


def _start_memory_guidance_prefetch(
    agent_spec: AgentSpec | ResolvedSpec | None,
    server_client: httpx.AsyncClient | None,
    session_id: str,
    *,
    workspace: str | Path | None,
    memory_suppressed: bool,
) -> asyncio.Task[str | None] | None:
    """
    Start reading the memory index so it overlaps the launch's other server reads.

    The index is a few sequential round trips to the server, and the launch's
    feature, preference and import-offer checks do not depend on it. Pass the
    task to :func:`_native_startup_instructions`. Never raises, like
    :func:`memory_startup_guidance`, so an unawaited task ends on its own.

    :param agent_spec: The session's agent spec, or ``None``.
    :param server_client: The runner's client for the Omnigent server.
    :param session_id: The session being launched.
    :param workspace: The session's working directory.
    :param memory_suppressed: Whether the launch leaves memory out.
    :returns: The task, or ``None`` when the launch has no memory index.
    """
    if memory_suppressed or server_client is None:
        return None
    return asyncio.create_task(
        memory_startup_guidance(
            server_client,
            session_id,
            _memory_skill_spec(agent_spec, False),
            workspace=workspace,
        )
    )


async def _discard_memory_guidance_prefetch(task: asyncio.Task[str | None] | None) -> None:
    """Stop an unconsumed prefetch and wait for it, so a failed launch leaves no task behind."""
    if task is None or task.done():
        return
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# Claude Code's own setting for its machine-local auto memory.
_CLAUDE_AUTO_MEMORY_OFF_ENV = "CLAUDE_CODE_DISABLE_AUTO_MEMORY"
# Codex's own setting for its machine-local memory, as a config override.
_CODEX_OWN_MEMORY_OFF_OVERRIDE = "features.memories=false"
# A slow server must not delay the launch.
_OMNIGENT_MEMORY_CHECK_SECONDS = 5.0


async def _session_has_omnigent_memory(
    agent_spec: AgentSpec | ResolvedSpec | None, server_client: httpx.AsyncClient | None
) -> bool:
    """
    Whether the agent has the memory tools and the server confirms memory is on.

    A missing backend leaves native memory available. An unreadable preference
    is handled separately by the launch helpers.

    :param agent_spec: The session's agent spec, or ``None``.
    :param server_client: The runner's client for the Omnigent server.
    """
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    if spec is None or not spec.tool_groups.memory or server_client is None:
        return False
    from omnigent.runner.tool_dispatch import _server_has_memory

    try:
        return await asyncio.wait_for(
            _server_has_memory(server_client), timeout=_OMNIGENT_MEMORY_CHECK_SECONDS
        )
    except Exception:
        _logger.debug("memory availability unknown; the harness keeps its own", exc_info=True)
        return False


async def _claude_auto_memory_env(
    agent_spec: AgentSpec | ResolvedSpec | None,
    server_client: httpx.AsyncClient | None,
    *,
    opted_out: bool | None,
) -> dict[str, str]:
    """
    Disable native memory for managed-memory sessions or an unknown preference.

    Two memory systems would keep separate, possibly conflicting notes, and
    Claude Code's stays on the host, so a sandboxed session would lose it. A
    value already set in the runner's environment is kept unless the preference
    could not be read.

    :param agent_spec: The session's agent spec, or ``None``.
    :param server_client: The runner's client for the Omnigent server.
    :param opted_out: The session owner's refreshed choice, or ``None`` if unknown.
    :returns: ``{"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}`` when Omnigent memory
        is on or the preference is unknown, otherwise ``{}``.
    """
    if opted_out is None:
        return {_CLAUDE_AUTO_MEMORY_OFF_ENV: "1"}
    if opted_out:
        return {}
    if _CLAUDE_AUTO_MEMORY_OFF_ENV in os.environ:
        return {}
    has_memory = await _session_has_omnigent_memory(
        _memory_skill_spec(agent_spec, opted_out), server_client
    )
    return {_CLAUDE_AUTO_MEMORY_OFF_ENV: "1"} if has_memory else {}


async def _session_memory_opted_out(
    agent_spec: AgentSpec | ResolvedSpec | None,
    client: httpx.AsyncClient | None,
    session_id: str | None,
) -> bool | None:
    """Refresh the choice on launch; fail closed when an advertised setting is unavailable."""
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    snapshot = spec is not None and spec.memory_opted_out
    if spec is not None and spec.memory_preference_available:
        if client is not None and session_id:
            try:
                # Launch fails closed on the first unavailable preference, including a 429.
                resp = await client.get(  # custom-lint: disable=server-call-retry -- fail closed
                    "/v1/settings/managed-memory",
                    headers={ORCHESTRATION_SOURCE_HEADER: session_id},
                    timeout=_OMNIGENT_MEMORY_CHECK_SECONDS,
                )
                if resp.status_code == 200:
                    enabled = resp.json().get("enabled")
                    if isinstance(enabled, bool):
                        return not enabled
            except Exception:
                _logger.debug(
                    "Memory preference unavailable; disabling native memory", exc_info=True
                )
        return None
    return snapshot


def _memory_skill_spec(
    agent_spec: AgentSpec | ResolvedSpec | None, opted_out: bool | None
) -> AgentSpec | ResolvedSpec | None:
    """Suppress framework memory skills when the launch cannot use managed memory."""
    spec = _unwrap_resolved_spec(agent_spec)
    if spec is None:
        return agent_spec
    from omnigent.memory_availability import with_authored_memory_tools, without_memory_tools

    if opted_out is False:
        if spec.memory_opted_out and spec.memory_preference_available:
            return with_authored_memory_tools(spec)
        return agent_spec
    return without_memory_tools(spec)


async def _codex_own_memory_launch(
    agent_spec: AgentSpec | ResolvedSpec | None,
    server_client: httpx.AsyncClient | None,
    *,
    session_id: str | None = None,
    offer: bool = True,
    preference: bool | Literal["refresh"] | None = "refresh",
) -> tuple[list[str], str | None]:
    """
    Disable native memory for managed-memory sessions or an unknown preference.

    The same rule as :func:`_claude_auto_memory_env`. Codex's memory is off unless
    the user enabled it, so the override changes nothing for most launches.
    Only managed-memory users who have not opted out receive an import offer.

    :param agent_spec: The session's agent spec, or ``None``.
    :param server_client: The runner's client for the Omnigent server.
    :param session_id: Source session for a launch-time preference refresh.
    :param offer: Whether this launch may make the import offer; ``False`` for a
        child session, whose reply goes to its parent rather than the user.
    :param preference: The refreshed opt-out choice, or ``"refresh"`` to read it.
    :returns: The launch's extra config overrides and the one-time import offer,
        e.g. ``(["features.memories=false"], None)``; ``([], None)`` without
        Omnigent memory.
    """
    opted_out = (
        await _session_memory_opted_out(agent_spec, server_client, session_id)
        if preference == "refresh"
        else preference
    )
    if opted_out is None:
        return [_CODEX_OWN_MEMORY_OFF_OVERRIDE], None
    if opted_out:
        return [], None
    if not await _session_has_omnigent_memory(
        _memory_skill_spec(agent_spec, opted_out), server_client
    ):
        return [], None
    from omnigent.inner.codex_executor import _codex_home_config_source_from_env

    note = await codex_memory_import_note(_codex_home_config_source_from_env()) if offer else None
    return [_CODEX_OWN_MEMORY_OFF_OVERRIDE], note


def _cursor_native_model_from_spec(agent_spec: AgentSpec | ResolvedSpec | None) -> str | None:
    """
    Read the cursor-agent model id to launch the native TUI with, from a spec.

    Reads the canonical ``spec.executor.model`` field (the same field the
    in-process cursor SDK harness consumes via ``_resolve_spec_model``). A
    gateway-routed id (``databricks-*``) is not a valid ``cursor-agent`` model
    id, so it is dropped (with a warning) — the caller then omits ``--model`` and
    ``cursor-agent`` keeps its configured default rather than erroring on launch.

    :param agent_spec: Agent spec object, or a resolved wrapper carrying a
        ``spec`` attribute. ``None`` means no spec was available.
    :returns: A cursor-agent model id, e.g. ``"sonnet-4-thinking"``, or ``None``
        when the spec declares no usable cursor model.
    """
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    if spec is None:
        return None
    model = spec.executor.model
    if not isinstance(model, str) or not model:
        return None
    if model.startswith(("databricks-", "databricks/")):
        _logger.warning(
            "cursor-native: pinned model %r is not a cursor-agent model id; "
            "launching cursor-agent on its configured default instead.",
            model,
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    return model


def _pi_native_model_from_spec(agent_spec: AgentSpec | ResolvedSpec | None) -> str | None:
    """
    Read the Pi model id to launch the native TUI with, from a spec.

    Reads the canonical ``spec.executor.model`` field (the same field the
    in-process harnesses and cursor-native consume). Unlike cursor-native,
    a gateway-routed id (``databricks-*``) IS usable here: the runner-owned
    Pi process routes through the Databricks Unity Gateway, whose ``models.json``
    selects the model by its gateway id (see
    :func:`omnigent.harnesses.pi_native.credentials.resolve_pi_native_provider`). The
    resolved model is threaded into ``resolve_pi_native_provider(model=...)``
    so the generated ``models.json`` (and the appended ``--model``) selects
    it.

    :param agent_spec: Agent spec object, or a resolved wrapper carrying a
        ``spec`` attribute. ``None`` means no spec was available.
    :returns: A model id, e.g. ``"databricks-claude-opus-4-7"``, or ``None``
        when the spec declares no model (Pi then uses the provider default).
    """
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    if spec is None:
        return None
    model = spec.executor.model
    return model if isinstance(model, str) and model else None


def _cursor_native_resume_args(chat_id: str | None, existing_args: list[str]) -> list[str]:
    """Return ``["--resume", chat_id]`` for a cursor-native cold resume, or ``[]``.

    The forwarder persists the cursor chat id as ``external_session_id`` after
    it first discovers the chat store. On a cold resume (terminal has exited)
    this id is injected here so cursor-agent reloads the prior conversation.
    cursor-agent reuses the same chat id/store across ``--resume`` (verified
    empirically), so the persisted id stays valid for the life of the session.

    Re-validates the chat id (callers should already have, but this stays
    self-defensive so a malformed id can never reach the argv directly).

    :param chat_id: The cursor chat id stored as ``external_session_id``, or
        ``None`` for a brand-new session where the forwarder hasn't run yet.
    :param existing_args: Already-built cursor-agent args; ``--resume`` is
        skipped when the user already passed one (``--resume X`` or the joined
        ``--resume=X`` form) via passthrough launch args.
    :returns: ``["--resume", chat_id]`` or ``[]``.
    """
    from omnigent.harnesses.cursor_native.main import is_valid_cursor_chat_id

    if chat_id is None or not is_valid_cursor_chat_id(chat_id):
        return []
    if any(arg == "--resume" or arg.startswith("--resume=") for arg in existing_args):
        return []
    return ["--resume", chat_id]


def _cursor_message_item_text(content: object) -> str:
    """Join the text of a session message item's content blocks.

    :param content: A message item's ``content`` — a plain string or a list of
        ``{"type": "input_text"|"output_text"|"text", "text": ...}`` blocks.
    :returns: The concatenated block text (stripped), or ``""``.
    """
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") in ("input_text", "output_text", "text"):
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts).strip()


#: Transcript role labels for the fork preamble. cursor's TUI can't reconstruct
#: native user/assistant bubbles (its conversation is server-backed), so the
#: replayed history reads as close to that as a single text block allows:
#: capitalized speaker labels, blank-line-separated turns.
_CURSOR_FORK_ROLE_LABELS = {"user": "You", "assistant": "Assistant"}


def _devin_has_replayable_history(items: list[_JsonObject]) -> bool:
    """Whether *items* hold a finished exchange worth replaying to Devin.

    A launch with no Devin session to reattach to covers two very different
    cases: a brand-new session, whose items may already include the prompt being
    dispatched (replaying that would prepend the message to itself), and a session
    with real history and no resumable id — an ACP-era row, say. An assistant turn
    is what separates them.

    :param items: Committed Omnigent items, chronological.
    :returns: ``True`` when at least one assistant message carries text.
    """
    return any(
        item.get("type") == "message"
        and item.get("role") == "assistant"
        and _cursor_message_item_text(item.get("content"))
        for item in items
    )


def _cursor_fork_history_preamble(items: list[_JsonObject]) -> str:
    """Render copied fork items as a readable conversation transcript.

    cursor's conversation is server-backed, so a fork can't seed a local store
    for ``--resume`` to load; instead the prior turns are replayed as a text
    prefix on the fork's first message (text-prefix replay). Only user/assistant
    message text is replayed — cursor's TUI has no surface to import tool-call
    history or reconstruct native bubbles, so this formats the turns as a clean
    speaker-labelled transcript (the closest single-block analog), mirroring the
    antigravity executor's documented text-prefix fallback. The human framing +
    strip sentinel are added by
    :func:`omnigent.harnesses.cursor_native.bridge.wrap_fork_preamble`.

    :param items: Committed Omnigent items (``GET /v1/sessions/{id}/items``),
        chronological.
    :returns: A blank-line-separated transcript like ``"You: …\\n\\nAssistant:
        …"``, or ``""`` when no replayable user/assistant text exists.
    """
    turns: list[str] = []
    for item in items:
        if item.get("type") != "message":
            continue
        role = item.get("role")
        if role not in _CURSOR_FORK_ROLE_LABELS:
            continue
        text = _cursor_message_item_text(item.get("content"))
        if text:
            turns.append(f"{_CURSOR_FORK_ROLE_LABELS[role]}: {text}")
    return "\n\n".join(turns)


def _agent_os_env_from_spec(
    agent_spec: AgentSpec | ResolvedSpec | None,
) -> OSEnvSpec | None:
    """
    Read the agent's ``os_env`` from a resolved agent spec.

    The auto-created native terminals (codex/claude) must inherit the
    agent's ``os_env`` so its ``sandbox`` (e.g. ``type: none``),
    ``egress_rules`` and ``env_passthrough`` are honoured. Without this
    the terminal is built with a fresh ``OSEnvSpec`` carrying no sandbox,
    and ``launch_terminal`` falls back to ``_default_sandbox_for_platform``
    (``linux_bwrap`` / ``darwin_seatbelt``) — overriding the YAML config.
    Mirrors :func:`create_session_terminal`, which resolves the spec once
    and threads its ``os_env`` through as the inheritance parent.

    :param agent_spec: Agent spec object, or a resolved wrapper carrying a
        ``spec`` attribute. ``None`` means no spec was available.
    :returns: The agent's ``os_env`` spec, or ``None``.
    """
    spec = agent_spec.spec if isinstance(agent_spec, ResolvedSpec) else agent_spec
    if spec is None:
        return None
    return getattr(spec, "os_env", None)


def _is_runner_owned_codex_terminal(
    resource_registry: SessionResourceRegistry,
    resource: SessionResourceView,
) -> bool:
    """
    Return whether an existing ``codex/main`` terminal is the native TUI.

    A generic terminal launched with ``terminal=codex`` has the same public
    resource id but is not the runner-owned Codex TUI. The resource registry
    carries the private role marker that identifies terminals created by
    ``_auto_create_codex_terminal`` without leaking launch argv in public
    metadata.

    A runner-owned pane is still not reusable once its launch has failed and
    its app-server is gone: the pane cannot carry chat turns, so every send
    would fail fast on the saved startup error until the terminal is recreated.
    Reporting it as not owned makes the ensure close it and launch again,
    which also clears the saved error. A pane whose backend is alive (for
    example one still waiting on a sign-in prompt) stays reusable. The saved
    error is read from the bridge directory the session's last launch used.

    :param resource_registry: Runner resource registry that owns private
        terminal role markers.
    :param resource: Existing terminal resource view.
    :returns: ``True`` when the resource is marked as Codex native and can
        still carry chat turns.
    """
    from omnigent.harnesses.codex_native.bridge import read_bridge_startup_error

    if (
        resource_registry.terminal_resource_role(resource.session_id, resource.id)
        != CODEX_NATIVE_TERMINAL_ROLE
    ):
        return False
    app_server = _AUTO_CODEX_APP_SERVERS.get(resource.session_id)
    if app_server is not None:
        process = getattr(app_server, "proc", None)
        return process is None or process.returncode is None
    return read_bridge_startup_error(codex_native_bridge_dir(resource.session_id)) is None


def _is_runner_owned_antigravity_terminal(
    resource_registry: SessionResourceRegistry,
    resource: SessionResourceView,
) -> bool:
    """
    Return whether an existing ``antigravity/main`` terminal is the agy TUI.

    A generic terminal launched with ``terminal=antigravity`` (e.g. the CLI
    wrapper's own launch) has the same public resource id but is not the
    runner-owned agy TUI created by :func:`_auto_create_antigravity_terminal`.
    The resource registry carries the private role marker that distinguishes
    them. Mirrors :func:`_is_runner_owned_codex_terminal`.

    :param resource_registry: Runner resource registry that owns private
        terminal role markers.
    :param resource: Existing terminal resource view.
    :returns: ``True`` when the resource is marked as Antigravity native.
    """
    return (
        resource_registry.terminal_resource_role(resource.session_id, resource.id)
        == ANTIGRAVITY_NATIVE_TERMINAL_ROLE
    )


# @deprecated, remove in 0.22.0 with the two legacy-prompt helpers below:
# clients before 0.20.0 stored ``-p`` in the persisted launch args.
def _claude_legacy_launch_prompt(terminal_launch_args: list[str] | None) -> str | None:
    """
    Return the ``-p`` prompt older clients stored ahead of the launch flags.

    :param terminal_launch_args: Persisted pass-through args, e.g.
        ``["hello", "--permission-mode", "auto"]``.
    :returns: The leading positional, e.g. ``"hello"``, or ``None``.
    """
    return claude_legacy_launch_prompt(terminal_launch_args)


async def _claude_prompt_in_history(
    server_client: httpx.AsyncClient, session_id: str, prompt: str
) -> bool | None:
    """
    Report whether *prompt* is a user turn anywhere in the session's history.

    Pages oldest-first and stops at the first match. A consumed launch prompt is
    normally the session's first user turn, so it is usually found on the first
    page. Requests only ``type=message`` items, so runs of tool-call items are not
    paged through. Servers that predate the ``type`` parameter ignore it and return
    every item; the user-turn check still decides the match either way.

    :param server_client: Runner→server client.
    :param session_id: Session id, e.g. ``"conv_abc123"``.
    :param prompt: Exact user-turn text to find, e.g. ``"hello"``.
    :returns: ``True`` / ``False``, or ``None`` when history is unreadable.
    """
    from omnigent.runner.turn_routing import _user_message_texts

    path = f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/items"
    params: dict[str, str | int] = {"limit": 1000, "order": "asc", "type": "message"}
    while True:
        try:
            response = await server_client.get(path, params=params, timeout=30.0)
            response.raise_for_status()
            page = response.json()
        except (httpx.HTTPError, ValueError):
            return None
        if not isinstance(page, dict):
            return None
        if prompt in _user_message_texts(page.get("data")):
            return True
        if not page.get("has_more"):
            return False
        last_id = page.get("last_id")
        if not isinstance(last_id, str) or last_id == params.get("after"):
            return None
        params["after"] = last_id


async def _claude_legacy_prompt_consumed(
    *,
    server_client: httpx.AsyncClient | None,
    session_id: str,
    terminal_launch_args: list[str] | None,
    has_prior_history: bool,
) -> bool:
    """
    Report whether a stored legacy launch prompt already ran on the session.

    Older clients stored ``-p`` in the launch args both on create and on an
    explicit resume, so a prompt recorded as a user turn anywhere in history
    is a replay. When history is unreadable, a session with prior history is
    treated as having consumed it: an unrun resume prompt is dropped rather
    than risk replaying an old one.

    :param server_client: Runner→server client, or ``None`` when offline.
    :param session_id: Session id, e.g. ``"conv_abc123"``.
    :param terminal_launch_args: Persisted pass-through args.
    :param has_prior_history: Whether the session resumes or carries history.
    :returns: ``True`` when the leading prompt must be omitted.
    """
    prompt = _claude_legacy_launch_prompt(terminal_launch_args)
    if prompt is None:
        return False
    if server_client is not None:
        already_ran = await _claude_prompt_in_history(server_client, session_id, prompt)
        if already_ran is not None:
            return already_ran
    return has_prior_history


def _without_claude_session_id_arg(args: list[str]) -> list[str]:
    """Drop a pass-through ``--session-id`` that a cold ``--resume`` would conflict with.

    Claude exits with code 1 when ``--session-id`` accompanies ``--resume``
    without ``--fork-session``; the id only named the session's first launch.

    :param args: Pass-through Claude args, e.g. ``["--session-id", "<uuid>", "--verbose"]``.
    :returns: *args* without ``--session-id <value>`` / ``--session-id=<value>``,
        unchanged when ``--fork-session`` is present.
    """
    if "--fork-session" in args:
        return args
    return without_claude_session_id_arg(args)


def _build_claude_native_base_args(
    *,
    reasoning_effort: str | None,
    model_override: str | None,
    terminal_launch_args: list[str] | None,
    resume_external_session_id: str | None = None,
    skip_initial_prompt: bool = False,
) -> tuple[str, ...]:
    """
    Assemble the base ``claude`` CLI args for a native-terminal launch.

    These are the args before :func:`augment_claude_args` layers on the
    bridge / MCP / hook / Omnigent wiring. The order is: ``--resume`` for a
    cold resume, then persisted reasoning effort (omitted when the
    pass-through args carry their own ``--effort``), then the user's
    pass-through ``terminal_launch_args``, then a ``--model`` derived
    from ``model_override`` — appended only when the user did not
    already pass an explicit ``--model``. That precedence (explicit
    ``--model`` in pass-through args wins over ``model_override``)
    mirrors the CLI's ``_merge_default_model_arg``, moved runner-side.
    The ``--resume``-first ordering mirrors the CLI's
    ``(*cold_resume_args, *claude_args)``. See
    designs/NATIVE_RUNNER_SERVER_LAUNCH.md.

    :param reasoning_effort: Persisted per-session effort, e.g.
        ``"high"``. Added as ``--effort <value>`` only when it is one
        of Claude's supported efforts and the pass-through args carry no
        ``--effort`` of their own (Claude would use that one anyway);
        otherwise ignored. ``None`` adds nothing (Claude uses its own
        ``~/.claude/settings.json`` default).
    :param model_override: Per-session model override, e.g.
        ``"claude-opus-4-7"``. Appended as ``--model <value>`` unless
        the pass-through args already contain a ``--model`` flag.
        ``None`` adds nothing.
    :param terminal_launch_args: The user's pass-through CLI args,
        e.g. ``["--dangerously-skip-permissions"]``. ``None`` or an
        empty list contributes nothing. A legacy leading positional
        prompt is omitted when ``skip_initial_prompt`` is set. Codex
        approval and sandbox selectors before any ``--`` are dropped:
        Claude exits on them.
    :param resume_external_session_id: Claude-native session id to
        resume, e.g. ``"02857840-6362-408f-b41f-309e396ed7c6"``.
        Prepended as ``--resume <value>`` so Claude reopens the prior
        transcript. A forked clone passes the uuid it assigned to its
        OWN cloned transcript here (see
        :func:`omnigent.harnesses.claude_native.main._clone_claude_transcript`), so
        the same plain ``--resume`` path serves both cold resume and
        fork resume. ``None`` (a fresh launch, or no local transcript
        could be synthesized) adds nothing.
    :param skip_initial_prompt: Omit a legacy leading prompt that the
        session already ran (see :func:`_claude_legacy_prompt_consumed`).
    :returns: The assembled base args, e.g.
        ``("--resume", "<sid>", "--effort", "high")``.
    """
    from omnigent.harnesses.claude_native.caller_settings import _CLAUDE_REQUIRED_VALUE_FLAGS
    from omnigent.util.reasoning_effort import CLAUDE_EFFORTS

    args: list[str] = []
    if resume_external_session_id:
        args.extend(("--resume", resume_external_session_id))
    passed_effort = any(
        arg == "--effort" or arg.startswith("--effort=") for arg in terminal_launch_args or ()
    )
    if reasoning_effort is not None and reasoning_effort in CLAUDE_EFFORTS and not passed_effort:
        args.extend(("--effort", reasoning_effort))
    if terminal_launch_args:
        skip_leading_prompt = (
            skip_initial_prompt and _claude_legacy_launch_prompt(terminal_launch_args) is not None
        )
        passthrough = terminal_launch_args[1:] if skip_leading_prompt else terminal_launch_args
        if resume_external_session_id:
            passthrough = _without_claude_session_id_arg(passthrough)
        claude_options = without_codex_permission_args(
            passthrough,
            required_value_options=_CLAUDE_REQUIRED_VALUE_FLAGS | {"--settings"},
            stop_at_separator=True,
        )
        if len(claude_options) < len(passthrough):
            _logger.warning(
                "Dropped %d Codex permission launch args that claude does not accept",
                len(passthrough) - len(claude_options),
            )
        args.extend(claude_options)
    # model_override is a default: it applies only when the user did
    # not pass their own ``--model`` (in either the long ``--model X``
    # or the joined ``--model=X`` form).
    if model_override and not any(arg == "--model" or arg.startswith("--model=") for arg in args):
        args.extend(("--model", model_override))
    return tuple(args)


def _claude_terminal_env_unset(
    claude_config: ClaudeNativeUcodeConfig | None,
) -> list[str]:
    """
    Env vars to strip from a native Claude terminal child.

    Always drops ``DATABRICKS_CONFIG_PROFILE`` so the terminal's MCP
    servers don't inherit the runner's ambient Databricks profile and
    resolve auth against the wrong workspace.

    Always drops ``CLAUDECODE`` because Claude Code rejects any child launch
    carrying that nested-session marker, regardless of its auth mode. Also
    drops ambient credentials that conflict with the selected authentication.

    :param claude_config: The resolved native launch config, or ``None``
        (Claude's own login) — which still strips the nested-session marker.
    :returns: The env var names to unset.
    """
    from omnigent.harnesses.claude_native.main import native_claude_auth_env_unset

    return [
        "DATABRICKS_CONFIG_PROFILE",
        "CLAUDECODE",
        *native_claude_auth_env_unset(claude_config),
    ]


def _claude_terminal_launch_cwd(
    spec: TerminalEnvSpec,
    parent_os_env: OSEnvSpec | None,
    sandbox_policy: SandboxPolicy | None = None,
) -> Path:
    """
    Return the directory the native Claude terminal pane starts in.

    Resolves the spec's os_env the same way terminal creation does for this
    launch, which passes no cwd or sandbox override and does not fork, then
    applies an ``env -C``/``--chdir`` wrapper the way ``chdir(2)`` does.

    :param spec: The Claude terminal launch spec.
    :param parent_os_env: The agent's os_env the terminal inherits from, or
        ``None``.
    :param sandbox_policy: The pane's active sandbox policy, or ``None``.
    :returns: The resolved Claude cwd, e.g. ``Path("/home/user/repo")``.
    :raises OmnigentError: If an ``env --chdir`` target is not an existing
        directory the runner can enter; the real ``env`` would refuse to
        launch, and seeding must not create it.
    """
    effective = build_terminal_os_env_spec(spec, parent_os_env_spec=parent_os_env)
    cwd = Path(effective.cwd or os.getcwd()).resolve()
    chdir = env_wrapper_chdir(
        spec.command or "",
        list(spec.args),
        _claude_terminal_pre_wrapper_env(spec, sandbox_policy),
    )
    if chdir is None:
        return cwd
    target = (cwd / chdir).resolve()
    # ``env`` refuses an empty, missing, or unsearchable target, so the launch would fail.
    if not chdir or not target.is_dir() or not os.access(target, os.X_OK):
        raise OmnigentError(
            "The Claude terminal's env --chdir directory does not exist or cannot be entered.",
            code=ErrorCode.WORKSPACE_MISSING,
        )
    return target


def _pin_sandboxed_claude_transcript_root(
    bridge_dir: Path,
    spec: TerminalEnvSpec,
    parent_os_env: OSEnvSpec | None,
    launch_cwd: Path,
    launch_env: Mapping[str, str],
    launch_env_resolved: bool,
    sandbox_policy: SandboxPolicy | None,
) -> Path:
    """
    Pin the project folder a sandboxed Claude launch keeps its transcripts in.

    :param bridge_dir: The session's bridge directory.
    :param spec: The Claude terminal launch spec.
    :param parent_os_env: The agent's os_env the terminal inherits from.
    :param launch_cwd: Claude's resolved launch cwd.
    :param launch_env: Claude's resolved launch environment.
    :param launch_env_resolved: Whether the launch command was fully modeled.
    :param sandbox_policy: The pane's active sandbox policy, whose masks a symlinked
        transcript folder may not reach.
    :returns: The project folder pinned for this launch and its resume lookup.
    :raises OmnigentError: When the wrapper hides Claude's cwd or config dir, or
        the sandbox may write the records that hold each session's folder.
    """
    from omnigent.harnesses.claude_native.bridge import (
        set_sandboxed_transcript_root,
        transcript_root_records_writable,
    )
    from omnigent.inner.sandbox import _resolve_grant_root

    if not launch_env_resolved:
        # An unmodeled wrapper may change Claude's cwd or config dir out of sight.
        raise OmnigentError(
            "Cannot resolve this sandboxed Claude terminal's launch command to Claude. "
            "Use a command that resolves to claude, or use the default launch.",
            code=ErrorCode.INVALID_INPUT,
        )
    effective = build_terminal_os_env_spec(spec, parent_os_env_spec=parent_os_env)
    terminal_cwd = Path(effective.cwd or os.getcwd()).resolve()
    sandbox = effective.sandbox
    # The cwd is read-only unless a write grant names it, as ``"."`` does.
    directory_grants = [
        _resolve_grant_root(terminal_cwd, grant.path)
        for grant in (sandbox.write_path_specs if sandbox is not None else ())
    ]
    grants = [
        *directory_grants,
        *(
            _resolve_grant_root(terminal_cwd, path)
            for path in ((sandbox.write_files or []) if sandbox is not None else ())
        ),
    ]
    if transcript_root_records_writable(bridge_dir, grants):
        raise OmnigentError(
            "A sandboxed Claude terminal's write grants must not include the host's "
            "Claude bridge folder.",
            code=ErrorCode.INVALID_INPUT,
        )
    # Its transcripts, and its sub-agents', live in the project folder its launch
    # cwd and config dir select.
    project_dir = _claude_launch_project_dir(launch_cwd, launch_env)
    # Exact-file grants authorize no folder beneath them, so only directory grants count.
    masked_roots = (sandbox_policy.mask_paths or []) if sandbox_policy is not None else []
    try:
        set_sandboxed_transcript_root(
            bridge_dir,
            project_dir,
            write_roots=directory_grants,
            masked_roots=masked_roots,
            allow_hidden=(sandbox_policy.cwd_allow_hidden or [])
            if sandbox_policy is not None
            else [],
        )
    except RuntimeError as refusal:
        raise OmnigentError(str(refusal), code=ErrorCode.INVALID_INPUT) from refusal
    return project_dir


def _claude_launch_project_dir(cwd: Path, env: Mapping[str, str]) -> Path:
    """
    Return the folder a Claude launched in *cwd* with *env* keeps its transcripts in.

    :param cwd: Claude's resolved launch cwd, e.g. ``Path("/home/user/repo/sub")``.
    :param env: Claude's launch environment, e.g. ``{"HOME": "/home/user"}``.
    :returns: ``<config dir>/projects/<sanitized cwd>``, where the config dir is
        ``CLAUDE_CONFIG_DIR`` (relative to *cwd*) or ``$HOME/.claude``.
    """
    import re
    import unicodedata

    from omnigent.claude_paths import (
        claude_account_home_dir,
        claude_joined_path,
        claude_project_folder_name,
    )

    config_dir = env.get("CLAUDE_CONFIG_DIR")
    project_name = env.get("CLAUDE_CODE_PROJECT_DIR_NAME") if config_dir else None
    if project_name is not None:
        # Claude also excludes Windows device names from this portable folder name.
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_name) or re.fullmatch(
            r"con|prn|aux|nul|com[0-9]|lpt[0-9]", project_name, re.IGNORECASE
        ):
            raise OmnigentError(
                "Invalid CLAUDE_CODE_PROJECT_DIR_NAME: use 1-64 ASCII letters, digits, "
                "underscores or hyphens, excluding Windows device names.",
                code=ErrorCode.INVALID_INPUT,
            )
    if config_dir is None:
        config_dir = os.path.join(env.get("HOME") or str(claude_account_home_dir()), ".claude")
    projects = claude_joined_path(cwd, unicodedata.normalize("NFC", config_dir), "projects")
    return projects / (
        project_name if project_name is not None else claude_project_folder_name(str(cwd))
    )


def _claude_terminal_sandbox_policy(
    spec: TerminalEnvSpec, parent_os_env: OSEnvSpec | None
) -> SandboxPolicy | None:
    """
    Return the sandbox policy the native Claude terminal pane runs under.

    Resolves it from the spec as terminal creation does, so the environment derived
    from the pane filters inherited variables the same way the pane does.

    :param spec: The Claude terminal launch spec.
    :param parent_os_env: The agent's os_env the terminal inherits from, or ``None``.
    :returns: The active policy, or ``None`` when the pane is not sandboxed.
    """
    from omnigent.inner.sandbox import resolve_sandbox

    effective = build_terminal_os_env_spec(spec, parent_os_env_spec=parent_os_env)
    if effective.sandbox is None or effective.sandbox.type == "none":
        return None
    policy = resolve_sandbox(effective, Path(effective.cwd or os.getcwd()).resolve())
    return policy if policy.active else None


def _claude_terminal_pre_wrapper_env(
    spec: TerminalEnvSpec, sandbox_policy: SandboxPolicy | None = None
) -> dict[str, str]:
    """
    Return the environment a Claude launch command starts with.

    The pane environment the terminal builds (runner environment when
    inherited, the spec's overrides and removals, runner-auth secrets removed,
    and a UTF-8 locale default) before an ``env`` wrapper applies its own
    changes; ``env -S`` expands ``${NAME}`` from it.

    :param spec: The Claude terminal launch spec.
    :param sandbox_policy: The pane's active sandbox policy, whose allowlist filters
        inherited variables, or ``None`` when the pane is not sandboxed.
    :returns: The pre-wrapper environment, e.g. ``{"HOME": "/home/user"}``.
    """
    return terminal_pane_environment(
        inherit_env=spec.inherit_env,
        env=spec.env,
        env_unset=spec.env_unset,
        sandbox_policy=sandbox_policy,
    )


def _claude_terminal_launch_env(
    spec: TerminalEnvSpec, *, require_resolved: bool = False
) -> dict[str, str]:
    """
    Return the environment the native Claude terminal process starts with.

    See :func:`_resolve_claude_terminal_launch_env`.

    :param spec: The Claude terminal launch spec.
    :param require_resolved: Refuse unmodeled wrappers for strict MCP discovery.
    :returns: The effective environment.
    """
    return _resolve_claude_terminal_launch_env(spec, require_resolved=require_resolved)[0]


def _resolve_claude_terminal_launch_env(
    spec: TerminalEnvSpec,
    *,
    require_resolved: bool = False,
    sandbox_policy: SandboxPolicy | None = None,
) -> tuple[dict[str, str], bool]:
    """
    Return the environment the native Claude terminal process starts with.

    Mirrors the pane launch: the runner environment (when inherited), the
    spec's overrides and removals, then the options and assignments of an
    ``env`` wrapper command. Trust seeding uses it so the runner writes the
    global config file this Claude process will read.

    :param spec: The Claude terminal launch spec, e.g. one with
        ``command="env"`` and ``args=["CLAUDE_CONFIG_DIR=/srv/claude", "claude"]``.
    :param require_resolved: Refuse unmodeled wrappers for strict MCP discovery.
    :param sandbox_policy: The pane's active sandbox policy, or ``None``.
    :returns: The effective environment, e.g.
        ``{"HOME": "/home/user", "CLAUDE_CONFIG_DIR": "/srv/claude"}``, and
        ``True`` only when the command is Claude or a modeled ``env`` wrapper of it.
    """
    env = _claude_terminal_pre_wrapper_env(spec, sandbox_policy)
    wrapper = env_wrapper_environment(spec.command or "", list(spec.args), env)
    if wrapper is None and Path(spec.command or "").name == "env":
        if require_resolved:
            from omnigent.config import global_config_path
            from omnigent.mcp_disabled_servers import McpStrictModeError

            raise McpStrictModeError(
                "claude-native",
                global_config_path(),
                "unresolved env wrapper",
                problem=(
                    "the configured env wrapper cannot be resolved for strict MCP discovery; "
                    "use a supported env wrapper or launch Claude directly"
                ),
            )
        _logger.info(
            "Claude terminal env wrapper form is not modeled; trust seeding uses the "
            "pre-wrapper environment"
        )
    if wrapper is not None:
        if not wrapper.inherit:
            env = {}
        for key in wrapper.unset:
            env.pop(key, None)
        env.update(wrapper.variables)
    # Only Claude itself, directly or as the target of a modeled env wrapper,
    # is positively resolved; other wrappers may change the environment.
    target = (
        env_wrapper_command(
            spec.command or "",
            list(spec.args),
            _claude_terminal_pre_wrapper_env(spec, sandbox_policy),
        )
        if wrapper is not None
        else (spec.command or "", [])
    )
    return env, target is not None and Path(target[0]).name == "claude"


def _publish_terminal_pending(
    publish_event: Callable[[str, _JsonObject], None],
    session_id: str,
    pending: bool,
) -> None:
    """
    Publish a terminal spin-up status event onto the session stream.

    Emitted by the auto-create path so the web UI can show a spinner on
    the Terminal pill while the runner boots a terminal-first session's
    terminal, and clear it once the terminal lands or auto-create
    fails. The Omnigent relay caches the latest value and republishes it, and
    seeds the ``terminal_pending`` snapshot field, so a client that
    connects mid-spin-up still sees the spinner. ``pending=False`` is
    what distinguishes "still starting up" from "no terminal" (killed /
    never created): once cleared, the client relies purely on whether a
    terminal resource exists.

    :param publish_event: The runner's per-session SSE emitter,
        ``(session_id, event_dict) -> None``.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param pending: ``True`` when a terminal is being created (show the
        spinner); ``False`` to clear it (terminal landed, or
        auto-create raised).
    """
    publish_event(
        session_id,
        {"type": "session.terminal_pending", "pending": pending},
    )


def _measured_prefix_bytes(transcript_path: Path, transcript_root: Path | None) -> int | None:
    """
    Measure a just-written resume transcript so the forwarder can skip exactly it.

    Taken before Claude launches, while the file holds only the synthesized
    prefix. ``None`` on any read failure, which leaves the forwarder on its
    live end-offset fallback.

    :param transcript_path: Resume transcript this launch wrote, e.g.
        ``Path("~/.claude/projects/-Users-me-repo/<sid>.jsonl")``.
    :param transcript_root: A sandboxed session's pinned transcript root, or ``None``.
    :returns: File size in bytes, or ``None`` when it cannot be measured.
    """
    from omnigent.harnesses.claude_native.bridge import stat_transcript

    try:
        return stat_transcript(transcript_path, transcript_root).st_size
    except OSError:
        _logger.warning(
            "Could not measure synthesized Claude resume transcript; "
            "forwarder will seed from the live transcript end; transcript=%s",
            transcript_path,
            exc_info=True,
            extra={"session_id": runner_primary_session_id()},
        )
        return None


_ERRNO_CHAIN_MAX_DEPTH = 3


def _os_error_with_errno(exc: BaseException) -> OSError | None:
    """
    Find an ``OSError`` with a known errno in ``exc`` or its short cause chain.

    Walks ``__cause__``/``__context__`` a few links so a wrapping exception
    (e.g. a ``RuntimeError`` raised from a disk-full ``OSError``) still
    surfaces the errno.

    :param exc: Exception raised by the native terminal creation path.
    :returns: The first ``OSError`` with a non-``None`` ``errno``, or
        ``None`` if the chain has none.
    """
    current: BaseException | None = exc
    for _ in range(_ERRNO_CHAIN_MAX_DEPTH):
        if current is None:
            return None
        if isinstance(current, OSError) and current.errno is not None:
            return current
        current = current.__cause__ or current.__context__
    return None


def _native_terminal_start_failure_cause(exc: BaseException) -> str:
    """
    Summarize a native terminal start exception using only structured facts.

    Never includes free-form exception text (which can carry launch paths or
    other sensitive detail) — only the exception type, an OS errno name
    (walking a short cause chain), an ``OmnigentError`` code, or the direct
    cause's type name.

    :param exc: Exception raised by the native terminal creation path,
        e.g. ``OSError(28, "No space left on device")``.
    :returns: e.g. ``"OSError errno 28 ENOSPC"`` or
        ``"RuntimeError (cause ReadTimeout)"``.
    """
    class_name = type(exc).__name__
    os_error = _os_error_with_errno(exc)
    if os_error is not None:
        assert os_error.errno is not None
        errno_name = errno.errorcode.get(os_error.errno)
        detail = f"errno {os_error.errno}"
        if errno_name:
            detail = f"{detail} {errno_name}"
        return f"{class_name} {detail}"
    if isinstance(exc, OmnigentError):
        if exc.__cause__ is not None:
            return f"{class_name} code {exc.code} (cause {type(exc.__cause__).__name__})"
        return f"{class_name} code {exc.code}"
    if exc.__cause__ is not None:
        return f"{class_name} (cause {type(exc.__cause__).__name__})"
    return class_name


# The server keeps this many characters of a start error in the session's error label.
_PERSISTED_ERROR_MESSAGE_MAX_LEN = 256
_ERROR_ID_SUFFIX_LEN = len(f" Error ID: err_{'0' * 32}.")


def _allowed_models_text(allowed_models: Sequence[str], budget: int) -> str:
    """
    List as many quoted allowed models as fit in ``budget`` characters, and at least one.

    :param allowed_models: Ordered model IDs, e.g. ``("model-a", "model-b")``.
    :param budget: Characters available for the list, e.g. ``100``.
    :returns: e.g. ``"'model-a', and 1 more"``, or ``"none"`` for an empty list.
    """
    quoted = [repr(model) for model in allowed_models]
    for count in range(len(quoted), 0, -1):
        hidden = len(quoted) - count
        text = ", ".join(quoted[:count]) + (f", and {hidden} more" if hidden else "")
        if count == 1 or len(text) <= budget:
            return text
    return "none"


def _native_terminal_configuration_message(exc: BaseException) -> str | None:
    """
    Return the client-safe remedy for a start failure only the user can fix.

    :param exc: Exception raised by the native terminal creation path.
    :returns: The message to show verbatim, or ``None`` for other failures.
    """
    if isinstance(exc, ModelNotAllowedError):
        budget = _PERSISTED_ERROR_MESSAGE_MAX_LEN - _ERROR_ID_SUFFIX_LEN
        prefix = f"{exc.message}. Allowed models: "
        message = f"{prefix}{_allowed_models_text(exc.allowed_models, budget - len(prefix) - 1)}."
        # The label keeps a message's start, so an oversized one gives up its start instead.
        return message if len(message) <= budget else "…" + message[1 - budget :]
    if isinstance(exc, OmnigentError) and exc.code == ErrorCode.HARNESS_NOT_CONFIGURED:
        return exc.message
    # Local: importing the bridge here would add it to the runner's startup imports.
    from omnigent.harnesses.claude_native.bridge import ProjectMcpConsentError  # noqa: FlagLocalImports

    if isinstance(exc, ProjectMcpConsentError):
        # Names the file to fix; a repository config, not a runner fault.
        budget = _PERSISTED_ERROR_MESSAGE_MAX_LEN - _ERROR_ID_SUFFIX_LEN
        message = str(exc)
        return message if len(message) <= budget else message[: budget - 1] + "…"
    return None


def _is_rate_limited(exc: BaseException) -> TypeGuard[OmnigentError]:
    """Whether *exc* is a rate limit that outlasted its wait, which a later retry clears."""
    return isinstance(exc, OmnigentError) and exc.code == ErrorCode.RATE_LIMITED


def _native_terminal_start_error_payload(
    exc: BaseException, runtime_name: str, *, session_id: str
) -> dict[str, str]:
    """
    Build the structured error payload for a native terminal start failure.

    :param exc: Exception raised by the native terminal creation path,
        e.g. ``ImportError("Native Codex requires the 'codex' CLI on PATH.")``.
    :param runtime_name: Human-readable runtime name, e.g. ``"Codex"``.
    :param session_id: Session whose terminal failed, which may be a runner's child.
    :returns: ``{"code": ..., "message": ...}`` payload for SSE and
        JSON error responses. Known actionable configuration errors surface
        their safe message directly; other causes point to the runner log.
    """
    error_id = f"err_{uuid.uuid4().hex}"
    lifecycle_code = (
        exc.code
        if isinstance(exc, OmnigentError) and exc.code in _NATIVE_TERMINAL_LIFECYCLE_ERROR_CODES
        else None
    )
    configuration_message = _native_terminal_configuration_message(exc)
    os_error = _os_error_with_errno(exc)
    extra = debug_event(
        "native_terminal_start_failed",
        session_id=session_id,
        error_id=error_id,
        runtime=runtime_name,
        code=ErrorCode.HARNESS_NOT_CONFIGURED
        if configuration_message is not None
        else lifecycle_code or _NATIVE_TERMINAL_START_FAILED_CODE,
        exception_type=type(exc).__name__,
        exception_cause_type=type(exc.__cause__).__name__ if exc.__cause__ is not None else None,
        cause_code=exc.code if isinstance(exc, OmnigentError) else None,
        native_launch_os_errno=os_error.errno if os_error is not None else None,
        native_launch_os_errno_name=errno.errorcode.get(os_error.errno)
        if os_error is not None and os_error.errno is not None
        else None,
        native_launch_winerror=getattr(os_error, "winerror", None),
        native_launch_code_origin=exception_code_origin(exc, prefer_module_prefix="omnigent."),
        exception_context_type=type(exc.__context__).__name__
        if exc.__context__ is not None
        else None,
        # Expected lifecycle and configuration errors have no stack, so
        # preserve their category explicitly for the log sink.
        error_category=ErrorCategory.CONFIG.value
        if configuration_message is not None
        else (
            exc.category.value
            if isinstance(exc, OmnigentError) and lifecycle_code is not None
            else None
        ),
        error_impact=ErrorImpact.BLOCKING.value,
    )
    if configuration_message is not None:
        _logger.warning(
            "Native %s configuration needs attention; error_id=%s: %s",
            runtime_name,
            error_id,
            configuration_message,
            extra=extra,
        )
        payload = {
            "code": ErrorCode.HARNESS_NOT_CONFIGURED,
            "error_id": error_id,
            "message": f"{configuration_message} Error ID: {error_id}.",
        }
        # The CLI keys on this title to tell the exposure refusal from other
        # harness_not_configured failures on the same session. Kept local so the
        # antigravity launch module loads only on this startup-failure path.
        from omnigent.harnesses.antigravity_native.launch import (
            ARGV_TOKEN_REFUSAL_TITLE,
            ArgvTokenExposureRefused,
        )

        if isinstance(exc, ArgvTokenExposureRefused):
            payload["title"] = ARGV_TOKEN_REFUSAL_TITLE
        return payload
    if lifecycle_code is not None:
        # Expected session-lifecycle condition: a required session resource was
        # removed. Log it without a stack and surface a distinct code plus a
        # client-safe message so KPI/error attribution does not count it as a
        # terminal-startup defect.
        _logger.warning(
            "Native %s terminal skipped; session resource unavailable; error_id=%s: %s",
            runtime_name,
            error_id,
            exc,
            extra=extra,
        )
        if lifecycle_code == ErrorCode.WORKSPACE_MISSING:
            return {
                "code": ErrorCode.WORKSPACE_MISSING,
                "error_id": error_id,
                "message": (
                    "This session's workspace is no longer available. Restore the intended "
                    "workspace and restart the runner, or start a new session with an existing "
                    "workspace. Restarting alone does not restore the directory. "
                    f"Error ID: {error_id}."
                ),
            }
        if lifecycle_code == ErrorCode.SUB_AGENT_UNRESOLVED:
            return {
                "code": ErrorCode.SUB_AGENT_UNRESOLVED,
                "error_id": error_id,
                "message": f"{exc} Error ID: {error_id}.",
            }
        return {
            "code": ErrorCode.SESSION_AGENT_MISSING,
            "error_id": error_id,
            "message": f"{SESSION_AGENT_MISSING_MESSAGE} Error ID: {error_id}.",
        }
    if _is_rate_limited(exc):
        _logger.warning(
            "Native %s terminal start rate limited; error_id=%s: %s",
            runtime_name,
            error_id,
            exc,
            extra=extra,
        )
        return {
            "code": ErrorCode.RATE_LIMITED,
            "error_id": error_id,
            "message": (
                f"Native {runtime_name} terminal couldn't start: rate limited by the server. "
                f"Try again in a minute. Error ID: {error_id}."
            ),
        }
    _logger.warning(
        "Native %s terminal start failed; error_id=%s: %s",
        runtime_name,
        error_id,
        exc,
        exc_info=exc,
        extra=extra,
    )
    from omnigent.harnesses.claude_native.bridge import ClaudeNativeHookInterpreterMismatchError
    from omnigent.harnesses.pi_native.main import PiNativeCliOutdatedError
    from omnigent.terminals.registry import TerminalExitedDuringLaunch

    if isinstance(exc, TerminalExitedDuringLaunch):
        # The exit status and captured output ride on the exception for every
        # runtime. A failed diagnostic read must not hide the known
        # terminal-exit cause.
        output: str | None = None
        diagnosis = None
        with contextlib.suppress(Exception):
            from omnigent.inner.terminal import process_start_refused_recently
            from omnigent.runner.launch_failure import classify_terminal_failure

            output = _startup_terminal_output(exc.instance)
            diagnosis = classify_terminal_failure(
                command=exc.instance.command,
                exit_status=exc.instance.last_exit_status(),
                output=output,
                exit_signal=exc.instance.last_exit_signal(),
                process_start_refused=process_start_refused_recently(),
            )
        if diagnosis is not None:
            message = f"{diagnosis.title}: {diagnosis.cause}"
            if diagnosis.remediation:
                message = f"{message} {diagnosis.remediation}"
        else:
            message = _terminal_exit_summary(exc.instance, runtime_name, before_thread=False)
            if output:
                message += f"\n{runtime_name} startup terminal output:\n{output}"
    elif isinstance(exc, ClaudeNativeHookInterpreterMismatchError):
        message = (
            "Claude Code is Windows-native, but Omnigent is running under WSL. "
            "Install @anthropic-ai/claude-code from WSL so a WSL-native `claude` "
            "binary wins PATH resolution, then retry."
        )
    elif isinstance(exc, PiNativeCliOutdatedError):
        # The raise site composes a client-safe message (versions + upgrade
        # command), so it can be shown verbatim.
        message = str(exc)
    elif IS_WINDOWS:
        # Native terminals are tmux/PTY-based and disabled on Windows by design.
        # Give the client an actionable message instead of a log pointer.
        message = (
            f"Native {runtime_name} terminal (tmux/PTY) is not supported on "
            "Windows. Use an SDK-based harness (e.g. claude-sdk, cursor, "
            "copilot, or codex) for this agent, or run it on Linux/macOS."
        )
    else:
        log_reference = process_log_reference("runner")
        cause = _native_terminal_start_failure_cause(exc)
        message = (
            f"Native {runtime_name} terminal failed to start ({cause}); "
            f"see the runner log for details: {log_reference}"
        )
    return {
        "code": _NATIVE_TERMINAL_START_FAILED_CODE,
        "error_id": error_id,
        "message": f"{message} Error ID: {error_id}.",
    }


def _native_terminal_start_failure_context(exc: BaseException, error_id: str) -> FailureContext:
    """Carry the runner's structured cause when its local log is unavailable."""
    os_error = _os_error_with_errno(exc)
    return normalize_failure_context(
        {
            "failure_id": error_id,
            "failure_source": "native_terminal_start",
            "exception_type": type(exc).__name__,
            "exception_cause_type": type(exc.__cause__).__name__
            if exc.__cause__ is not None
            else None,
            "exception_context_type": type(exc.__context__).__name__
            if exc.__context__ is not None
            else None,
            "native_launch_os_errno": os_error.errno if os_error is not None else None,
            "native_launch_os_errno_name": errno.errorcode.get(os_error.errno)
            if os_error is not None and os_error.errno is not None
            else None,
            "native_launch_winerror": getattr(os_error, "winerror", None),
            "native_launch_code_origin": exception_code_origin(
                exc, prefer_module_prefix="omnigent."
            ),
        }
    )


def _publish_native_terminal_start_error(
    publish_event: Callable[[str, _JsonObject], None],
    session_id: str,
    runtime_name: str,
    exc: BaseException,
) -> dict[str, str]:
    """
    Publish live failure events for a native terminal start failure.

    The runner stays alive: the affected session receives
    ``session.status: failed`` with the structured cause, while resource
    panels and the relay keep working. The runner does not publish a
    bare ``response.error`` here because terminal auto-create happens
    outside a transcript turn; Omnigent writes and publishes the turn-scoped
    ``response.error`` only when it consumes a user message that cannot
    run because the terminal is failed.

    :param publish_event: The runner's per-session SSE emitter,
        ``(session_id, event_dict) -> None``.
    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param runtime_name: Human-readable runtime name, e.g. ``"Claude"``.
    :param exc: The startup exception whose text should be surfaced.
    :returns: The structured error payload that was published on the
        status event.
    """
    error = _native_terminal_start_error_payload(exc, runtime_name, session_id=session_id)
    publish_event(
        session_id,
        {
            "type": "session.status",
            "status": "failed",
            "error": error,
            "failure_context": _native_terminal_start_failure_context(exc, error["error_id"]),
        },
    )
    return error


def _native_terminal_start_error_response(
    exc: BaseException, runtime_name: str, *, session_id: str
) -> JSONResponse:
    """
    Return a structured JSON error for native terminal ensure failures.

    :param exc: Exception raised by terminal auto-create.
    :param runtime_name: Human-readable runtime name, e.g. ``"Codex"``.
    :param session_id: Session whose terminal ensure failed.
    :returns: HTTP 412 for configuration errors, the lifecycle status for a removed
        agent or workspace, 429 for a rate limit, else 500,
        with an ``error`` object carrying the real failure message.
    """
    status_code = 500
    if _native_terminal_configuration_message(exc) is not None:
        status_code = 412
    elif _is_rate_limited(exc) or (
        isinstance(exc, OmnigentError) and exc.code in _NATIVE_TERMINAL_LIFECYCLE_ERROR_CODES
    ):
        status_code = exc.http_status
    error = _native_terminal_start_error_payload(exc, runtime_name, session_id=session_id)
    body: dict[str, object] = dict(error)
    if isinstance(exc, RateLimitedError) and exc.retry_after_s is not None:
        # The server answers with the limit's own Retry-After.
        body["retry_after_s"] = exc.retry_after_s
    return JSONResponse(
        status_code=status_code,
        content={
            "error": body,
            "failure_context": _native_terminal_start_failure_context(exc, error["error_id"]),
        },
    )


def _codex_ensure_response_with_policy_notice(
    session_id: str, terminal_view: SessionResourceView
) -> JSONResponse:
    """
    Build the codex terminal-ensure 200 response with a one-shot notice.

    When the codex app-server degraded to "no policy enforcement"
    (fail-open — codex too old or trust failed), attach the reason as
    ``policy_hook_disabled_reason`` exactly once so Omnigent can post a single
    durable web-UI banner. The app-server's one-shot flag is cleared
    after the first surface, so repeated ensures (each user message
    re-probes) do not re-post the notice.

    Must be called while holding the per-session codex ensure lock
    (``_codex_terminal_ensure_locks[session_id]``): the read-and-clear of
    ``policy_notice_pending`` is only one-shot because that lock
    serializes concurrent ensures for the same session.

    :param session_id: Session/conversation identifier, e.g.
        ``"conv_abc123"``.
    :param terminal_view: The runner-owned codex terminal resource view
        to return.
    :returns: A 200 JSON response, optionally carrying
        ``policy_hook_disabled_reason``.
    """
    body = session_resource_view_to_dict(terminal_view)
    app_server = _AUTO_CODEX_APP_SERVERS.get(session_id)
    if (
        app_server is not None
        and app_server.policy_notice_pending
        and app_server.policy_hook_disabled_reason
    ):
        body["policy_hook_disabled_reason"] = app_server.policy_hook_disabled_reason
        app_server.policy_notice_pending = False
    return JSONResponse(status_code=200, content=body)


def _drop_disabled_framework_skill_links(bundle_dir: Path, codex_skills_dir: Path) -> None:
    """Remove a Codex home's links to framework skills the bundle no longer links.

    Codex skill population links ``CODEX_HOME/skills/<name>`` straight to the
    framework source and only ever adds links, so a skill turned off since the
    home's last launch would stay discoverable. Only a link that resolves to the
    framework's own source is removed; a user's skill of the same name stays.

    :param bundle_dir: Materialized agent-bundle root, already reconciled.
    :param codex_skills_dir: The per-bridge ``CODEX_HOME/skills`` directory.
    """
    from omnigent.spec.skill_sources import FRAMEWORK_SKILLS_DIR, framework_skill_names

    for name in framework_skill_names():
        if (bundle_dir / "skills" / name).exists():
            continue
        link = codex_skills_dir / name
        try:
            junction = link.is_junction()
            if not (link.is_symlink() or junction):
                continue
            if link.resolve() != (FRAMEWORK_SKILLS_DIR / name).resolve():
                continue
            if junction:
                os.rmdir(link)
            else:
                link.unlink()
        except OSError:
            _logger.debug(
                "Could not remove the disabled %s skill from the Codex home",
                name,
                exc_info=True,
                extra={"session_id": runner_primary_session_id()},
            )


def _ensure_orchestrator_skills_in_bundle(
    bundle_dir: Path,
    agent_spec: object,
    *,
    workflows_enabled: bool = False,
    session_triggers_enabled: bool = False,
    session_skills: frozenset[str] = frozenset(),
) -> None:
    """
    Link Omnigent's own skills into a bundle's ``skills/`` dir.

    Called before native bridge launches so ``--plugin-dir`` (claude) or
    ``CODEX_HOME/skills/`` (codex) picks the skills up. ``build-omnigent``
    is linked for every agent — every ``omnigent claude`` / ``omnigent
    codex`` user should be able to author new agents — and each framework
    skill, such as ``workflow`` or ``import-memory``, when its tool group is on
    (workflow skills also need the server flag). Existing user skills are left
    alone. Best-effort: a failure to link is logged but does not abort the
    terminal launch.

    :param bundle_dir: Materialized agent-bundle root, e.g.
        ``/tmp/omnigent-ap-chat-xyz/bundle``.
    :param agent_spec: The session's AgentSpec; decides the framework skills.
        The runner has already turned off the memory group when the server has
        no memory.
    :param workflows_enabled: Whether the server advertises workflow tools.
    :param session_skills: The skills the server offers this session, such as
        ``setup-project`` for a Factory project's Lead.
    """
    # Anchored on the package root, not a ``.parent`` count off this file:
    # moving this module deeper must not silently break the source path.
    onboarding_skills = _OMNIGENT_PACKAGE_DIR / "onboarding" / "agent" / "skills"
    sources = {"build-omnigent": onboarding_skills / "build-omnigent"}
    from omnigent.spec.skill_sources import (
        FRAMEWORK_SKILLS_DIR,
        SESSION_FRAMEWORK_SKILLS,
        SESSION_TRIGGER_FRAMEWORK_SKILLS,
        WORKFLOW_FRAMEWORK_SKILLS,
        framework_skill_names,
    )

    # Include disabled names so a reused bundle loses stale framework links.
    sources.update({name: FRAMEWORK_SKILLS_DIR / name for name in framework_skill_names()})
    enabled = {"build-omnigent"}
    spec = _unwrap_resolved_spec(agent_spec)
    if isinstance(spec, AgentSpec):
        # ``space`` follows the spec's tool group, which the runner turns off for a
        # server without spaces.
        enabled.update(framework_skill_names(spec))
    if not workflows_enabled:
        enabled.difference_update(WORKFLOW_FRAMEWORK_SKILLS)
    if not session_triggers_enabled:
        enabled.difference_update(SESSION_TRIGGER_FRAMEWORK_SKILLS)
    enabled.difference_update(SESSION_FRAMEWORK_SKILLS - session_skills)
    for name, source in sources.items():
        target_dir = bundle_dir / "skills" / name
        try:
            if name not in enabled:
                if target_dir.is_symlink() and target_dir.resolve() == source.resolve():
                    target_dir.unlink()
                continue
            if target_dir.exists():
                continue
            if not source.is_dir():
                _logger.debug(
                    "Orchestrator skill source %s is not a directory; skipping injection",
                    source,
                    extra={"session_id": runner_primary_session_id()},
                )
                continue
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            target_dir.symlink_to(source)
        except OSError:
            _logger.debug(
                "Could not update the %s skill in the agent bundle",
                name,
                exc_info=True,
                extra={"session_id": runner_primary_session_id()},
            )


#: Omnigent MCP tools an auto-harness Claude session must be able to call
#: without an interactive prompt: the two the cross-harness redirect names, the
#: one that delivers the sub-task, and the one that collects its result. The
#: native path passes no allowlist otherwise, so Claude Code's "don't ask mode"
#: denies them outright ("Permission to use mcp__omnigent__sys_read_inbox has
#: been denied"). Narrower than the SDK arm, which pre-approves every Omnigent
#: tool in ``auto`` / ``bypassPermissions``.
_ROUTED_SPAWN_ALLOWED_TOOLS: tuple[str, ...] = (
    "mcp__omnigent__sys_session_create",
    "mcp__omnigent__sys_agent_list",
    "mcp__omnigent__sys_session_send",
    "mcp__omnigent__sys_read_inbox",
)


def _routed_spawn_launch_args(
    auto_harness: bool, *, router_started: bool = True
) -> tuple[str | None, tuple[str, ...]]:
    """
    Resolve the routed-spawn additions to a Claude terminal's argv.

    :param auto_harness: ``True`` for a session whose spawns the router may
        move across harness families.
    :param router_started: ``False`` when the spawn router did not come up, so
        nothing would honour the note or need the pre-approvals. Instructing
        Claude to hand its spawns to a router that is not there would only
        make it argue with a hook that never answers.
    :returns: ``(append_system_prompt, allowed_tools)`` for
        :func:`augment_claude_args`. ``(None, ())`` leaves the argv exactly as
        a pinned session's, which is the point of the gate.
    """
    if not auto_harness or not router_started:
        return None, ()
    from omnigent.inner.hook_scripts.subagent_router import smart_routing_spawn_note

    return smart_routing_spawn_note("claude-native"), _ROUTED_SPAWN_ALLOWED_TOOLS


class _ClaudeResumeTranscriptArgs(TypedDict):
    """Arguments shared by the confined and legacy resume readers."""

    session_id: str
    external_session_id: str
    workspace: Path
    bridge_dir: Path
    resume_copy: NotRequired[bool]
    resume_cost_usd: NotRequired[float | None]
    reference_boundary: str | None


class _ClaudeTerminalLaunch(NamedTuple):
    """Resolved sandboxed launch values reused after resume preparation."""

    policy: SandboxPolicy | None
    cwd: Path
    env: dict[str, str]
    env_resolved: bool
    terminal_env: dict[str, str]


@dataclasses.dataclass(frozen=True)
class _ClaudeSessionLaunchMetadata:
    """Persisted values consumed by Claude terminal launch."""

    #: The session's labels, read on the no-envelope path, for the identity-gated window.
    labels: dict[str, str] | None = None
    reasoning_effort: str | None = None
    model_override: str | None = None
    terminal_launch_args: list[str] | None = None
    #: The owner's remembered approval-skipping or auto-accept choice, which gates relaunch.
    owner_permission_mode: str | None = None
    external_session_id: str | None = None
    fork_source_external_id: str | None = None
    fork_carry_history: bool = False
    #: The session's own recorded cost, which a cold resume restores into Claude.
    resume_cost_usd: float | None = None
    #: The model the harness last reported running; a Default resume relaunches on it.
    reported_model: str | None = None
    #: Both routing fields come from ``routing_class_from_snapshot``, so an
    #: auto-harness session always reads as routing-enabled too. Deriving them
    #: separately was the bug: a sub-agent child of a routed parent carries the
    #: auto-harness label but no ``cost_control_mode_override``, and it launched
    #: with the routed-spawn note and tool pre-approvals but no router, no
    #: pinned arms and no launch-model pin.
    routing_enabled: bool = False
    #: Session started in Smart Routing's auto-harness mode, so the router may
    #: place its subagents on the counterpart harness family. Only these
    #: sessions get the routed-spawn system-prompt note and tool pre-approval;
    #: a pinned session's argv stays byte-identical.
    auto_harness: bool = False
    #: The first-message routing hook still has work to do. False once the
    #: session carries a routing decision — a web create routes the model
    #: before the pane launches — so no prompt is ever held and replayed.
    turn_routing: bool = False
    #: The session is a child (sub-agent, worker or side chat) whose replies its
    #: parent receives, so one-time user offers are left to top-level sessions.
    has_parent: bool = False
    #: A side chat resumes its parent's transcript, which is reference context only.
    side_chat: bool = False


def _claude_launch_metadata_from_envelope(
    session_init: RunnerSessionInitEnvelope,
) -> _ClaudeSessionLaunchMetadata:
    """Project Claude launch metadata without server callbacks."""
    from omnigent.models.model_metadata import concrete_reported_model
    from omnigent.runner.subagent_routing import routing_class_from_snapshot
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        SIDE_CHAT_LABEL_KEY,
    )

    snapshot = session_init.snapshot
    fork_source = snapshot.labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY)
    routing_class = routing_class_from_snapshot(
        cost_control_mode=snapshot.cost_control_mode_override,
        harness_override=snapshot.harness_override,
        labels=snapshot.labels,
    )
    return _ClaudeSessionLaunchMetadata(
        routing_enabled=routing_class.routing_enabled,
        auto_harness=routing_class.auto_harness,
        turn_routing=routing_class.turn_routing,
        reasoning_effort=snapshot.reasoning_effort,
        model_override=snapshot.model_override,
        terminal_launch_args=_factory_launch_args(snapshot.model_dump(), "claude-native"),
        owner_permission_mode=snapshot.labels.get("omnigent.claude_native.launch_permission_mode"),
        external_session_id=snapshot.external_session_id,
        fork_source_external_id=(
            fork_source if isinstance(fork_source, str) and fork_source else None
        ),
        fork_carry_history=snapshot.labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1",
        resume_cost_usd=snapshot.own_cost_usd,
        reported_model=concrete_reported_model(snapshot.reported_model),
        has_parent=bool(snapshot.parent_session_id),
        side_chat=snapshot.labels.get(SIDE_CHAT_LABEL_KEY) == "1",
    )


async def _load_legacy_claude_launch_metadata(
    server_client: httpx.AsyncClient,
    session_id: str,
) -> _ClaudeSessionLaunchMetadata:
    """Fetch Claude launch metadata for servers predating the init envelope."""
    from omnigent.harnesses.claude_native.main import _claude_resume_cost_from_snapshot
    from omnigent.runner.subagent_routing import routing_class_from_snapshot
    from omnigent.stores.conversation_store import (
        FORK_CARRY_HISTORY_LABEL_KEY,
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        SIDE_CHAT_LABEL_KEY,
    )

    try:
        response = await server_client.get(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
            params=_SESSION_METADATA_PARAMS,
            timeout=_LAUNCH_CONFIG_FETCH_TIMEOUT_S,
        )
    except httpx.HTTPError:
        _logger.debug(
            "Could not fetch session launch config for %s; terminal will use Claude's defaults",
            session_id,
        )
        return _ClaudeSessionLaunchMetadata()
    if response.status_code != 200:
        return _ClaudeSessionLaunchMetadata()

    snapshot = response.json()
    effort = snapshot.get("reasoning_effort")
    model_override = snapshot.get("model_override")
    launch_args = _factory_launch_args(snapshot, "claude-native")
    external_session_id = snapshot.get("external_session_id")
    labels = snapshot.get("labels")
    labels = labels if isinstance(labels, dict) else {}
    fork_source = labels.get(FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY)
    cost_control_mode = snapshot.get("cost_control_mode_override")
    harness_override = snapshot.get("harness_override")
    routing_class = routing_class_from_snapshot(
        cost_control_mode=cost_control_mode if isinstance(cost_control_mode, str) else None,
        harness_override=harness_override if isinstance(harness_override, str) else None,
        labels={str(key): str(value) for key, value in labels.items()},
    )
    metadata = _ClaudeSessionLaunchMetadata(
        labels={str(key): str(value) for key, value in labels.items()},
        routing_enabled=routing_class.routing_enabled,
        auto_harness=routing_class.auto_harness,
        turn_routing=routing_class.turn_routing,
        reasoning_effort=effort if isinstance(effort, str) and effort else None,
        model_override=(
            model_override if isinstance(model_override, str) and model_override else None
        ),
        terminal_launch_args=(
            launch_args
            if isinstance(launch_args, list) and all(isinstance(arg, str) for arg in launch_args)
            else None
        ),
        owner_permission_mode=labels.get("omnigent.claude_native.launch_permission_mode"),
        external_session_id=(
            external_session_id
            if isinstance(external_session_id, str) and external_session_id
            else None
        ),
        fork_source_external_id=(
            fork_source if isinstance(fork_source, str) and fork_source else None
        ),
        fork_carry_history=labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1",
        resume_cost_usd=_claude_resume_cost_from_snapshot(snapshot),
        reported_model=_snapshot_reported_model(snapshot),
        has_parent=bool(snapshot.get("parent_session_id")),
        side_chat=labels.get(SIDE_CHAT_LABEL_KEY) == "1",
    )
    from omnigent.harnesses.claude_native.bridge import claude_launch_permission_mode

    # Only a known mode name is logged, never arbitrary launch args.
    permission_mode = claude_launch_permission_mode(metadata.terminal_launch_args)
    _logger.info(
        "Claude terminal launch config fetched: session=%s effort_set=%s "
        "model_override_set=%s launch_args_count=%d permission_mode=%s "
        "external_session_id_set=%s",
        session_id,
        metadata.reasoning_effort is not None,
        metadata.model_override is not None,
        len(metadata.terminal_launch_args or []),
        permission_mode,
        metadata.external_session_id is not None,
        extra=debug_event(
            "claude_launch_config_loaded",
            session_id=session_id,
            **({"permission_mode": permission_mode} if permission_mode is not None else {}),
        ),
    )
    return metadata


async def _load_claude_launch_metadata(
    *,
    server_client: httpx.AsyncClient,
    session_id: str,
    session_init: RunnerSessionInitEnvelope | None,
) -> _ClaudeSessionLaunchMetadata:
    """Dispatch between the removable legacy and callback-free loaders."""
    if session_init is None:
        return await _load_legacy_claude_launch_metadata(server_client, session_id)
    metadata = _claude_launch_metadata_from_envelope(session_init)
    from omnigent.harnesses.claude_native.bridge import claude_launch_permission_mode

    # Only a known mode name is logged, never arbitrary launch args.
    permission_mode = claude_launch_permission_mode(metadata.terminal_launch_args)
    _logger.info(
        "Claude terminal launch config loaded from init envelope: session=%s "
        "effort_set=%s model_override_set=%s launch_args_count=%d permission_mode=%s "
        "external_session_id_set=%s",
        session_id,
        metadata.reasoning_effort is not None,
        metadata.model_override is not None,
        len(metadata.terminal_launch_args or []),
        permission_mode,
        metadata.external_session_id is not None,
        extra=debug_event(
            "claude_launch_config_loaded",
            session_id=session_id,
            **({"permission_mode": permission_mode} if permission_mode is not None else {}),
        ),
    )
    return metadata


async def _clear_session_model_override(
    session_id: str,
    server_client: httpx.AsyncClient,
    *,
    expected_model_override: str | None = None,
) -> None:
    """
    Reset a session's persisted model pick to Default.

    Conditional resets preserve a selection made during launch. An older
    server rejects the conditional endpoint, retaining the pick for retry.
    Legacy callers use the explicit ``"default"`` alias; JSON null is a no-op.

    :param session_id: Session/conversation identifier.
    :param server_client: Runner Omnigent server client.
    :param expected_model_override: Only clear this original launch-time pick.
    """
    try:
        session_path = f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}"
        if expected_model_override is not None:
            resp = await server_client.post(
                f"{session_path}/model-override/reset",
                json={"expected_model_override": expected_model_override},
                timeout=10.0,
            )
        else:
            resp = await server_client.patch(
                session_path,
                json={"model_override": "default"},
                params={"include_usage": "false"},
                timeout=10.0,
            )
        resp.raise_for_status()
    except (httpx.HTTPError, RuntimeError):
        _logger.warning(
            "native terminal: could not reset the model pick for session %s",
            session_id,
            exc_info=True,
        )


def _snapshot_reported_model(snapshot: Mapping[str, object]) -> str | None:
    """
    Return the model a session snapshot says its harness last reported running.

    :param snapshot: Session snapshot, e.g. ``{"reported_model": "gpt-5.6-sol"}``.
    :returns: The model, or ``None`` when none is recorded.
    """
    from omnigent.models.model_metadata import concrete_reported_model

    return concrete_reported_model(snapshot.get("reported_model"))


async def _auto_create_claude_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient,
    ensure_comment_relay: _EnsureCommentRelay | None = None,
    event_dispatcher: RunnerEventDispatcher | None = None,
    bundle_dir: Path | None = None,
    agent_name: str | None = None,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
    skills_filter: str | list[str] = "all",
    session_init: RunnerSessionInitEnvelope | None = None,
    auth_token_factory: Callable[[], str | None] | None = None,
    resolve_launch_config: Callable[[], Awaitable[ClaudeNativeUcodeConfig | None]] | None = None,
    record_launch_config: Callable[[str, ClaudeNativeUcodeConfig | None], None] | None = None,
    rebind_bridge: Callable[[str, str], Awaitable[None]] | None = None,
    auto_compact_window: int | None = None,
    auto_compact_disabled: bool = False,
) -> SessionResourceView:
    """
    Auto-create a Claude Code terminal for a claude-native session.

    Called when the runner receives a claude-native session via
    ``POST /v1/sessions`` and no terminal exists yet. This handles
    the host-spawned runner case where no CLI client is present to
    create the terminal.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param resource_registry: Session resource registry for
        launching the terminal.
    :param publish_event: The runner's per-session SSE emitter, used to
        surface the new terminal on the live stream (the Omnigent relay
        republishes it to the web UI) so the Terminal toggle enables
        without a refresh.
    :param server_client: Omnigent server client used to fetch the session
        snapshot so the terminal inherits the persisted
        ``reasoning_effort``.
    :param bundle_dir: Materialized agent-bundle root when the session's
        agent ships a ``skills/`` directory, resolved by the caller
        (which has the runner's spec resolver). Threaded to
        :func:`augment_claude_args` so Claude Code discovers bundled
        skills via ``--plugin-dir``. ``None`` uses a bridge-owned bundle
        for the built-in skill.
    :param agent_name: Agent display name for the bundle's plugin
        manifest, e.g. ``"researcher"``. ``None`` falls back to the
        bundle directory's basename.
    :param agent_spec: Optional resolved agent spec for the session. Its
        ``os_env`` (sandbox / egress_rules / env_passthrough) is threaded
        through as the terminal's inheritance parent so the YAML sandbox
        config (e.g. ``type: none``) is honoured instead of being
        overridden by ``_default_sandbox_for_platform``.
    :param skills_filter: The agent spec's ``skills_filter`` (``"all"``
        / ``"none"`` / list of skill names), threaded to
        :func:`augment_claude_args`. Defaults to ``"all"``.
    :param session_init: Versioned server snapshot. ``None`` selects the
        isolated legacy callback path.
    :param auth_token_factory: Runner-owned refreshable bearer factory.
        ``None`` preserves direct-call behavior by resolving one locally.
    :param resolve_launch_config: Optional per-session resolver shared with
        the model-options endpoint so launch and UI use one catalog query.
    :param record_launch_config: Optional callback that stores the exact
        provider/model snapshot used for this session's launch.
    :param rebind_bridge: Optional runner callback, given the session id and its
        new bridge id when this launch moves the session to a different bridge
        dir. It points the runner's cached labels and harness subprocess there.
    :returns: The launched terminal's :class:`SessionResourceView`, so
        callers that create it on demand (the resume "ensure" path in
        :func:`create_session_terminal`) can return the resource.
    """
    from pathlib import Path

    from omnigent.harnesses.claude_native.bridge import (
        BRIDGE_ID_LABEL_KEY,
        apply_claude_launch_mcp_policy,
        apply_claude_launch_shell_settings,
        augment_claude_args,
        check_project_mcp_consent,
        claude_terminal_relay_env,
        decline_project_mcp_servers_in_settings,
        ensure_claude_workspace_trusted,
        env_wrapper_hides_launch_cwd,
        prepare_bridge_dir,
        validate_claude_hook_interpreter_compatibility,
    )
    from omnigent.harnesses.claude_native.caller_settings import _run_claude_settings_step
    from omnigent.harnesses.claude_native.forwarder import reset_transcript_forward_state
    from omnigent.inner.bundle_skills import claude_agents_skill_overlay
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    workspace = str(
        _claude_session_workspace(
            session_init.snapshot.workspace if session_init is not None else None
        )
    )
    started_at = time.monotonic()
    timings = StageTimings()
    _logger.info(
        "Claude terminal auto-create starting: session=%s workspace=%s bundle_dir=%s "
        "agent_name=%s skills_filter=%s",
        session_id,
        workspace,
        bundle_dir,
        agent_name,
        skills_filter,
        extra={"session_id": session_id},
    )
    # Pick the bridge id this session's dir is keyed on. Normally session_id,
    # and we (re)assert the label = session_id so a STALE label from a rotation
    # that timed out before its terminal transfer can't make
    # _ensure_comment_relay_started write tool_relay.json to the wrong dir.
    #
    # EXCEPTION: a session superseded by /clear is deliberately re-keyed to
    # "{session_id}-cleared" (see _create_clear_replacement_session). Its natural
    # D(session_id) is the NEW session's live pane; resuming there would share
    # one transcript with two forwarders (duplicate items) and trip the
    # "no longer active after /clear" guard. So when the label is exactly that
    # marker, honour it and resume in the session's own isolated dir. The
    # executor spawn_env already resolves the same label, so the two agree.
    cleared_bridge_id = f"{session_id}-cleared"
    existing_bridge_id = await _claude_native_bridge_id_with_optional_labels(
        server_client=server_client,
        session_id=session_id,
        session_labels=session_init.snapshot.labels if session_init is not None else None,
    )
    bridge_id = cleared_bridge_id if existing_bridge_id == cleared_bridge_id else session_id
    # A /clear or /fork replacement inherits its source's bridge id, so a fresh
    # pane for it moves the session to D(bridge_id).
    rekeyed = existing_bridge_id != bridge_id
    if session_init is not None:
        # The transfer-inbound guard has already consumed the original label.
        # From this point this terminal owns the bridge, so later first-turn
        # helpers must observe the normalized id selected here.
        session_init.snapshot.labels[BRIDGE_ID_LABEL_KEY] = bridge_id
    if session_init is None or rekeyed:
        # Turns after the envelope expires read the label from the server.
        try:
            await server_client.patch(
                f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                json={"labels": {BRIDGE_ID_LABEL_KEY: bridge_id}},
                params={"include_usage": "false"},
            )
        except httpx.HTTPError:
            _logger.debug(
                "Could not set bridge_id label for %s; relay may target wrong dir",
                session_id,
            )
    if rekeyed and rebind_bridge is not None:
        # The harness reads its bridge dir once at spawn; one started under the
        # old label would wait for this pane's tmux.json in the wrong dir.
        _logger.info(
            "Claude terminal bridge moved to the session's own dir: session=%s",
            session_id,
            extra={"session_id": session_id},
        )
        await rebind_bridge(session_id, bridge_id)
    # Capture the previous claude_session_id from the bridge state file BEFORE
    # prepare_bridge_dir unlinks it. read_claude_session_id reads _STATE_FILE,
    # which prepare_bridge_dir removes as part of its refresh; reading it here
    # lets the cold-resume fallback below use it when the server GET missed the
    # external_session_id binding (e.g. workspace-scope ContextVar not set).
    from omnigent.harnesses.claude_native.bridge import (
        bridge_dir_for_bridge_id as _bridge_dir_for_bridge_id,
    )
    from omnigent.harnesses.claude_native.bridge import (
        read_claude_session_id as _read_csid_pre_wipe,
    )

    _pre_wipe_claude_sid = _read_csid_pre_wipe(_bridge_dir_for_bridge_id(bridge_id))
    # The agent's declared os_env.sandbox, already overridden by any
    # enforce_sandbox/force_sandbox policy verdict upstream; the terminal
    # process runs under it (env_spec below).
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    # Publications claimed before this reset must not land after it clears the update files.
    await to_thread_joined(
        advance_publication_barrier,
        _bridge_dir_for_bridge_id(bridge_id),
        publication=claim_instructions_publication(),
    )
    agent_sandbox = agent_os_env.sandbox if agent_os_env is not None else None
    sandboxed = agent_sandbox is not None and agent_sandbox.type != "none"
    from omnigent.harnesses.claude_native.bridge import REFUSE_TRANSCRIPT_READS

    bridge_dir = prepare_bridge_dir(
        session_id,
        bridge_id=bridge_id,
        workspace=Path(workspace),
        # A sandboxed terminal reads no transcript until its launch pins its own
        # project folder below.
        sandboxed_transcript_root=REFUSE_TRANSCRIPT_READS if sandboxed else None,
    )
    # Cancel any surviving forwarder BEFORE wiping its cursor/seen state, else it
    # re-posts with fresh dedup state alongside the forwarder spawned below.
    await _cancel_auto_forwarder_task(session_id)
    reset_transcript_forward_state(bridge_dir)
    _logger.info(
        "Claude terminal bridge prepared: session=%s",
        session_id,
        extra={"session_id": session_id},
    )
    timings.mark("bridge")
    from omnigent.runner._entry import _make_auth_token_factory, _RunnerDatabricksAuth

    # The Omnigent server URL + auth are needed in two places below: the
    # PermissionRequest hook (so Claude's approval prompts route to the
    # web UI instead of its TUI) and the transcript forwarder. The CLI
    # client supplies these on the wrapper path; on this host-spawned
    # path the runner reuses its process-level auth context.
    server_url = os.environ.get("RUNNER_SERVER_URL", "http://localhost:6767")
    # Authenticate the runner's outbound POSTs the same way its other
    # HTTP calls are authenticated.
    _auth_factory = auth_token_factory
    if _auth_factory is None:
        _auth_factory = await asyncio.to_thread(_make_auth_token_factory)
    # The hook reads an owner-only header snapshot that the parent refreshes.
    # The forwarder uses refresh-capable auth directly; ``None`` is a no-op.
    _auth_token = await asyncio.to_thread(_auth_factory) if _auth_factory is not None else None
    # The hook subprocess replays these static headers from its config (no
    # refresh-capable auth of its own); the helper pairs the bearer with the
    # workspace-routing header so neither is dropped.
    from omnigent.cli_auth import databricks_request_headers

    _runner_headers = databricks_request_headers(server_url, bearer_token=_auth_token)
    _runner_auth = _RunnerDatabricksAuth(_auth_factory)

    from omnigent.harnesses.claude_native.main import (
        _merge_default_model_arg,
        _serves_canonical_anthropic_ids,
        build_native_claude_terminal_env,
        claude_config_with_launch_model_pinned,
        claude_config_with_routed_arms_pinned,
        resolve_claude_native_model_selection,
        resolve_native_claude_config,
    )
    from omnigent.stores.conversation_store import auto_compact_window_for_launch

    launch_metadata = await _load_claude_launch_metadata(
        server_client=server_client,
        session_id=session_id,
        session_init=session_init,
    )
    timings.mark("launch_metadata")
    session_effort = launch_metadata.reasoning_effort
    session_model_override = launch_metadata.model_override
    from omnigent.harnesses.claude_native.bridge import (  # noqa: FlagLocalImports
        _safe_stored_permission_args,
        claude_launch_permission_mode,
    )

    session_launch_args = _safe_stored_permission_args(
        launch_metadata.terminal_launch_args, launch_metadata.owner_permission_mode
    )
    stored_mode = claude_launch_permission_mode(launch_metadata.terminal_launch_args)
    effective_mode = claude_launch_permission_mode(session_launch_args)
    if effective_mode != stored_mode:
        # The stored mode lacks the owner's remembered choice, so it launches at the safe mode.
        _logger.info(
            "Claude launch permission mode downgraded: session=%s stored=%s effective=%s",
            session_id,
            stored_mode,
            effective_mode,
            extra=debug_event(
                "claude_launch_permission_mode_downgraded",
                session_id=session_id,
                stored_permission_mode=stored_mode,
                effective_permission_mode=effective_mode,
            ),
        )
    session_external_id = launch_metadata.external_session_id
    fork_source_external_id = launch_metadata.fork_source_external_id
    fork_carry_history = launch_metadata.fork_carry_history

    # The server GET may miss the external_session_id binding when the
    # reconnect request arrives without a workspace-scoped context (the
    # ContextVar defaults to 0 on fresh tasks). Fall back to the claude_session_id
    # captured from the bridge state file before prepare_bridge_dir wiped it.
    if session_external_id is None and _pre_wipe_claude_sid is not None:
        session_external_id = _pre_wipe_claude_sid
        _logger.info(
            "cold-resume fallback: server snapshot missing external_session_id, "
            "using local bridge hint: session=%s local_claude_sid=%s",
            session_id,
            _pre_wipe_claude_sid,
            extra={"session_id": session_id},
        )

    # Cold resume: when this session wraps a prior Claude session,
    # synthesize the local ``~/.claude/projects/<workspace>/<sid>.jsonl``
    # transcript that Claude's ``--resume`` reads, then pass ``--resume``.
    # The CLI does this client-side via ``_resolve_cold_resume_args``;
    # doing it here lets a daemon / web-UI launch resume too. Best-effort:
    # on any failure we launch fresh rather than point ``--resume`` at a
    # transcript that doesn't exist. See
    # designs/NATIVE_RUNNER_SERVER_LAUNCH.md.
    resume_external_session_id: str | None = None
    # Byte length of the resume transcript this launch synthesized, measured
    # BEFORE Claude starts. The forwarder seeds its cursor from this rather than
    # from a live end-offset: resolving the transcript path needs Claude's first
    # hook, and the executor's prompt inject waits on the same boot, so a
    # ``stat`` taken later routinely skips the freshly-injected message.
    resume_prefix_bytes: int | None = None
    from omnigent.runtime.prompt import SIDE_REFERENCE_ONLY_INSTRUCTIONS

    # A side chat's copied parent history is reference context only.
    reference_boundary = SIDE_REFERENCE_ONLY_INSTRUCTIONS if launch_metadata.side_chat else None

    async def prepare_resume(
        *, launch_workspace: Path | None = None, project_dir: Path | None = None
    ) -> None:
        """Prepare history using a sandboxed launch's pinned folder when supplied."""
        nonlocal resume_external_session_id, resume_prefix_bytes
        from omnigent.harnesses.claude_native.bridge import sandboxed_transcript_root

        # A sandboxed launch pinned its root before this; measures stay under it.
        transcript_root = sandboxed_transcript_root(bridge_dir)
        if server_client is not None and session_external_id is not None:
            from omnigent.harnesses.claude_native.main import (
                _claude_resume_session_id,
                _ensure_local_claude_resume_transcript,
            )

            try:
                # A background job holding this session requires a copy under a fresh id.
                resume_session_id = _claude_resume_session_id(
                    session_external_id, session_id=session_id
                )
                resume_args: _ClaudeResumeTranscriptArgs = {
                    "session_id": session_id,
                    "external_session_id": resume_session_id,
                    "workspace": launch_workspace
                    if launch_workspace is not None
                    else Path(workspace).resolve(),
                    "bridge_dir": bridge_dir,
                    "resume_copy": resume_session_id != session_external_id,
                    "resume_cost_usd": launch_metadata.resume_cost_usd,
                    "reference_boundary": reference_boundary,
                }
                _transcript = (
                    await _ensure_local_claude_resume_transcript(
                        server_client, transcript_project_dir=project_dir, **resume_args
                    )
                    if project_dir is not None
                    else await _ensure_local_claude_resume_transcript(server_client, **resume_args)
                )
                if _transcript is not None:
                    resume_external_session_id = resume_session_id
                    resume_prefix_bytes = _measured_prefix_bytes(_transcript, transcript_root)
            except Exception:  # best-effort; launch fresh on failure
                _logger.warning(
                    "Could not synthesize Claude resume transcript for %s; "
                    "launching without --resume",
                    session_id,
                    exc_info=True,
                )
        elif session_external_id is None and fork_source_external_id is not None:
            # Forked clone with no native session yet: clone the SOURCE's
            # local Claude transcript into the clone's OWN project dir under a
            # uuid we assign — rewriting per-record sessionId/cwd — then launch
            # plain ``--resume <our_uuid>``. Writing the file ourselves before
            # launch means the forwarder's ``start_at_end`` seeks past the
            # copied prefix (no double-render), and placing it in the clone's
            # own project dir means cwd-scoped ``--resume`` finds it in any
            # dir/worktree. Only viable when the source transcript exists on
            # THIS host; otherwise the stored-item fallback below rebuilds it.
            # See designs/FORK_SESSION_UX.md.
            from omnigent.harnesses.claude_native.main import (
                _clone_claude_transcript,
                _SideChatCloneBoundary,
            )

            our_uuid = str(uuid.uuid4())
            _clone_workspace = (
                launch_workspace if launch_workspace is not None else Path(workspace).resolve()
            )
            try:
                _cloned = _clone_claude_transcript(
                    source_external_session_id=fork_source_external_id,
                    target_external_session_id=our_uuid,
                    clone_workspace=_clone_workspace,
                    # The clone carries the boundary record itself, written before
                    # the file is published. When it cannot be placed the clone is
                    # not written, so the item-history rebuild below takes over and
                    # inherited history is never resumed unfenced.
                    side_chat_boundary=(
                        _SideChatCloneBoundary(
                            omnigent_session_id=session_id,
                            text=reference_boundary,
                            bridge_dir=bridge_dir,
                        )
                        if reference_boundary
                        else None
                    ),
                )
            except Exception:  # best-effort; fall back to stored items
                _cloned = None
                _logger.warning(
                    "Could not clone source transcript for forked clone %s; "
                    "trying item-history fallback",
                    session_id,
                    exc_info=True,
                )
            _logger.info(
                "Claude terminal fork-resume decision: session=%s source_ext=%s "
                "our_uuid=%s clone_workspace=%s cloned_transcript=%s",
                session_id,
                fork_source_external_id,
                our_uuid,
                _clone_workspace,
                str(_cloned) if _cloned is not None else None,
                extra={"session_id": session_id},
            )
            if _cloned is not None:
                # Resume our OWN clone (plain --resume, no --fork-session).
                resume_external_session_id = our_uuid
                # Measured with the boundary already inside the clone, so the
                # forwarder starts past it and never posts it back as a new item.
                resume_prefix_bytes = _measured_prefix_bytes(_cloned, transcript_root)
                # Record the assigned id now so Omnigent reflects the clone's own
                # Claude session immediately, and a later relaunch resumes it
                # via the normal cold-resume path (this branch is gated on
                # external_session_id being unset). Best-effort.
                if server_client is not None:
                    try:
                        await server_client.patch(
                            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                            json={"external_session_id": our_uuid},
                            params={"include_usage": "false"},
                            timeout=10.0,
                        )
                    except httpx.HTTPError:
                        _logger.warning(
                            "Could not pre-set external_session_id for forked clone %s; "
                            "relying on hook capture",
                            session_id,
                            exc_info=True,
                        )
        if (
            server_client is not None
            and fork_carry_history
            and session_external_id is None
            and resume_external_session_id is None
        ):
            # A missing local transcript or cross-family source needs the fork's
            # copied Omnigent items rebuilt into a resumable Claude transcript.
            # The chosen workspace supplies its project directory and cwd fields.
            from omnigent.harnesses.claude_native.main import (
                _ensure_local_claude_resume_transcript,
            )

            our_uuid = str(uuid.uuid4())
            _clone_workspace = (
                launch_workspace if launch_workspace is not None else Path(workspace).resolve()
            )
            try:
                rebuild_args: _ClaudeResumeTranscriptArgs = {
                    "session_id": session_id,
                    "external_session_id": our_uuid,
                    "workspace": _clone_workspace,
                    "bridge_dir": bridge_dir,
                    "reference_boundary": reference_boundary,
                }
                _built = (
                    await _ensure_local_claude_resume_transcript(
                        server_client, transcript_project_dir=project_dir, **rebuild_args
                    )
                    if project_dir is not None
                    else await _ensure_local_claude_resume_transcript(
                        server_client, **rebuild_args
                    )
                )
            except Exception:  # best-effort; launch fresh on failure
                _built = None
                _logger.warning(
                    "Could not build native transcript from items for forked clone %s; "
                    "launching fresh",
                    session_id,
                    exc_info=True,
                )
            _logger.info(
                "Claude terminal fork-rebuild decision: session=%s our_uuid=%s "
                "clone_workspace=%s built_transcript=%s",
                session_id,
                our_uuid,
                _clone_workspace,
                str(_built) if _built is not None else None,
                extra={"session_id": session_id},
            )
            if _built is not None:
                resume_external_session_id = our_uuid
                resume_prefix_bytes = _measured_prefix_bytes(_built, transcript_root)
                # Record the assigned id so Omnigent reflects the clone's own Claude
                # session and a later relaunch resumes it via the cold-resume
                # path above. Best-effort, mirroring the clone branch.
                try:
                    await server_client.patch(
                        f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
                        json={"external_session_id": our_uuid},
                        params={"include_usage": "false"},
                        timeout=10.0,
                    )
                except httpx.HTTPError:
                    _logger.warning(
                        "Could not pre-set external_session_id for forked clone %s; "
                        "relying on hook capture",
                        session_id,
                        exc_info=True,
                    )
        _logger.info(
            "Claude terminal cold-resume decision: session=%s external_session_id_set=%s "
            "fork_source_set=%s resume_enabled=%s",
            session_id,
            session_external_id is not None,
            fork_source_external_id is not None,
            resume_external_session_id is not None,
            extra={"session_id": session_id},
        )

    if not sandboxed:
        await prepare_resume()

    # Derive the ucode (Databricks gateway) launch config from the
    # runner's own profile so a daemon / web-UI-launched Claude
    # authenticates to the gateway exactly like a CLI-launched one —
    # the CLI injects this in ``_claude_terminal_request``; on this path
    # the runner must, since it (not the CLI) launches the terminal.
    # Best-effort: no profile / no ucode state / malformed state falls
    # back to Claude's own native config (empty env).
    # See designs/NATIVE_RUNNER_SERVER_LAUNCH.md.
    # Resolve the launch config across all offerings — a configured provider
    # (omnigent setup), a Databricks ucode profile from provider config, or
    # Claude's own login — so a host-spawned native-claude session honors the
    # provider selection just like the in-process claude-sdk harness and the
    # CLI path.
    timings.mark("resume_transcript")
    claude_config: ClaudeNativeUcodeConfig | None = None
    _launch_config_resolution_failed = False
    from omnigent.inference_config import (
        binding_for_harness,
        load_runtime_inference_config,
        resolve_bound_model,
    )

    inference_config = load_runtime_inference_config()
    claude_binding = binding_for_harness(inference_config, "claude-native")
    try:
        if resolve_launch_config is not None:
            claude_config = await resolve_launch_config()
        else:
            claude_config = await asyncio.to_thread(resolve_native_claude_config, spec=None)
    except click.ClickException:
        # An authoritative Databricks response with no Claude models is a
        # configuration failure, not permission to bypass the gateway.
        raise
    except Exception:
        if claude_binding is not None:
            raise
        _logger.warning(
            "native-claude: could not derive a provider/ucode launch config "
            "— FALLING BACK to Claude Code's own login; "
            "your configured provider will NOT be used. Check "
            "`omnigent setup --no-internal-beta` "
            "and that the secret resolves in this process.",
            exc_info=True,
            extra={"session_id": session_id},
        )
        _launch_config_resolution_failed = True
    # A transient resolver failure must not be cached as "no provider configured".
    # A routed session's turn-1 ``/model`` can only reach ids this launch env
    # spells, so point the family aliases at the router's frozen arms before the
    # launch model is derived from them.
    if launch_metadata.routing_enabled:
        from omnigent.server.smart_routing import task_v1_claude_arms

        claude_config = claude_config_with_routed_arms_pinned(claude_config, task_v1_claude_arms())
    # The launch model without the session's pick: the agent-spec pin, else
    # the provider's own default. Also what a pick the provider cannot serve
    # falls back to.
    spec_model = _claude_native_model_from_spec(agent_spec)
    is_default_resume = (
        session_external_id is not None and not session_model_override and not spec_model
    )
    provider_default_model = claude_config.model if claude_config is not None else None
    discovery_failed = claude_config is not None and claude_config.catalog_stale
    if is_default_resume and discovery_failed:
        # A resumed Default must reach the stale-catalog path without a cached pin.
        provider_default_model = None
    unpinned_launch_model = resolve_claude_native_model_selection(
        spec_model or provider_default_model,
        claude_config,
    )
    launch_model = (
        resolve_claude_native_model_selection(session_model_override, claude_config)
        if session_model_override
        else unpinned_launch_model
    )
    reported_resume_model = launch_metadata.reported_model if is_default_resume else None
    preserve_reported_resume_model = (
        claude_binding is None and discovery_failed and bool(reported_resume_model)
    )
    if preserve_reported_resume_model:
        launch_model = None
    if claude_binding is not None:
        unpinned_launch_model = resolve_bound_model(inference_config, "claude-native", spec_model)
        launch_model = resolve_bound_model(
            inference_config, "claude-native", session_model_override or unpinned_launch_model
        )
    timings.mark("launch_config")
    # A pick the provider cannot serve is dropped only once the fallback
    # terminal is actually up, so a failed launch never loses it.
    reset_pick_after_launch = False
    # Explicit launches (model-flows design §4): consult the shared catalog
    # only when it can change the outcome — to validate an explicit request,
    # or to resolve a Default launch that would otherwise pass no ``--model``
    # and leave the model to invisible CLI-private state.
    # Bound here so the vocabulary record below reads the same rows the
    # launch validated against, whether or not that validation ran.
    launch_catalog: list[dict[str, object]] | None = None
    defer_to_cli_default = False
    if claude_binding is None and (session_model_override or launch_model is None):
        from omnigent.harnesses.claude_native.main import (
            claude_catalog_launch_spelling,
            claude_catalog_serves_model,
            claude_launch_catalog,
            claude_launch_catalog_is_stale,
            claude_launch_endpoint_label,
            claude_reprobed_launch_catalog,
        )
        from omnigent.models.claude_model_vocabulary import qualified_claude_namesake
        from omnigent.models.model_catalog_store import default_row

        launch_catalog_was_stale = False
        try:
            # Explicit picks retain cached namesake mapping after discovery fails;
            # the catalog store's own TTL still requires a re-probe.
            freshness_config = (
                dataclasses.replace(claude_config, catalog_stale=False)
                if session_model_override and claude_config is not None and discovery_failed
                else claude_config
            )
            # Read staleness BEFORE the fetch: its background re-probe could land
            # between the two reads and make yesterday's rows look fresh.
            launch_catalog_was_stale = claude_launch_catalog_is_stale(freshness_config)
            launch_catalog = await claude_launch_catalog(claude_config)
        except Exception:  # no catalog means no validation/default
            _logger.warning(
                "claude launch catalog unavailable for session=%s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
        if session_model_override and launch_catalog:
            pick = session_model_override
            resolved_request = resolve_claude_native_model_selection(pick, claude_config) or pick

            def _serves_pick(rows: list[dict[str, object]]) -> bool:
                """
                Whether *rows* serve the pick by its persisted or resolved spelling.
                """
                # A pane's ``/model`` persists the exact id it runs; the catalog
                # may spell that model only by its family alias.
                return claude_catalog_serves_model(
                    rows, pick, claude_config
                ) or claude_catalog_serves_model(rows, resolved_request, claude_config)

            # A spec pin or routing pick can spell a served model in the
            # gateway/catalog namespace ("system.ai.claude-opus-4-8[1m]")
            # while the launch catalog lists the same model bare; folding the
            # mechanical prefix away keeps the pick launchable on the
            # catalog's own spelling instead of falling back to the default.
            def _fold_pick(rows: list[dict[str, object]]) -> str | None:
                """
                The rows' launch spelling for the pick's persisted or resolved id.
                """
                # The custom picker slot resolves to a provider-configured id
                # (e.g. "system.ai.claude-sonnet-5"), so like _serves_pick the
                # fold must consult both spellings.
                return claude_catalog_launch_spelling(
                    rows, pick
                ) or claude_catalog_launch_spelling(rows, resolved_request)

            def _namesake_pick(rows: list[dict[str, object]]) -> str | None:
                """
                The launch spelling of the rows' unique namesake of the pick, if any.
                """
                return qualified_claude_namesake(pick, rows) or qualified_claude_namesake(
                    resolved_request, rows
                )

            folded_spelling = _fold_pick(launch_catalog)
            # A namesake is an inference across namespaces, not a mechanical
            # fold, so it is consulted only on fresh rows (see below).
            namesake_spelling: str | None = None
            # Only rows that are fresh may retire the pick: a stale entry may
            # predate a provider change, so it is re-probed first, and a
            # failed probe leaves no fresh rows at all. A foldable pin counts
            # as an exact serve for staleness: it launches on the stale rows'
            # spelling without a re-probe, like the exact-serve stale path.
            fresh_rows: list[dict[str, object]] | None = launch_catalog
            if (
                launch_catalog_was_stale
                and not _serves_pick(launch_catalog)
                and folded_spelling is None
            ):
                fresh_rows = await claude_reprobed_launch_catalog(claude_config)
                if fresh_rows:
                    launch_catalog = fresh_rows
                    launch_catalog_was_stale = False
                    folded_spelling = _fold_pick(launch_catalog)
            if (
                not _serves_pick(launch_catalog)
                and folded_spelling is None
                and not launch_catalog_was_stale
            ):
                namesake_spelling = _namesake_pick(launch_catalog)
            if not _serves_pick(launch_catalog):
                if namesake_spelling is not None:
                    _logger.info(
                        "claude launch gate mapped the pinned model %r to the listed "
                        "qualified namesake %r for session=%s",
                        pick,
                        namesake_spelling,
                        session_id,
                        extra={"session_id": session_id},
                    )
                    launch_model = namesake_spelling
                elif folded_spelling is not None:
                    _logger.info(
                        "claude launch gate folded the pinned model %r onto the catalog "
                        "spelling %r for session=%s",
                        pick,
                        folded_spelling,
                        session_id,
                        extra={"session_id": session_id},
                    )
                    launch_model = folded_spelling
                else:
                    # The pick outlives the provider it was made under (a later
                    # ``omnigent setup`` can re-point the default). Launch on what
                    # this provider serves; reset the pick to Default only on fresh
                    # evidence, so the picker shows what the session now runs.
                    offered = ", ".join(
                        str(row.get("id") or row.get("model") or "") for row in launch_catalog
                    )
                    if fresh_rows:
                        reset_pick_after_launch = True
                        outcome = (
                            "launching on the provider default and resetting the pick to Default"
                        )
                    else:
                        outcome = (
                            "the re-probe failed, so launching on the provider default and "
                            "keeping the pick for the next relaunch"
                        )
                    _logger.warning(
                        "claude-native: model pick %r for session %s is not served by %s "
                        "(it offers: %s); %s",
                        pick,
                        session_id,
                        claude_launch_endpoint_label(claude_config),
                        offered,
                        outcome,
                        extra={"session_id": session_id},
                    )
                    launch_model = unpinned_launch_model
        if launch_model is None and (launch_catalog or (discovery_failed and is_default_resume)):
            # Failed discovery cannot retire the model a Default session last ran.
            resumed_model: str | None = None
            reported_model = reported_resume_model
            if reported_model:
                try:
                    reported_model = validate_model_override(reported_model)
                except ValueError:
                    reported_model = None
            from omnigent.models.claude_model_vocabulary import (
                LONG_CONTEXT_MARKER,
                MODEL_VOCABULARY_ENV_VARS,
                canonical_claude_id,
                normalized_model_id,
            )

            if reported_model and (discovery_failed or not launch_catalog_was_stale):
                resumed_default = default_row(launch_catalog or [])
                resumed_default_model = (
                    str(resumed_default.get("model") or resumed_default.get("id") or "") or None
                    if resumed_default is not None
                    else None
                )
                # Claude Code reports a Claude model without [1m], so a bare Claude
                # report of the default's model keeps the default row and its 1M
                # window. Other models keep the marker and match exactly.
                if (
                    resumed_default_model
                    and canonical_claude_id(reported_model) is not None
                    and not reported_model.lower().endswith(LONG_CONTEXT_MARKER)
                    and normalized_model_id(reported_model)
                    == normalized_model_id(resumed_default_model)
                ):
                    resumed_model = resumed_default_model
                else:
                    resumed_model = claude_catalog_launch_spelling(
                        launch_catalog or [], reported_model
                    )
            if (
                resumed_model is None
                and discovery_failed
                and reported_resume_model
                and claude_config is not None
            ):
                pinned_matches = {
                    model
                    for key in MODEL_VOCABULARY_ENV_VARS
                    if (model := claude_config.env.get(key))
                    and reported_model
                    and normalized_model_id(model) == normalized_model_id(reported_model)
                }
                resumed_model = (
                    pinned_matches.pop() if len(pinned_matches) == 1 else claude_config.model
                )
            if resumed_model:
                _logger.info(
                    "claude session=%s resumes on its reported model %r",
                    session_id,
                    resumed_model,
                    extra={"session_id": session_id},
                )
                launch_model = resumed_model
            # A stale entry's default is yesterday's answer: pinning it as
            # ``--model`` turns a provider-side retirement or entitlement
            # change into a hard launch failure. Launch bare instead — the
            # CLI's own default is servable by construction, and the
            # harness's ``reported_model`` records what it actually ran —
            # while the store's background re-probe converges the catalog.
            elif launch_catalog_was_stale:
                defer_to_cli_default = True
                _logger.info(
                    "claude catalog for session=%s is stale; deferring the Default "
                    "launch to the CLI's own default model",
                    session_id,
                )
            else:
                catalog_default = default_row(launch_catalog or [])
                if catalog_default is not None:
                    launch_model = (
                        str(catalog_default.get("model") or catalog_default.get("id") or "")
                        or None
                    )
    # Claude Code sizes the context window client-side from the model id and caps
    # a bare custom gateway id at 200K; the [1m] marker opts a 1M-capable
    # Opus/Sonnet launch into its real 1M window.
    if (
        claude_config is not None
        and not claude_config.subscription_auth
        and not claude_config.env.get("CLAUDE_CODE_USE_BEDROCK")
        and not _serves_canonical_anthropic_ids(claude_config)
        and launch_model
    ):
        from omnigent.models.claude_model_vocabulary import model_id_with_1m_marker

        launch_model = model_id_with_1m_marker(launch_model)
    # Give an exact launch model (a Smart Routing pick is resolved before the
    # terminal exists) a spelling of its own in the picker, so a later
    # ``/model`` can return to it instead of stepping onto whatever the family
    # alias points at. Recorded below, so the picker and the launch agree.
    # Routed launches only: the pin writes ``ANTHROPIC_CUSTOM_MODEL_OPTION``,
    # and on a plain session that displaces the workspace's own picker row for
    # no gain — nothing later re-picks the launch model there.
    if launch_metadata.routing_enabled:
        claude_config = claude_config_with_launch_model_pinned(claude_config, launch_model)
    timings.mark("catalog")
    if record_launch_config is not None and not _launch_config_resolution_failed:
        record_launch_config(session_id, claude_config)
    # Persist the vocabulary + launch model onto the bridge so mid-session
    # ``/model`` conversion reads THIS session's pins, not the runner's
    # ambient env (the CLI path records these at prepare time; the runner
    # resolves its config only after the bridge exists).
    from omnigent.harnesses.claude_native.bridge import record_model_vocabulary
    from omnigent.harnesses.claude_native.main import stored_claude_picker_values

    await asyncio.to_thread(
        record_model_vocabulary,
        bridge_dir,
        launch_env=claude_config.env if claude_config is not None else None,
        launch_model=launch_model,
        # The catalog rows are the CLI's own picker, so their ids are the
        # spellings a later ``/model`` can type — a managed picker names
        # rows no pin covers.
        picker_values=stored_claude_picker_values(claude_config, launch_catalog),
    )
    _logger.info(
        "Claude terminal provider config resolved: session=%s configured=%s "
        "env_keys=%s api_key_helper_set=%s model_set=%s launch_model=%s",
        session_id,
        claude_config is not None,
        sorted(claude_config.env) if claude_config is not None else [],
        bool(claude_config.api_key_helper) if claude_config is not None else False,
        bool(claude_config.model) if claude_config is not None else False,
        launch_model,
        extra={"session_id": session_id},
    )

    async def prepare_terminal_launch(
        opted_out: bool | None,
    ) -> tuple[dict[str, str], Mapping[str, object], str, Callable[..., TerminalEnvSpec]]:
        """Load the terminal's startup configuration and retain its spec builder."""
        claude_auto_memory_env = await _claude_auto_memory_env(
            agent_spec, server_client, opted_out=opted_out
        )

        # Apply the per-harness startup command/args override from config
        # (``harness.claude-native.{command,args}`` in ~/.omnigent/config.yaml) so a
        # downstream integration can wrap this managed-host launch — e.g. a wrapper
        # sets ``command: my-wrapper`` + ``args: ["--"]`` to run
        # ``my-wrapper -- <augmented args>`` (the config args prepend, and augmentation
        # appends below, so the ``--`` stays first). Identity by default. This is
        # the same resolver the local-CLI native launch uses (see cli_native.py), so
        # both terminal-creation paths honour one config surface.
        from omnigent.config import load_effective_config  # noqa: FlagLocalImports
        from omnigent.harness_startup_config import (  # noqa: FlagLocalImports
            resolve_harness_command,
        )

        _harness_cfg = load_effective_config(workspace=workspace)
        launch_command = resolve_harness_command(
            "claude-native", default="claude", cfg=_harness_cfg
        )
        claude_terminal_env_unset = _claude_terminal_env_unset(claude_config)

        def claude_terminal_spec(
            args: Sequence[str], env: dict[str, str], **extra: Any
        ) -> TerminalEnvSpec:
            # Inherit the agent's os_env so its sandbox (e.g. ``type: none``),
            # egress_rules and env_passthrough are honoured. Without ``sandbox`` here
            # and ``parent_os_env`` at launch, launch_terminal falls back to
            # _default_sandbox_for_platform (linux_bwrap), overriding the YAML config.
            return TerminalEnvSpec(
                os_env=OSEnvSpec(
                    type="caller_process",
                    cwd=workspace,
                    sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
                ),
                command=launch_command,
                args=list(args),
                env=env,
                # Names to strip (see ``_claude_terminal_env_unset``). Dropping
                # ``DATABRICKS_CONFIG_PROFILE`` matters because Claude's MCP servers
                # inherit this env and several build ``WorkspaceClient`` without pinning
                # ``auth_type``: a set profile makes the SDK prefer that profile's cached
                # OAuth token over the MCP's explicit token, 400ing against the wrong
                # workspace. Claude itself ignores the var (routing is
                # ``ANTHROPIC_BASE_URL`` / ``apiKeyHelper``), so this affects only MCPs;
                # ones needing a specific profile must set it in their own per-MCP env.
                env_unset=claude_terminal_env_unset,
                **extra,
            )

        return claude_auto_memory_env, _harness_cfg, launch_command, claude_terminal_spec

    def claude_launch_window() -> int | None:
        # The labels come from the init envelope, or from the launch metadata's own read.
        claude_labels = (
            session_init.snapshot.labels if session_init is not None else launch_metadata.labels
        )
        return auto_compact_window_for_launch(
            claude_labels,
            requested_window=auto_compact_window,
            requested_off=auto_compact_disabled,
        )

    skip_initial_prompt = await _claude_legacy_prompt_consumed(
        server_client=server_client,
        session_id=session_id,
        terminal_launch_args=session_launch_args,
        has_prior_history=(
            session_external_id is not None
            or fork_source_external_id is not None
            or fork_carry_history
        ),
    )
    terminal_setup: (
        tuple[dict[str, str], Mapping[str, object], str, Callable[..., TerminalEnvSpec]] | None
    ) = None
    sandboxed_launch: _ClaudeTerminalLaunch | None = None
    # A sandboxed launch reads the memory choice first: the env it resolves depends on it.
    memory_opted_out = (
        await _session_memory_opted_out(agent_spec, server_client, session_id)
        if sandboxed
        else None
    )
    if sandboxed:
        # Resume and the terminal share this resolved launch context.
        from omnigent.harness_startup_config import resolve_harness_args

        terminal_setup = await prepare_terminal_launch(memory_opted_out)
        (
            claude_auto_memory_env,
            _harness_cfg,
            launch_command,
            claude_terminal_spec,
        ) = terminal_setup
        preview_args = _build_claude_native_base_args(
            reasoning_effort=session_effort,
            model_override=launch_model,
            terminal_launch_args=session_launch_args,
            skip_initial_prompt=skip_initial_prompt,
        )
        sandboxed_terminal_env = {
            **build_native_claude_terminal_env(
                claude_config,
                client_surface=resource_registry.client_surface(session_id),
                auto_compact_window=claude_launch_window(),
            ),
            **claude_terminal_relay_env(bridge_dir),
            **claude_auto_memory_env,
        }
        preview_spec = claude_terminal_spec(
            resolve_harness_args("claude-native", tuple(preview_args), cfg=_harness_cfg),
            sandboxed_terminal_env,
        )
        from omnigent.mcp_inheritance import resolve_mcp_inheritance

        terminal_policy = _claude_terminal_sandbox_policy(preview_spec, agent_os_env)
        launch_cwd = _claude_terminal_launch_cwd(preview_spec, agent_os_env, terminal_policy)
        launch_env, launch_env_resolved = _resolve_claude_terminal_launch_env(
            preview_spec,
            require_resolved=not resolve_mcp_inheritance("claude-native").inherit,
            sandbox_policy=terminal_policy,
        )
        # The pin writes the session's root record, so it runs off the loop like other settings.
        project_dir = await _run_claude_settings_step(
            functools.partial(
                _pin_sandboxed_claude_transcript_root,
                bridge_dir,
                preview_spec,
                agent_os_env,
                launch_cwd,
                launch_env,
                launch_env_resolved,
                terminal_policy,
            )
        )
        sandboxed_launch = _ClaudeTerminalLaunch(
            policy=terminal_policy,
            cwd=launch_cwd,
            env=launch_env,
            env_resolved=launch_env_resolved,
            terminal_env=sandboxed_terminal_env,
        )
        await prepare_resume(launch_workspace=launch_cwd, project_dir=project_dir)

    base_claude_args = _build_claude_native_base_args(
        reasoning_effort=session_effort,
        # Precedence: per-session ``/model`` override > agent-spec pin
        # (``executor.model``) > provider/ucode default. All three yield to an
        # explicit ``--model`` in the user's pass-through args (handled in the
        # helper).
        model_override=launch_model,
        terminal_launch_args=session_launch_args,
        resume_external_session_id=resume_external_session_id,
        skip_initial_prompt=skip_initial_prompt,
    )
    # Stale Default resumes deliberately leave model selection to the CLI.
    if claude_config is not None and claude_config.require_model and not defer_to_cli_default:
        base_claude_args = _merge_default_model_arg(base_claude_args, model=None, required=True)

    # Pass ``ap_server_url`` so ``build_hook_settings`` registers the
    # claude-native ``PermissionRequest`` command hook and writes
    # permission_hook.json. Without it, the hook is silently omitted and
    # approval prompts never reach the web UI on this host-spawned path.
    # ``bundle_dir`` / ``skills_filter`` (resolved by the caller, which
    # has the spec resolver) expose a bundle's ``skills/`` to Claude Code
    # via ``--plugin-dir`` — the CLI mirror of the SDK plugin wiring.
    # ``api_key_helper`` (ucode) registers Claude's gateway token command.
    # Gate natively spawned subagents (the Task/Agent tool): start the loopback
    # endpoint in the bridge dir the PreToolUse hook already discovers. Smart
    # Routing sessions only — a plain session would otherwise carry a loopback
    # server, a bearer token on disk and a hook subprocess on every spawn for a
    # verdict the server never routes. Claude routes spawns whether or not the
    # harness is auto-picked, so ``auto_harness`` is not required here.
    # Refuse a decline-mode launch before the routers start: they may be shared with a live
    # terminal.
    await asyncio.to_thread(check_project_mcp_consent, Path(workspace))
    reused_subagent_router, reused_turn_router = _registered_session_routers(session_id)
    subagent_router_dir, _subagent_router = _start_subagent_router_for_native_session(
        session_id,
        bridge_dir=bridge_dir,
        harness="claude-native",
        server_client=server_client,
        routing_enabled=launch_metadata.routing_enabled,
        auto_harness=launch_metadata.auto_harness,
    )
    # First-message model routing. Advertised in the same bridge dir the
    # ``UserPromptSubmit`` hook is pointed at (so the hook needs no env of its
    # own), and live before the terminal launches because the hook can fire on
    # the very first prompt the user types.
    _claude_turn_router = _start_turn_router_for_native_session(
        session_id,
        bridge_dir=bridge_dir,
        harness="claude-native",
        server_client=server_client,
        turn_routing=launch_metadata.turn_routing,
    )
    # A failed launch releases only the routers it started, not ones another terminal still uses.
    owned_subagent_router = (
        None if _subagent_router is reused_subagent_router else _subagent_router
    )
    owned_turn_router = None if _claude_turn_router is reused_turn_router else _claude_turn_router
    # Crash recovery for a blocked-but-never-replayed prompt is not wired here:
    # the pending record on disk is the seam if it ever is, and the recovery's
    # default readiness probe waits on a codex bridge thread.
    # Only an auto-harness session's spawns can be re-routed across harness
    # families, so only it needs the routed-spawn note and the pre-approval for
    # the three Omnigent tools that carry out the re-route. A pinned session's
    # argv must stay byte-identical.
    routed_spawn_note, routed_spawn_tools = _routed_spawn_launch_args(
        launch_metadata.auto_harness,
        router_started=subagent_router_dir is not None,
    )
    from omnigent.runner.journal_tools import (
        server_session_triggers_enabled,
        server_workflows_enabled,
    )

    if bundle_dir is None:
        # Reuse the bridge's owned directory across retries and terminal transfers.
        # Its dead-owner cleanup also reclaims these generated skill links.
        bundle_dir = bridge_dir / "skill-bundle"
    spec = _unwrap_resolved_spec(agent_spec)
    if not sandboxed:
        memory_opted_out = await _session_memory_opted_out(agent_spec, server_client, session_id)
    memory_guidance_task = _start_memory_guidance_prefetch(
        agent_spec,
        server_client,
        session_id,
        workspace=workspace,
        memory_suppressed=memory_opted_out is not False,
    )
    try:
        # Every fresh launch, a re-ensure after its pane exited included, links the
        # framework skills the server enables now and removes the ones it turned off.
        _ensure_orchestrator_skills_in_bundle(
            bundle_dir,
            _memory_skill_spec(agent_spec, memory_opted_out),
            workflows_enabled=(
                isinstance(spec, AgentSpec)
                and spec.tool_groups.journal
                and await server_workflows_enabled(server_client)
            ),
            session_triggers_enabled=(
                isinstance(spec, AgentSpec)
                and spec.tool_groups.scheduled_tasks
                and await server_session_triggers_enabled(server_client)
            ),
            session_skills=latest_session_skills(session_id),
        )
        if terminal_setup is None:
            terminal_setup = await prepare_terminal_launch(memory_opted_out)
        (
            claude_auto_memory_env,
            _harness_cfg,
            launch_command,
            claude_terminal_spec,
        ) = terminal_setup
        if ensure_comment_relay is not None and (
            memory_opted_out is not False
            or (spec is not None and spec.memory_preference_available)
        ):
            await ensure_comment_relay(
                session_id,
                explicit_bridge_dir=bridge_dir,
                memory_suppressed=memory_opted_out is not False,
            )
        from omnigent.harness_startup_config import resolve_harness_args

        # Resolve the wrapped launch's env and cwd before composing the instructions,
        # since the offer goes into them. Base args already give the wrapper's shape.
        # Only a top-level session is offered: a child's reply goes to its parent.
        claude_memory_import = None
        offer_claim: tuple[Path, dict[str, str]] | None = None
        if (
            memory_opted_out is False
            and _CLAUDE_AUTO_MEMORY_OFF_ENV in claude_auto_memory_env
            and not launch_metadata.has_parent
        ):
            if sandboxed_launch is not None:
                offer_env, offer_cwd = sandboxed_launch.env, sandboxed_launch.cwd
            else:
                offer_spec = claude_terminal_spec(
                    resolve_harness_args(
                        "claude-native", tuple(base_claude_args), cfg=_harness_cfg
                    ),
                    dict(claude_auto_memory_env),
                )
                offer_env = _claude_terminal_launch_env(offer_spec)
                try:
                    offer_cwd = _claude_terminal_launch_cwd(offer_spec, agent_os_env)
                except OmnigentError:
                    # The launch itself will refuse below; make no offer.
                    offer_cwd = None
            # A wrapper can unset or change the variable, leaving auto memory on.
            if offer_cwd is not None and offer_env.get(_CLAUDE_AUTO_MEMORY_OFF_ENV) == "1":
                claude_memory_import = await claude_memory_import_note(offer_cwd, offer_env)
                if claude_memory_import is not None:
                    offer_claim = (offer_cwd, offer_env)

        def release_offer() -> None:
            # A launch that fails never shows the offer, so a later launch makes it.
            if offer_claim is not None:
                release_claude_memory_import_offer(*offer_claim)

        claude_window = claude_launch_window()
    except BaseException:
        await _discard_memory_guidance_prefetch(memory_guidance_task)
        raise
    startup_instructions = await _native_startup_instructions(
        agent_spec,
        server_client,
        session_id,
        routed_spawn_note,
        claude_memory_import,
        workspace=workspace,
        memory_suppressed=memory_opted_out is not False,
        memory_guidance_task=memory_guidance_task,
    )
    given_project_instructions = latest_session_update_instructions(session_id)
    # A project config that changed since the check above can still refuse the launch here.
    try:
        # Settings writes are drained on cancellation so a retry's files are not overwritten.
        claude_args = await _run_claude_settings_step(
            functools.partial(
                augment_claude_args,
                base_claude_args,
                active_harnesses=runner_mcp_disabled_servers_active_harnesses(),
                # Strict MCP discovery runs once the wrapper's cwd and environment are known.
                defer_inherited_mcp_discovery=True,
                bridge_dir=bridge_dir,
                workspace=Path(workspace),
                ap_server_url=server_url,
                ap_auth_headers=_runner_headers,
                bundle_dir=bundle_dir,
                agent_name=agent_name,
                skills_filter=skills_filter,
                api_key_helper=claude_config.api_key_helper if claude_config is not None else None,
                model_overrides=claude_config.model_overrides
                if claude_config is not None
                else None,
                subagent_router_dir=subagent_router_dir,
                append_system_prompt=startup_instructions,
                allowed_tools=routed_spawn_tools,
                # The route-turn hook is registered only when this session can
                # actually route; otherwise every submit would pay its round trip.
                turn_routing=_claude_turn_router is not None,
            )
        )
    except BaseException as augment_error:
        release_offer()
        await _release_unowned_claude_launch_routers(
            session_id, owned_subagent_router, owned_turn_router, augment_error
        )
        raise
    skill_overlay = claude_agents_skill_overlay(bridge_dir)
    trusted_added_dirs = (skill_overlay,) if str(skill_overlay) in claude_args else ()

    launch_args = resolve_harness_args("claude-native", tuple(claude_args), cfg=_harness_cfg)
    # Validate the binary this terminal will actually spawn: ``launch_command``
    # already reflects the OMNIGENT_CLAUDE_PATH / config overrides, and a bare
    # name resolves against this process's inherited PATH (same lookup tmux's
    # pane shell and omnigent.inner.terminal perform). Mirrors
    # ``_preflight_local_tools`` on the local-CLI path.
    resolved_claude = resolve_cli_binary(launch_command)
    if resolved_claude is not None:
        try:
            validate_claude_hook_interpreter_compatibility(resolved_claude)
        except BaseException:
            release_offer()
            raise

    env_spec = claude_terminal_spec(
        launch_args,
        # Tool Search env plus model gateway env (ANTHROPIC_BASE_URL etc.) when
        # derived. Empty provider config still forces ENABLE_TOOL_SEARCH=true so
        # MCP schemas are loaded on demand.
        sandboxed_launch.terminal_env
        if sandboxed_launch is not None
        else {
            **build_native_claude_terminal_env(
                claude_config,
                client_surface=resource_registry.client_surface(session_id),
                auto_compact_window=claude_window,
            ),
            **claude_terminal_relay_env(bridge_dir),
            **claude_auto_memory_env,
        },
        scrollback=50000,
        # Keep the private tmux server alive if the `claude` CLI exits (e.g. a
        # sub-agent worker whose CLI exits right after rendering its prompt on
        # some hosts — #540). Without this, that exit reaps the server and every
        # later control command (send-keys / model / effort / interrupt / stop)
        # fails with "no server running", and the delegated message is silently
        # lost. With it, the dead pane persists (capturable for diagnostics) and
        # the watcher reports the exit deterministically via `#{pane_dead}`.
        keep_alive_after_exit=True,
    )
    # Seed trust and onboarding in the config selected by the terminal's launch environment.
    try:
        from omnigent.mcp_inheritance import resolve_mcp_inheritance
        from omnigent.server.feature_flags import Feature, resolve_feature_flags

        # Claude's launch env must be filtered by the pane's sandbox, as the pane is.
        if sandboxed_launch is None:
            terminal_policy = _claude_terminal_sandbox_policy(env_spec, agent_os_env)
            launch_cwd = _claude_terminal_launch_cwd(env_spec, agent_os_env, terminal_policy)
            launch_env, launch_env_resolved = _resolve_claude_terminal_launch_env(
                env_spec,
                require_resolved=not resolve_mcp_inheritance("claude-native").inherit,
                sandbox_policy=terminal_policy,
            )
        else:
            terminal_policy = sandboxed_launch.policy
            launch_cwd = sandboxed_launch.cwd
            launch_env = sandboxed_launch.env
            launch_env_resolved = sandboxed_launch.env_resolved
        wrapped_command = env_wrapper_command(
            env_spec.command or "",
            list(env_spec.args),
            _claude_terminal_pre_wrapper_env(env_spec, terminal_policy),
        )
        shell_launch_env = (
            launch_env
            if resolve_feature_flags().enabled(Feature.CLAUDE_EMPTY_STDIN_SHELL)
            and launch_env_resolved
            and (agent_os_env is None or agent_os_env.type == "caller_process")
            else None
        )
        if shell_launch_env is not None:
            apply_claude_launch_shell_settings(
                bridge_dir,
                env=shell_launch_env,
                cwd=launch_cwd,
                claude_args=wrapped_command[1] if wrapped_command is not None else env_spec.args,
            )
        apply_claude_launch_mcp_policy(
            bridge_dir,
            cwd=launch_cwd,
            env=launch_env,
            active_harnesses=runner_mcp_disabled_servers_active_harnesses(),
            claude_args=wrapped_command[1] if wrapped_command is not None else env_spec.args,
            launch_env_resolved=launch_env_resolved,
        )
        # The workspace scan in augment_claude_args may not cover where Claude starts.
        hides_cwd = env_wrapper_hides_launch_cwd(
            env_spec.command or "", env_spec.args, _claude_terminal_pre_wrapper_env(env_spec)
        )
        # The runner's environment sets the mode and the owner's records; the terminal's own config
        # (e.g. a CLAUDE_CONFIG_DIR wrapper) is one more approval source.
        declined_servers = await _run_claude_settings_step(
            functools.partial(
                decline_project_mcp_servers_in_settings,
                bridge_dir,
                None if hides_cwd else launch_cwd,
                terminal_env=launch_env,
            )
        )
        await _run_claude_settings_step(
            functools.partial(
                ensure_claude_workspace_trusted,
                launch_cwd,
                env=launch_env,
                added_dirs=trusted_added_dirs,
            )
        )
    except BaseException as seed_error:
        release_offer()
        # No forwarder owns the routers yet, so release the ones this launch started.
        await _release_unowned_claude_launch_routers(
            session_id, owned_subagent_router, owned_turn_router, seed_error
        )
        raise
    if declined_servers:
        # Off the launch path: the POST has a 30 s timeout, and the terminal does not need it to
        # start.
        notice = asyncio.create_task(
            _post_claude_project_mcp_notice(
                session_id=session_id,
                server_client=server_client,
                names=list(declined_servers),
                workspace=launch_cwd,
            )
        )
        _PROJECT_MCP_NOTICE_TASKS.add(notice)
        notice.add_done_callback(_PROJECT_MCP_NOTICE_TASKS.discard)
    try:
        from omnigent.harnesses.claude_native.mcp_controls import record_mcp_launch_context

        record_mcp_launch_context(bridge_dir, cwd=launch_cwd, env=launch_env)
    except OSError:
        # Only the /mcp panel's enable/disable state depends on it.
        _logger.warning(
            "Could not record Claude's MCP launch context: session=%s",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
    _logger.info(
        "Claude terminal tmux launch requested: session=%s command=%s args_count=%d "
        "env_keys=%s cwd=%s scrollback=%d",
        session_id,
        env_spec.command,
        len(env_spec.args),
        sorted(env_spec.env),
        workspace,
        env_spec.scrollback,
        extra={"session_id": session_id},
    )
    from omnigent.harnesses.claude_native.caller_settings import (
        claude_settings_args_start,
        prepare_claude_caller_settings,
    )

    settings_start = claude_settings_args_start(
        env_spec.command or "",
        list(env_spec.args),
        len(launch_args) - len(claude_args),
        _claude_terminal_pre_wrapper_env(env_spec, terminal_policy),
        selected_command=launch_command,
    )

    async def prepare_settings(instance: TerminalInstance) -> None:
        await prepare_claude_caller_settings(
            instance,
            bridge_dir=bridge_dir,
            args_start=settings_start,
            active_harnesses=runner_mcp_disabled_servers_active_harnesses(),
            selected_command=launch_command,
            shell_launch_env=shell_launch_env,
        )

    timings.mark("prepare_terminal")
    try:
        terminal_view = await resource_registry.launch_required_terminal(
            session_id=session_id,
            terminal_name="claude",
            session_key="main",
            spec=env_spec,
            parent_os_env=agent_os_env,
            # Mark this as the claude-native agent terminal so its pane
            # activity drives the session's PTY-derived working status.
            resource_role=CLAUDE_NATIVE_TERMINAL_ROLE,
            prepare_terminal=prepare_settings,
        )
    except (Exception, asyncio.CancelledError) as launch_error:
        release_offer()
        # Preserve the original failure even if diagnostic cleanup is cancelled.
        if not isinstance(launch_error, asyncio.CancelledError):
            _logger.exception(
                "Claude terminal tmux launch failed: session=%s elapsed_ms=%.0f",
                session_id,
                (time.monotonic() - started_at) * 1000,
                extra={"session_id": session_id},
            )
        from omnigent.harnesses.claude_native.diagnostics import ClaudeDebugLogFollower

        with contextlib.suppress(Exception):
            await asyncio.to_thread(ClaudeDebugLogFollower(bridge_dir).close, session_id)
        raise
    # Recorded before the barrier await, so a cancelled launch keeps its record.
    remember_given_instructions(session_id, given_project_instructions)
    # Older in-flight publications to this bridge are skipped, so none can land after the launch.
    await to_thread_joined(
        advance_publication_barrier,
        bridge_dir,
        publication=claim_instructions_publication(),
    )
    timings.mark("tmux_launch")
    if reset_pick_after_launch:
        await _clear_session_model_override(session_id, server_client)
    # Surface the terminal on the live SSE stream so an already-connected
    # web UI enables the Terminal toggle immediately. The required-terminal
    # launch helper registers the resource and starts the activity watcher but
    # does not publish; the tool / REST launch paths emit this same event via
    # _emit_terminal_resource_event. Without it, this auto-created terminal
    # is only discovered on reconnect (snapshot-on-connect), so the toggle
    # stays gray until the user refreshes.
    from omnigent.entities.session_resources import session_resource_view_to_dict

    terminal_payload = session_resource_view_to_dict(terminal_view)
    terminal_metadata = terminal_payload.get("metadata")
    if not isinstance(terminal_metadata, dict):
        terminal_metadata = {}
    _logger.info(
        "Claude terminal tmux launch returned: session=%s terminal_id=%s running=%s "
        "tmux_socket=%s tmux_target=%s elapsed_ms=%.0f",
        session_id,
        terminal_payload.get("id"),
        terminal_metadata.get("running"),
        terminal_metadata.get("tmux_socket"),
        terminal_metadata.get("tmux_target"),
        (time.monotonic() - started_at) * 1000,
        # Stage split of this launch, to find which step dominates startup.
        extra=debug_event(
            "claude_terminal_launched",
            session_id=session_id,
            terminal_id=terminal_payload.get("id"),
            **timings.attributes(),
        ),
    )

    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": terminal_payload,
        },
    )
    _publish_tmux_target_for_bridge(
        resource_registry=resource_registry,
        session_id=session_id,
        # Use the SAME bridge id the dir was prepared under (``bridge_id``,
        # which is the "-cleared" fork for a /clear-superseded resume, else
        # session_id). Hardcoding session_id here would write tmux.json into
        # D(session_id) while the executor + forwarder read D(bridge_id) — the
        # "tmux target not advertised yet" mismatch on a resumed old session.
        bridge_id=bridge_id,
        terminal_name="claude",
        session_key="main",
    )
    from omnigent.harnesses.claude_native.bridge import _claude_prompt_rendered

    _schedule_terminal_interactive_observer(
        session_id=session_id,
        resource_registry=resource_registry,
        terminal_name="claude",
        session_key="main",
        harness="claude-native",
        readiness_signal="claude_composer",
        is_interactive=_claude_prompt_rendered,
    )
    _logger.info(
        "Claude terminal tmux target published: session=%s bridge_id=%s",
        session_id,
        bridge_id,
        extra={"session_id": session_id},
    )

    # Start the transcript forwarder so Claude's responses flow
    # back to the Omnigent server. Normally the CLI client runs this,
    # but for host-spawned sessions there is no CLI. Reuses the
    # ``server_url`` + auth computed above; ``auth`` refreshes the
    # bearer token per request so forwarding outlives token expiry.
    #
    # ``start_at_end`` must be ``True`` on resume: when
    # ``resume_external_session_id`` is set we launched Claude with
    # ``--resume`` over a transcript synthesized from AP's committed
    # history (see ``_ensure_local_claude_resume_transcript`` above), so
    # offset 0 already holds every item Omnigent has. Starting the forwarder at
    # offset 0 would re-post the whole transcript as new external
    # conversation items — there is no server-side dedup — duplicating the
    # visible history on every resume. A genuinely fresh
    # session (no ``--resume``) starts with an empty transcript, so
    # ``False`` correctly forwards everything from the beginning. This
    # mirrors the CLI client's ``prepared.cold_resumed`` handling in
    # ``claude_native.py``.
    from omnigent.harnesses.claude_native.forwarder import supervise_forwarder

    async def _supervise_bridge() -> None:
        hook_auth_task = (
            asyncio.create_task(
                _refresh_claude_permission_hook_auth(
                    bridge_dir=bridge_dir,
                    server_url=server_url,
                    auth_token_factory=_auth_factory,
                ),
                name=f"claude-hook-auth-{session_id}",
            )
            if _auth_factory is not None
            else None
        )
        try:
            await supervise_forwarder(
                base_url=server_url,
                headers=_runner_headers,
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                start_at_end=resume_external_session_id is not None,
                start_at_offset=resume_prefix_bytes,
                auth=_runner_auth,
                event_dispatcher=event_dispatcher,
            )
        finally:
            if hook_auth_task is not None:
                hook_auth_task.cancel()
                await asyncio.gather(hook_auth_task, return_exceptions=True)
            await _shutdown_session_router_async(session_id, _subagent_router)
            await _shutdown_session_turn_router_async(session_id, _claude_turn_router)

    _forwarder_task = asyncio.create_task(
        _supervise_bridge(),
        name=f"claude-forwarder-{session_id}",
    )
    _register_auto_forwarder_task(session_id, _forwarder_task)
    _logger.info(
        "Auto-created claude terminal + forwarder for session %s; "
        "forwarder_task=%s elapsed_ms=%.0f",
        session_id,
        _forwarder_task.get_name(),
        (time.monotonic() - started_at) * 1000,
    )
    return terminal_view


async def _auto_create_repl_terminal(
    session_id: str,
    resource_registry: SessionResourceRegistry,
    publish_event: Callable[[str, _JsonObject], None],
    *,
    server_client: httpx.AsyncClient,
    agent_spec: AgentSpec | ResolvedSpec | None = None,
) -> SessionResourceView:
    """
    Auto-create an Omnigent REPL terminal for a runner-hosted SDK session.

    Called when the runner receives a non-native (SDK-harness) top-level
    session via ``POST /v1/sessions`` and no REPL terminal exists yet. The
    terminal hosts the framework's own TUI (``omnigent attach
    <session_id> --server <url>``) in a tmux pane, exposed through the
    standard terminal-attach WebSocket so the web UI embeds it exactly
    like the claude-/codex-native terminals — with the Omnigent REPL as
    the TUI.

    The REPL is a pure co-drive client: it joins the live session over
    HTTP+SSE and dispatches turns to this runner, so the web chat view and
    the embedded terminal stay in sync. The tmux command is deferred until
    the first client attaches (``tmux_start_on_attach``): a session whose
    terminal is never opened pays only for an idle tmux pane, and by first
    attach the session is fully live (``omnigent attach`` fails loud on a
    non-live session) with the REPL sized to the real attached terminal.

    Auth parity with the native terminals: the spawned ``omnigent
    attach`` resolves credentials for ``--server`` the same way a
    user-launched CLI does (``OMNIGENT_REMOTE_AUTH_TOKEN`` env → stored
    OIDC token from ``omnigent login`` → ``~/.databrickscfg``), which
    holds because the runner lives on the user's machine.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :param resource_registry: Session resource registry for launching the
        terminal.
    :param publish_event: The runner's per-session SSE emitter,
        ``(session_id, event_dict) -> None``, used to surface the new
        terminal on the live stream so the web UI's Terminal pill enables
        without a refresh.
    :param server_client: Omnigent server client used to stamp the
        ``omnigent.ui: terminal`` presentation label that makes the web
        UI show the Chat/Terminal toggle.
    :returns: The launched terminal's :class:`SessionResourceView`.
    """
    from omnigent._wrapper_labels import UI_MODE_LABEL_KEY, UI_MODE_TERMINAL_VALUE
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec

    started_at = time.monotonic()
    workspace = _runner_workspace_dir()
    server_url = os.environ.get("RUNNER_SERVER_URL", "http://localhost:6767")
    # Inherit the agent's os_env so its sandbox (e.g. ``type: none``) is honoured;
    # without sandbox= here and parent_os_env below, launch_terminal falls back to
    # _default_sandbox_for_platform (linux_bwrap), which fails in a hardened
    # container. Mirrors the #175 fix on the codex/claude auto-create paths.
    agent_os_env = _agent_os_env_from_spec(agent_spec)
    env_spec = TerminalEnvSpec(
        os_env=OSEnvSpec(
            type="caller_process",
            cwd=workspace,
            sandbox=(agent_os_env.sandbox if agent_os_env is not None else None),
        ),
        # The runner's interpreter is the venv with omnigent installed;
        # ``python -m omnigent`` avoids depending on the console script
        # being on the tmux pane's PATH.
        command=sys.executable,
        args=["-m", "omnigent", "attach", session_id, "--server", server_url],
        scrollback=50000,
        # Defer the REPL process until the first web client attaches (see
        # docstring): no cost for never-opened terminals, and the REPL
        # starts against the real attached terminal size.
        tmux_start_on_attach=True,
    )
    terminal_view = await resource_registry.launch_auxiliary_terminal(
        session_id=session_id,
        terminal_name=_REPL_TERMINAL_NAME,
        session_key=_REPL_TERMINAL_SESSION_KEY,
        spec=env_spec,
        parent_os_env=agent_os_env,
        # Runner-private marker the attach WebSocket uses to recreate
        # this terminal when its tmux session has died (the REPL exited
        # or crashed) instead of rejecting the attach.
        resource_role=OMNIGENT_REPL_TERMINAL_ROLE,
    )
    # Stamp the presentation label that gates the web UI's Chat/Terminal
    # pill (web TerminalFirstContext). Stamped here — not at session
    # creation — so only sessions whose runner actually hosts a REPL
    # terminal get the toggle; in-process (runner-less) sessions never
    # show a dead pill. The ``omnigent.wrapper`` label is deliberately
    # NOT set: these sessions stay chat-first, the terminal is a
    # secondary view.
    try:
        await server_client.patch(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
            json={"labels": {UI_MODE_LABEL_KEY: UI_MODE_TERMINAL_VALUE}},
            params={"include_usage": "false"},
        )
    except httpx.HTTPError:
        _logger.warning(
            "Could not stamp %s label for %s; the web Terminal toggle may not appear",
            UI_MODE_LABEL_KEY,
            session_id,
        )
    # Surface the terminal on the live SSE stream so an already-connected
    # web UI enables the Terminal toggle immediately (the auxiliary-terminal
    # launch helper registers the resource but does not publish — mirrors the
    # claude-native auto-create path).
    from omnigent.entities.session_resources import session_resource_view_to_dict

    terminal_payload = session_resource_view_to_dict(terminal_view)
    publish_event(
        session_id,
        {
            "type": "session.resource.created",
            "resource": terminal_payload,
        },
    )
    _logger.info(
        "Auto-created omnigent REPL terminal for session %s: terminal_id=%s "
        "server_url=%s elapsed_ms=%.0f",
        session_id,
        terminal_payload.get("id"),
        server_url,
        (time.monotonic() - started_at) * 1000,
    )
    return terminal_view


async def _delete_native_bridge_dirs(
    *,
    server_client: httpx.AsyncClient | None,
    session_id: str,
) -> None:
    """
    Remove native-harness bridge directories and attachment caches for a session.

    Each native harness keeps a per-conversation bridge dir under
    ``/tmp/omnigent-<uid>/<harness>-native/<digest>`` (some use ``~/.omnigent``)
    holding a bridge token / auth secret + MCP config — secret material. Closing
    the pane does not remove it, so without this they accumulate even on a clean
    session delete (issue #1350). We don't know which harness this session used,
    so check every candidate dir for all 11 native families
    (antigravity/claude/codex/cursor/goose/hermes/kimi/kiro/opencode/pi/qwen);
    the per-target ``FileNotFoundError`` swallow makes wrong-harness / already-gone
    cases a no-op, while other ``OSError``s are logged at debug rather than hidden.
    Antigravity/claude/codex/opencode bridge ids can be rotated via a session
    label, so resolve those too and check which session their records serve;
    the remaining families key purely on *session_id*.

    :param server_client: Omnigent server client used to resolve rotated bridge
        id labels. ``None`` skips label resolution (session_id keys only).
    :param session_id: Omnigent session/conversation id, e.g. ``"conv_abc123"``.
    """
    from omnigent.harnesses.antigravity_native.bridge import (
        ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
    )
    from omnigent.harnesses.antigravity_native.bridge import (
        bridge_dir_for_bridge_id as antigravity_bridge_dir,
    )
    from omnigent.harnesses.claude_native.bridge import (
        BRIDGE_ID_LABEL_KEY,
    )
    from omnigent.harnesses.claude_native.bridge import (
        bridge_dir_for_bridge_id as claude_bridge_dir,
    )
    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
    )
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id as codex_bridge_dir,
    )
    from omnigent.harnesses.cursor_native.bridge import (
        bridge_dir_for_session_id as cursor_bridge_dir,
    )
    from omnigent.harnesses.goose_native.bridge import (
        bridge_dir_for_session_id as goose_bridge_dir,
    )
    from omnigent.harnesses.hermes_native.bridge import (
        bridge_dir_for_session_id as hermes_bridge_dir,
    )
    from omnigent.harnesses.kimi_native.bridge import (
        bridge_dir_for_session_id as kimi_bridge_dir,
    )
    from omnigent.harnesses.kiro_native.bridge import (
        bridge_dir_for_session_id as kiro_bridge_dir,
    )
    from omnigent.harnesses.opencode_native.bridge import (
        OPENCODE_NATIVE_BRIDGE_ID_LABEL_KEY,
    )
    from omnigent.harnesses.opencode_native.bridge import (
        bridge_dir_for_bridge_id as opencode_bridge_dir,
    )
    from omnigent.harnesses.pi_native.bridge import (
        bridge_dir_for_session_id as pi_bridge_dir,
    )
    from omnigent.harnesses.qwen_native.bridge import (
        bridge_dir_for_session_id as qwen_bridge_dir,
    )
    from omnigent.inner.native_attachments import attachment_cache_dir
    from omnigent.native.native_bridge_common import (
        bridge_dir_preparation_lock,
        bridge_serves_session,
    )

    labels: dict[str, str] = {}
    if server_client is not None:
        labels = await _session_labels_for_runner_spawn(
            server_client=server_client,
            session_id=session_id,
        )

    labelled = (
        (
            ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
            antigravity_bridge_dir,
            "state.json",
            ("session_id",),
        ),
        (
            BRIDGE_ID_LABEL_KEY,
            claude_bridge_dir,
            "bridge.json",
            ("active_session_id", "conversation_id"),
        ),
        (CODEX_NATIVE_BRIDGE_ID_LABEL_KEY, codex_bridge_dir, "state.json", ("session_id",)),
        (OPENCODE_NATIVE_BRIDGE_ID_LABEL_KEY, opencode_bridge_dir, "state.json", ("session_id",)),
    )
    ownership: dict[Path, tuple[str, tuple[str, ...], tuple[Path, ...]]] = {
        directory: (record, session_keys, (bridge_dir(session_id),))
        for label_key, bridge_dir, record, session_keys in labelled
        for directory in {bridge_dir(labels.get(label_key) or session_id), bridge_dir(session_id)}
    }
    other_targets = {
        cursor_bridge_dir(session_id),
        goose_bridge_dir(session_id),
        hermes_bridge_dir(session_id),
        kimi_bridge_dir(session_id),
        kiro_bridge_dir(session_id),
        pi_bridge_dir(session_id),
        qwen_bridge_dir(session_id),
    }
    ownership.update(
        (target, ("state.json", ("active_session_id", "conversation_id", "session_id"), (target,)))
        for target in other_targets
    )

    def remove_target(target: Path) -> None:
        try:
            cache_dir = attachment_cache_dir(target)
            if not target.exists() and not cache_dir.exists():
                return
            record, session_keys, own_dirs = ownership[target]
            with bridge_dir_preparation_lock(target):
                # Recheck ownership against shared-key preparation and Claude handoff.
                if target.exists() and not bridge_serves_session(
                    target,
                    session_id,
                    record=record,
                    session_keys=session_keys,
                    own_dirs=own_dirs,
                ):
                    return
                if target.exists():
                    shutil.rmtree(target, ignore_errors=False)
                # Shared-key preparation and Claude handoff cannot publish a new
                # owner under this lock, so an absent bridge's cache is safe to remove.
                shutil.rmtree(cache_dir, ignore_errors=False)
        except FileNotFoundError:
            pass
        except OSError as exc:
            _logger.debug(
                "Failed to remove native session directory %s for session %s: %s",
                target,
                session_id,
                exc,
            )

    for target in ownership:
        await asyncio.to_thread(remove_target, target)


async def _claude_native_bridge_id_for_session(
    *,
    server_client: httpx.AsyncClient,
    session_id: str,
    session_labels: Mapping[str, str] | None = None,
) -> str:
    """Resolve the bridge id label for a Claude-native session.

    :param server_client: Omnigent server client used to fetch the session
        snapshot.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``.
    :param session_labels: Labels supplied by the initialization envelope.
        ``None`` selects the legacy labels callback.
    :returns: Opaque bridge id from
        ``omnigent.claude_native.bridge_id`` when present, otherwise
        *session_id* for legacy single-session bridges.
    """
    from omnigent.harnesses.claude_native.bridge import BRIDGE_ID_LABEL_KEY

    labels = (
        session_labels
        if session_labels is not None
        else await _session_labels_for_runner_spawn(
            server_client=server_client,
            session_id=session_id,
        )
    )
    bridge_id = labels.get(BRIDGE_ID_LABEL_KEY)
    if isinstance(bridge_id, str) and bridge_id:
        return bridge_id
    return session_id


async def _claude_native_bridge_id_with_optional_labels(
    *,
    server_client: httpx.AsyncClient,
    session_id: str,
    session_labels: Mapping[str, str] | None,
) -> str:
    """Preserve the exact legacy helper call when no envelope labels exist."""
    if session_labels is None:
        return await _claude_native_bridge_id_for_session(
            server_client=server_client,
            session_id=session_id,
        )
    return await _claude_native_bridge_id_for_session(
        server_client=server_client,
        session_id=session_id,
        session_labels=session_labels,
    )


def _typed_spawn_env(value: object) -> dict[str, str]:
    """Validate a dynamically resolved native spawn-env hook result."""
    if not isinstance(value, Mapping) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise TypeError("native spawn-env builder must return a string mapping")
    return dict(value)


async def _resolve_native_spawn_env(
    harness_name: str,
    session_id: str,
    *,
    server_client: httpx.AsyncClient,
    optional_labels: Mapping[str, str] | None,
) -> dict[str, str] | None:
    """Build the spawn env for a native harness through the provider seam.

    Replaces the per-harness ``if harness_name == "<x>-native"`` spawn-env
    dispatch: resolves the harness's ``spawn_env_builder`` from the registry and
    supplies the bridge id the way that harness needs it.

    Three shapes: *bare* builders take only the session id; *label* builders
    (codex/opencode/antigravity) take ``bridge_id=`` read from a session label
    named by ``provider.bridge_id_label_key``; and two specials — claude
    (bridge id via a runner helper with a server-side fallback) and hermes
    (writes its policy-hook config before building).

    :param harness_name: Harness id, e.g. ``"codex-native"``.
    :param session_id: Omnigent conversation id.
    :param server_client: Runner's client to the Omnigent server, for label reads.
    :param optional_labels: Envelope labels already in hand, preferred over a
        fresh fetch for every label-backed native provider, or ``None``.
    :returns: The spawn env mapping, or ``None`` when *harness_name* is not a
        native harness with a registered spawn-env builder (caller keeps its
        existing ``spawn_env``).
    """
    agent = native_coding_agent_for_harness(harness_name)
    if agent is None:
        return None
    provider = native_provider_for_key(agent.key)
    if provider is None or provider.spawn_env_builder is None:
        return None
    builder = resolve_hook(provider, "spawn_env_builder")
    if builder is None:
        return None

    if agent.key == "claude":
        bridge_id = await _claude_native_bridge_id_with_optional_labels(
            server_client=server_client,
            session_id=session_id,
            session_labels=optional_labels,
        )
        return _typed_spawn_env(builder(session_id, bridge_id=bridge_id))

    if agent.key == "hermes":
        from omnigent.harnesses.hermes_native.bridge import (
            bridge_dir_for_session_id,
            write_policy_hook_config,
        )

        server_url = os.environ.get("RUNNER_SERVER_URL", "http://localhost:6767").rstrip("/")
        await _write_native_policy_hook(
            lambda: write_policy_hook_config(
                bridge_dir_for_session_id(session_id), server_url, session_id
            )
        )
        return _typed_spawn_env(builder(session_id))

    if provider.bridge_id_label_key is not None:
        labels = (
            optional_labels
            if optional_labels is not None
            else await _session_labels_for_runner_spawn(
                server_client=server_client,
                session_id=session_id,
            )
        )
        env = _typed_spawn_env(
            builder(session_id, bridge_id=labels.get(provider.bridge_id_label_key))
        )
        if agent.key == "codex" and provider.bridge_id_label_key not in labels:
            from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_DIR_ENV_VAR

            # When the label is unavailable, keep the executor on the directory
            # this runner launched into.
            env[CODEX_NATIVE_BRIDGE_DIR_ENV_VAR] = str(codex_native_bridge_dir(session_id))
        return env

    return _typed_spawn_env(builder(session_id))


@dataclasses.dataclass(frozen=True)
class NativeLaunchContext:
    """Inputs a native harness's terminal builder may need at launch.

    One flat context passed to every ``_launch_<x>`` adapter so the launch
    dispatch can be uniform. Each adapter reads only the subset its
    ``_auto_create_<x>_terminal`` builder accepts; fields it doesn't use stay at
    their defaults. The claude-only callables (``auth_token_factory`` etc.) are
    per-session closures built by the runner and carried here rather than
    decomposed, since claude's adapter is their only reader.
    """

    session_id: str
    resource_registry: SessionResourceRegistry
    publish_event: Callable[[str, _JsonObject], None]
    server_client: httpx.AsyncClient | None = None
    event_dispatcher: RunnerEventDispatcher | None = None
    ensure_comment_relay: _EnsureCommentRelay | None = None
    agent_spec: AgentSpec | ResolvedSpec | None = None
    bundle_dir: Path | None = None
    skills_filter: str | list[str] = "all"
    agent_name: str | None = None
    session_init: RunnerSessionInitEnvelope | None = None
    auth_token_factory: Callable[[], str | None] | None = None
    resolve_launch_config: Callable[[], Awaitable[ClaudeNativeUcodeConfig | None]] | None = None
    record_launch_config: Callable[[str, ClaudeNativeUcodeConfig | None], None] | None = None
    rebind_bridge: Callable[[str, str], Awaitable[None]] | None = None
    # The window the server resolved for an ensure, when it sent one.
    auto_compact_window: int | None = None
    # Set when the server says Factory's window is off, so no stored label applies.
    auto_compact_disabled: bool = False


@dataclasses.dataclass(frozen=True)
class PreLaunchResult:
    """Outcome of a harness-specific pre-launch check (see the special arms).

    :param skip: When ``True``, do not auto-create (e.g. a sibling session's
        terminal is transferring in).
    :param force_recreate: When ``True``, tear down the session's terminals
        (``cleanup_conversation``, which is session-wide, not just this harness's
        terminal) and recreate — e.g. claude rebuild after an in-place agent
        switch. Mirrors the original claude arm's teardown scope.
    :param needs_terminal: When ``False``, skip auto-create because the session
        snapshot said a runner terminal is not needed (codex/antigravity).
    """

    skip: bool = False
    force_recreate: bool = False
    needs_terminal: bool = True


async def _launch_pi(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the pi-native terminal from a launch context."""
    return await _auto_create_pi_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        agent_spec=ctx.agent_spec,
        ensure_comment_relay=ctx.ensure_comment_relay,
    )


async def _launch_copilot(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the copilot-native terminal from a launch context."""
    return await _auto_create_copilot_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_genie(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the genie-native terminal from a launch context."""
    return await _auto_create_genie_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_cursor(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the cursor-native terminal from a launch context."""
    return await _auto_create_cursor_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_kiro(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the kiro-native terminal from a launch context."""
    return await _auto_create_kiro_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_devin(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the devin-native terminal from a launch context."""
    return await _auto_create_devin_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_opencode(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the opencode-native terminal from a launch context."""
    return await _auto_create_opencode_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        agent_spec=ctx.agent_spec,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
    )


async def _launch_goose(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the goose-native terminal from a launch context."""
    return await _auto_create_goose_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_hermes(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the hermes-native terminal from a launch context."""
    return await _auto_create_hermes_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_qwen(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the qwen-native terminal from a launch context."""
    return await _auto_create_qwen_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_kimi(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the kimi-native terminal from a launch context."""
    return await _auto_create_kimi_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_codex(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the codex-native terminal from a launch context.

    A resume refused because another app-server still writes the thread (a
    replaced runner's launch racing this one) is retried once: the retry's
    same-session cleanup reaps that app-server before resuming again.
    """
    from omnigent.harnesses.codex_native.app_server import (
        codex_launch_listing_scope,
        is_active_writer_error,
    )

    async def launch() -> SessionResourceView:
        return await _auto_create_codex_terminal(
            ctx.session_id,
            ctx.resource_registry,
            ctx.publish_event,
            bundle_dir=ctx.bundle_dir,
            skills_filter=ctx.skills_filter,
            agent_spec=ctx.agent_spec,
            server_client=ctx.server_client,
            session_init=ctx.session_init,
            ensure_comment_relay=ctx.ensure_comment_relay,
            auto_compact_window=ctx.auto_compact_window,
            auto_compact_disabled=ctx.auto_compact_disabled,
        )

    # One launch, retry included, asks each workspace for its model list at most once.
    with codex_launch_listing_scope():
        try:
            return await launch()
        except Exception as exc:
            if not is_active_writer_error(exc):
                raise
            _logger.warning(
                "Codex thread for session=%s still has another writer; reaping it and retrying",
                ctx.session_id,
            )
            return await launch()


async def _launch_antigravity(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the antigravity-native terminal from a launch context."""
    return await _auto_create_antigravity_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        agent_spec=ctx.agent_spec,
    )


async def _launch_claude(ctx: NativeLaunchContext) -> SessionResourceView:
    """Adapter: build the claude-native terminal from a launch context.

    ``server_client`` is required by the builder; the claude launch arm always
    binds one. Raise explicitly (rather than ``assert``, which ``-O`` strips) so
    a future caller that forgets gets a clear error instead of a ``None`` deref.
    """
    if ctx.server_client is None:
        raise ValueError("claude-native launch requires a bound server_client")
    view = await _auto_create_claude_terminal(
        ctx.session_id,
        ctx.resource_registry,
        ctx.publish_event,
        server_client=ctx.server_client,
        ensure_comment_relay=ctx.ensure_comment_relay,
        event_dispatcher=ctx.event_dispatcher,
        bundle_dir=ctx.bundle_dir,
        agent_name=ctx.agent_name,
        agent_spec=ctx.agent_spec,
        skills_filter=ctx.skills_filter,
        session_init=ctx.session_init,
        auto_compact_window=ctx.auto_compact_window,
        auto_compact_disabled=ctx.auto_compact_disabled,
        auth_token_factory=ctx.auth_token_factory,
        resolve_launch_config=ctx.resolve_launch_config,
        record_launch_config=ctx.record_launch_config,
        rebind_bridge=ctx.rebind_bridge,
    )
    _start_claude_relay_after_launch(ctx)
    return view


def _start_claude_relay_after_launch(ctx: NativeLaunchContext) -> None:
    """Start the session's tool relay in the background after a Claude launch.

    An idle reap closes the relay with the pane, and a pane re-created from the
    Terminal view gets no turn to start it again. A relay already serving the
    session is reused, so the start that session creation also runs is harmless.

    :param ctx: The launch context the terminal was built from.
    :returns: None.
    """
    ensure_comment_relay = ctx.ensure_comment_relay
    if ensure_comment_relay is None:
        return
    session_id = ctx.session_id
    labels = ctx.session_init.snapshot.labels if ctx.session_init is not None else None

    async def _start() -> None:
        try:
            await ensure_comment_relay(session_id, session_labels=labels)
        except Exception:
            _logger.exception(
                "Failed to start comment relay for %s",
                session_id,
                extra={"session_id": session_id},
            )

    task = asyncio.create_task(_start(), name=f"claude-comment-relay:{session_id}")
    _CLAUDE_RELAY_START_TASKS.add(task)
    task.add_done_callback(_CLAUDE_RELAY_START_TASKS.discard)


async def _launch_native_terminal(
    harness_name: str,
    ctx: NativeLaunchContext,
    *,
    ensure_locks: MutableMapping[str, asyncio.Lock],
    pre_launch: Callable[[bool], Awaitable[PreLaunchResult]] | None = None,
    resolve_agent_spec: (Callable[[], Awaitable[AgentSpec | ResolvedSpec | None]] | None) = None,
    build_context: Callable[[NativeLaunchContext], Awaitable[NativeLaunchContext]] | None = None,
    reraise: bool = False,
) -> bool | None:
    """Auto-create a native harness terminal through the provider seam.

    Replaces the per-harness ``if harness_name == "<x>-native"`` launch arms:
    resolves ``provider.auto_create_terminal`` from the registry and runs the
    shared lock / existence-check / pending-event / error-event mechanics every
    arm shared.

    The special arms' ``has_terminal``-dependent pre-call checks (claude rebuild
    + transfer-inbound, codex/antigravity needs-terminal) run in *pre_launch*,
    invoked inside the lock with the computed ``has_terminal`` so it sees the
    same state the inline arms did. Context enrichment that must happen only on
    create (claude's bundle_dir / agent_name / skills, codex's bundle_dir) runs
    in *build_context*; the simpler uniform arms use *resolve_agent_spec* to fill
    just ``agent_spec``. Both run inside the create block, so their work (and
    error semantics) is skipped when a terminal already exists.

    :param harness_name: Harness id, e.g. ``"pi-native"``.
    :param ctx: Launch inputs; the resolved adapter reads the subset it needs.
    :param ensure_locks: Per-harness ``{session_id: Lock}`` map owned by the
        runner (kept there so session cleanup can pop the lock by name).
    :param pre_launch: Optional async callback ``(has_terminal) -> PreLaunchResult``
        run inside the lock to decide skip / force_recreate / needs_terminal.
    :param resolve_agent_spec: Optional async callback that resolves the session
        agent spec, invoked once inside the create block; the result replaces
        ``ctx.agent_spec``. Its exceptions surface as terminal-start errors (a
        resolver that tolerates ``OmnigentError`` must swallow it and return
        ``None``). Mutually exclusive with *build_context*.
    :param build_context: Optional async callback that returns the fully enriched
        context, invoked once inside the create block (for arms that resolve more
        than ``agent_spec``). Mutually exclusive with *resolve_agent_spec*.
    :param reraise: When ``True``, a builder failure re-raises after publishing
        the pending-off event instead of publishing a start-error event — used by
        the turn-path opencode cold-boot, which converts failure to an HTTP 503.
    :returns: ``True`` when a terminal exists or was created, ``False`` when
        creation failed or was skipped, or ``None`` when *harness_name* is not a
        native harness with a launch adapter (caller handles it another way).
    """
    agent = native_coding_agent_for_harness(harness_name)
    if agent is None:
        return None
    provider = native_provider_for_key(agent.key)
    if provider is None:
        return None

    lock = ensure_locks.setdefault(ctx.session_id, asyncio.Lock())
    async with lock:
        registry = ctx.resource_registry.terminal_registry
        has_terminal = (
            registry is not None
            and registry.get(ctx.session_id, agent.terminal_name, "main") is not None
        )
        decision = await pre_launch(has_terminal) if pre_launch is not None else PreLaunchResult()
        if has_terminal and decision.force_recreate:
            if registry is not None:
                await registry.cleanup_conversation(ctx.session_id)
            has_terminal = False
        if has_terminal:
            return True
        if decision.skip or not decision.needs_terminal:
            return False

        adapter = resolve_hook(provider, "auto_create_terminal")
        if adapter is None:
            return None
        _publish_terminal_pending(ctx.publish_event, ctx.session_id, True)
        try:
            if build_context is not None:
                ctx = await build_context(ctx)
            elif resolve_agent_spec is not None:
                ctx = dataclasses.replace(ctx, agent_spec=await resolve_agent_spec())
            _logger.info(
                "Native input startup",
                extra=debug_event(
                    "native_input_starting",
                    session_id=ctx.session_id,
                    harness=harness_name,
                    stage="native_input",
                ),
            )
            await adapter(ctx)
            _logger.info(
                "Native terminal started",
                extra=debug_event(
                    "terminal_started",
                    session_id=ctx.session_id,
                    harness=harness_name,
                    stage="terminal_start",
                ),
            )
            return True
        except Exception as exc:
            if _native_terminal_configuration_message(exc) is None:
                _logger.exception(
                    "Failed to auto-create %s terminal for %s",
                    agent.terminal_name,
                    ctx.session_id,
                    extra=debug_event(
                        "terminal_start_failed",
                        session_id=ctx.session_id,
                        harness=harness_name,
                        stage="terminal_start",
                        error_impact=ErrorImpact.BLOCKING.value,
                        error_phase=ErrorPhase.HARNESS_STARTUP.value,
                    ),
                )
            if reraise:
                raise
            _publish_native_terminal_start_error(
                ctx.publish_event,
                ctx.session_id,
                agent.display_name,
                exc,
            )
            return False
        finally:
            _publish_terminal_pending(ctx.publish_event, ctx.session_id, False)


def _ensure_native_terminal_default_response(view: SessionResourceView) -> JSONResponse:
    """Default 200 response for the ensure path: the terminal view as-is."""
    return JSONResponse(status_code=200, content=session_resource_view_to_dict(view))


async def _ensure_native_terminal(
    terminal_name: str,
    ctx: NativeLaunchContext,
    *,
    ensure_locks: MutableMapping[str, asyncio.Lock],
    build_context: Callable[[NativeLaunchContext], Awaitable[NativeLaunchContext]] | None = None,
    is_owned: Callable[[SessionResourceRegistry, SessionResourceView], bool] | None = None,
    conflict_message: str | None = None,
    finalize: Callable[[SessionResourceView], JSONResponse] | None = None,
) -> JSONResponse | None:
    """Ensure a native harness terminal exists, returning its resource response.

    The terminal-ensure (attach / reattach) sibling of
    :func:`_launch_native_terminal`. Replaces the per-harness ``if terminal_name
    == "<x>" and session_key == "main"`` arms in ``create_session_terminal``:
    resolves ``provider.auto_create_terminal`` from the registry and runs the
    shared lock / view-based existence-check / error-response mechanics every arm
    shared.

    Unlike the launch shell this is a *view-based* path — the existence check
    returns the live :class:`SessionResourceView` (not a bool), the result is a
    :class:`JSONResponse` (200 with the view, 500 on builder failure, 409 on an
    ownership conflict), and it does NOT publish ``terminal_pending`` events.

    The codex/antigravity ownership check (``is_owned``) and codex's one-shot
    policy-notice wrap (``finalize``) run inside the lock, matching the inline
    arms: codex's read-and-clear of the policy notice is only one-shot because
    the per-session lock serializes concurrent ensures.

    :param terminal_name: Short terminal name, e.g. ``"claude"`` (NOT
        ``"claude-native"``).
    :param ctx: Launch inputs; the resolved adapter reads the subset it needs.
    :param ensure_locks: Per-harness ``{session_id: Lock}`` map owned by the
        runner (the same map the launch shell uses).
    :param build_context: Optional async callback returning the enriched context,
        invoked once inside the create block (claude/codex/pi/opencode/etc. that
        resolve an agent spec). Its exceptions surface as terminal-start errors.
    :param is_owned: Optional predicate ``(registry, existing) -> bool`` deciding
        whether an existing terminal is the runner-owned native TUI. When it
        returns ``False`` the stale terminal is closed and replaced; a
        close failure returns 409 with ``conflict_message``.
    :param conflict_message: 409 detail used when a non-owned terminal cannot be
        closed. Required when ``is_owned`` is set.
    :param finalize: Optional ``(view) -> JSONResponse`` to build the success
        response (codex attaches its one-shot policy notice); defaults to a plain
        200 with the view.
    :returns: A :class:`JSONResponse`, or ``None`` when *terminal_name* is not a
        native harness with a launch adapter (caller falls through to the generic
        terminal launch path).
    """
    agent = native_coding_agent_for_terminal_name(terminal_name)
    if agent is None:
        return None
    provider = native_provider_for_key(agent.key)
    if provider is None:
        return None
    respond = finalize or _ensure_native_terminal_default_response

    terminal_id = terminal_resource_id(terminal_name, "main")
    lock = ensure_locks.setdefault(ctx.session_id, asyncio.Lock())
    async with lock:
        existing = await ctx.resource_registry.get_terminal_resource(ctx.session_id, terminal_id)
        if existing is not None:
            if is_owned is None or is_owned(ctx.resource_registry, existing):
                _logger.info(
                    "%s terminal ensure returning existing resource: session=%s terminal_id=%s",
                    agent.display_name,
                    ctx.session_id,
                    terminal_id,
                    extra={"session_id": ctx.session_id},
                )
                return respond(existing)
            _logger.info(
                "Replacing non-native %s terminal %s for session %s",
                terminal_name,
                terminal_id,
                ctx.session_id,
            )
            closed = await ctx.resource_registry.close_terminal(ctx.session_id, terminal_id)
            if not closed:
                return JSONResponse(
                    status_code=409,
                    content={
                        "error": {
                            "code": "terminal_conflict",
                            "message": conflict_message
                            or "Existing terminal could not be closed.",
                        }
                    },
                )

        adapter = resolve_hook(provider, "auto_create_terminal")
        if adapter is None:
            return None
        try:
            if build_context is not None:
                ctx = await build_context(ctx)
            _logger.info(
                "Native input startup",
                extra=debug_event(
                    "native_input_starting",
                    session_id=ctx.session_id,
                    harness=agent.harness,
                    stage="native_input",
                ),
            )
            view = await adapter(ctx)
            _logger.info(
                "Native terminal started",
                extra=debug_event(
                    "terminal_started",
                    session_id=ctx.session_id,
                    terminal_name=terminal_name,
                    stage="terminal_start",
                ),
            )
        except Exception as exc:
            if (
                isinstance(exc, OmnigentError)
                and exc.code in _NATIVE_TERMINAL_LIFECYCLE_ERROR_CODES
            ):
                # Expected lifecycle event (session resource removed), not an
                # ensure defect: log without a stack so it stays out of the
                # terminal-startup error signal.
                _logger.warning(
                    "%s terminal ensure skipped; session %s resource unavailable: %s",
                    agent.display_name,
                    ctx.session_id,
                    exc,
                    extra={"session_id": ctx.session_id},
                )
            elif _native_terminal_configuration_message(exc) is None and not _is_rate_limited(exc):
                # A configuration error or a rate limit isn't an ensure defect; the
                # error response below logs it without a stack.
                _logger.exception(
                    "%s terminal ensure failed for session=%s",
                    agent.display_name,
                    ctx.session_id,
                    extra=debug_event(
                        "terminal_start_failed",
                        session_id=ctx.session_id,
                        terminal_name=terminal_name,
                        stage="terminal_start",
                        error_impact=ErrorImpact.BLOCKING.value,
                    ),
                )
            return _native_terminal_start_error_response(
                exc, agent.display_name, session_id=ctx.session_id
            )
        return respond(view)


async def _claude_native_session_wants_rebuild(
    server_client: httpx.AsyncClient | None,
    session_id: str,
    session_init: RunnerSessionInitEnvelope | None = None,
) -> bool:
    """
    Return whether a claude-native session is pending a post-switch rebuild.

    An in-place agent switch into claude-native clears the session's
    ``external_session_id`` and stamps the carry-history label, so the next
    launch must re-synthesize the Claude transcript from the CURRENT AP items.
    But when the session was ALREADY claude-native before the switch, its
    original terminal can still be registered (an open terminal tab keeps it
    alive). The auto-create that performs the re-synthesis is skipped while a
    terminal exists, so the switched-back agent keeps its original on-disk
    transcript — missing the turns added on the other agent. Detecting this
    lets the caller tear the stale terminal down first. A normal resume
    (``external_session_id`` already set) returns ``False`` so its terminal is
    left untouched.

    :param server_client: AP client; ``None`` can't confirm, returns ``False``.
    :param session_id: Session/conversation id, e.g. ``"conv_abc123"``.
    :param session_init: Versioned server snapshot. ``None`` selects the
        legacy session callback.
    :returns: ``True`` when ``external_session_id`` is unset AND the
        carry-history label is set (a pending rebuild), else ``False``.
    """
    if server_client is None:
        return False
    from omnigent.stores.conversation_store import FORK_CARRY_HISTORY_LABEL_KEY

    if session_init is not None:
        return (
            session_init.snapshot.external_session_id is None
            and session_init.snapshot.labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"
        )

    try:
        resp = await server_client.get(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
            params=_SESSION_METADATA_PARAMS,
            timeout=_LAUNCH_CONFIG_FETCH_TIMEOUT_S,
        )
    except httpx.HTTPError:
        return False
    if resp.status_code != 200:
        return False
    snap = resp.json()
    # A captured native session means this is a normal resume, not a switch.
    if snap.get("external_session_id"):
        return False
    labels = snap.get("labels")
    return isinstance(labels, dict) and labels.get(FORK_CARRY_HISTORY_LABEL_KEY) == "1"


async def _claude_native_terminal_arrives_via_transfer(
    *,
    server_client: httpx.AsyncClient | None,
    session_id: str,
    resource_registry: SessionResourceRegistry,
    session_labels: Mapping[str, str] | None = None,
) -> bool:
    """
    Return whether a live Claude terminal will be transferred into a session.

    A ``/clear`` / ``/fork`` rotation binds the runner to a fresh session
    before transferring the existing terminal onto it; auto-creating a
    second Claude here would 409 the transfer and loop the rotation
    (rotation loop). The shared-bridge ``active_session_id`` still names the
    live terminal-owning session at bind time, detected here so the
    caller skips auto-create and lets the transfer deliver the terminal.

    :param server_client: Omnigent client to resolve the bridge id label;
        ``None`` can't confirm a rotation, so returns ``False``.
    :param session_id: Newly-bound session id, e.g. ``"conv_new"``.
    :param resource_registry: Registry probed for the original session's
        live ``claude:main`` terminal.
    :param session_labels: Labels supplied by the initialization envelope.
        ``None`` selects the legacy labels callback.
    :returns: ``True`` when a different session on the same bridge owns a
        live ``claude:main`` terminal (transfer inbound), else ``False``.
    """
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is None or server_client is None:
        return False
    # Lazy import keeps claude-native out of the generic runner import graph.
    from omnigent.harnesses.claude_native.bridge import (
        bridge_dir_for_bridge_id,
        read_active_session_id,
    )

    bridge_id = await _claude_native_bridge_id_with_optional_labels(
        server_client=server_client,
        session_id=session_id,
        session_labels=session_labels,
    )
    active_session_id = read_active_session_id(bridge_dir_for_bridge_id(bridge_id))
    # Fresh bridge, or the new session is already active — nothing transfers in.
    if active_session_id is None or active_session_id == session_id:
        return False
    return terminal_registry.get(active_session_id, "claude", "main") is not None


async def _antigravity_native_terminal_arrives_via_transfer(
    *,
    server_client: httpx.AsyncClient | None,
    session_id: str,
    resource_registry: SessionResourceRegistry,
) -> bool:
    """
    Return whether a live agy terminal will be transferred into a session.

    The antigravity mirror of :func:`_claude_native_terminal_arrives_via_transfer`.
    A TUI ``/clear`` rotation (see
    :func:`omnigent.harnesses.antigravity_native.reader._rotate_session_for_cascade`) binds the
    runner to a fresh session, then transfers the existing agy terminal onto it —
    agy is one long-lived process hosting many cascades, so the rotation re-homes the
    SAME process rather than spawning a second one. Auto-creating a redundant agy
    here would cold-start a brand-new agy whose own ``external_session_id`` then 400s
    the rotation's PATCH and loops it (the bug this guard fixes). The shared bridge
    state still names the live terminal-owning session at bind time (the rotation
    rewrites it only AFTER the transfer), detected here so the caller skips
    auto-create and lets the transfer deliver the terminal.

    :param server_client: Omnigent client to resolve the bridge id label;
        ``None`` can't confirm a rotation, so returns ``False``.
    :param session_id: Newly-bound session id, e.g. ``"conv_new"``.
    :param resource_registry: Registry probed for the original session's live
        ``antigravity:main`` terminal.
    :returns: ``True`` when a different session on the same bridge owns a live
        ``antigravity:main`` terminal (transfer inbound), else ``False``.
    """
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is None:
        return False
    # Lazy import keeps antigravity-native out of the generic runner import graph.
    from omnigent.harnesses.antigravity_native.bridge import (
        ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
        bridge_dir_for_bridge_id,
        read_bridge_state,
    )

    if server_client is None:
        return False
    labels = await _session_labels_for_runner_spawn(
        server_client=server_client,
        session_id=session_id,
    )
    bridge_id = labels.get(ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY) or session_id
    state = read_bridge_state(bridge_dir_for_bridge_id(bridge_id))
    # Fresh bridge, or the new session is already active — nothing transfers in.
    if state is None or state.session_id == session_id:
        return False
    return terminal_registry.get(state.session_id, "antigravity", "main") is not None


async def _codex_native_terminal_arrives_via_transfer(
    *,
    server_client: httpx.AsyncClient | None,
    session_id: str,
    resource_registry: SessionResourceRegistry,
    session_labels: Mapping[str, str] | None = None,
) -> bool:
    """
    Return whether a live Codex terminal will be transferred into a session.

    The Codex mirror of
    :func:`_antigravity_native_terminal_arrives_via_transfer`. A native
    ``/new`` starts a fresh Codex thread in the SAME terminal, and the
    forwarder rotates ownership onto a fresh session before transferring
    that terminal onto it. Binding the runner to the new session triggers
    auto-create, and a second ``codex:main`` makes the rotation's transfer
    409 — leaving the terminal (and its tmux status link) owned by the old
    session while the web session streams from the new one. The shared
    bridge state still names the terminal-owning session at bind time
    (rotation rewrites it only AFTER the transfer), detected here so the
    caller skips auto-create and lets the transfer deliver the terminal.

    :param server_client: Omnigent client to resolve the bridge id label;
        ``None`` can't confirm a rotation, so returns ``False``.
    :param session_id: Newly-bound session id, e.g. ``"conv_new"``.
    :param resource_registry: Registry probed for the original session's
        live ``codex:main`` terminal.
    :param session_labels: Labels supplied by the initialization envelope.
        ``None`` selects the legacy labels callback.
    :returns: ``True`` when a different session on the same bridge owns a
        live ``codex:main`` terminal (transfer inbound), else ``False``.
    """
    terminal_registry = resource_registry.terminal_registry
    if terminal_registry is None:
        return False
    # Lazy import keeps codex-native out of the generic runner import graph.
    from omnigent.harnesses.codex_native.bridge import (
        CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
    )
    from omnigent.harnesses.codex_native.bridge import (
        bridge_dir_for_bridge_id as codex_bridge_dir_for_bridge_id,
    )
    from omnigent.harnesses.codex_native.bridge import (
        read_bridge_state as read_codex_bridge_state,
    )

    if session_labels is not None:
        labels = session_labels
    elif server_client is not None:
        labels = await _session_labels_for_runner_spawn(
            server_client=server_client,
            session_id=session_id,
        )
    else:
        return False
    bridge_id = labels.get(CODEX_NATIVE_BRIDGE_ID_LABEL_KEY) or session_id
    state = read_codex_bridge_state(codex_bridge_dir_for_bridge_id(bridge_id))
    # Fresh bridge, or the new session is already active — nothing transfers in.
    if state is None or state.session_id == session_id:
        return False
    return terminal_registry.get(state.session_id, "codex", "main") is not None


_SESSION_LABEL_LOOKUP_TIMEOUT_SECONDS = 1.0


async def _session_labels_for_runner_spawn(
    *,
    server_client: httpx.AsyncClient,
    session_id: str,
) -> dict[str, str]:
    """
    Fetch session labels for harness spawn-env construction.

    :param server_client: Omnigent server client used to fetch the session
        labels endpoint.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``.
    :returns: String label mapping. Empty on lookup failure.
    """
    labels = await _session_labels_or_none(server_client=server_client, session_id=session_id)
    return {} if labels is None else labels


async def _session_labels_or_none(
    *,
    server_client: httpx.AsyncClient,
    session_id: str,
    timeout_s: float = _SESSION_LABEL_LOOKUP_TIMEOUT_SECONDS,
) -> dict[str, str] | None:
    """
    Fetch session labels, telling a failed lookup apart from a session with none.

    :param server_client: Omnigent server client used to fetch the session
        labels endpoint.
    :param session_id: Omnigent session/conversation id, e.g.
        ``"conv_abc123"``.
    :param timeout_s: How long the lookup may take.
    :returns: String label mapping, or ``None`` when the lookup failed.
    """
    from omnigent.inner.databricks_executor import DatabricksAuthError

    path = f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}/labels"
    try:
        resp = await server_client.get(path, timeout=timeout_s)
    except httpx.TimeoutException as exc:
        _logger.debug(
            "Timed out resolving session labels; session=%s error=%s",
            session_id,
            type(exc).__name__,
            extra={"session_id": session_id},
        )
        return None
    except (httpx.HTTPError, DatabricksAuthError) as exc:
        # DatabricksAuthError: the host credential service couldn't sign the
        # request. Like any other lookup failure, that must not fail the turn.
        _logger.warning(
            "Failed to resolve session labels; session=%s error=%s",
            session_id,
            type(exc).__name__,
            extra={"session_id": session_id},
        )
        return None
    if resp.status_code != 200:
        _logger.warning(
            "Failed to resolve session labels; session=%s status=%s",
            session_id,
            resp.status_code,
            extra={"session_id": session_id},
        )
        return None
    try:
        labels = resp.json().get("labels")
    except ValueError:
        # A 200 with a non-JSON body (e.g. an empty response from the
        # Databricks Apps proxy when the server event loop is starved,
        # or an HTML login page on an auth edge) must not abort the
        # turn. Labels are a best-effort spawn hint; recover by using
        # the session id, exactly as the timeout / non-200 paths do.
        _logger.warning(
            "Session labels response was not valid JSON; session=%s status=%s",
            session_id,
            resp.status_code,
            extra={"session_id": session_id},
        )
        return None
    if not isinstance(labels, dict):
        return {}
    return {str(key): str(value) for key, value in labels.items()}


@dataclasses.dataclass
class ResolvedSpec:
    spec: AgentSpec
    workdir: Path | None

    def __getattr__(self, name: str) -> Any:  # type: ignore[explicit-any]
        """Delegate compatibility attributes to the wrapped agent spec."""
        return getattr(self.spec, name)


def _unwrap_resolved_spec(entry: object) -> Any:  # type: ignore[explicit-any]
    """Unwrap cached specs without rejecting legacy or test resolver objects."""
    return entry.spec if isinstance(entry, ResolvedSpec) else entry


def _is_safe_bundle_segment(segment: Any) -> bool:
    """Return whether *segment* is a single, relative path component.

    Component check, not substring rejection: a directory legitimately
    named ``review..worker`` is one component and stays valid, while
    ``..``, ``a/b`` and absolute paths do not.
    """
    if not isinstance(segment, str) or not segment or segment in (".", ".."):
        return False
    try:
        candidate = Path(segment)
    except (TypeError, ValueError):
        return False
    return candidate.parts == (segment,) and not candidate.is_absolute()


def _sub_agent_bundle_segments(root: Any, child: Any) -> list[str] | None:
    """Identity-walk *child* up to *root*, collecting its bundle dir names.

    Returns ``None`` when the child is not reachable from the root by
    identity (synthetic / in-memory specs such as ``__web_researcher``)
    or when any hop lacks a usable ``source_rel_dir``.
    """
    parents: dict[int, Any] = {}
    stack: list[Any] = [root]
    while stack:
        node = stack.pop()
        for sub in getattr(node, "sub_agents", None) or []:
            parents[id(sub)] = node
            stack.append(sub)
    segments: list[str] = []
    current = child
    while current is not root:
        parent = parents.get(id(current))
        if parent is None:
            return None
        segment = getattr(current, "source_rel_dir", None)
        if not _is_safe_bundle_segment(segment):
            return None
        segments.append(str(segment))
        current = parent
    segments.reverse()
    return segments


def _sub_agent_bundle_workdir(parent_entry: Any, parent_spec: Any, child_spec: Any) -> Path | None:
    """Compose ``<parent workdir>/agents/<dir>`` per hop down to *child_spec*."""
    parent_workdir = _resolved_spec_workdir(parent_entry)
    if parent_workdir is None:
        return None
    segments = _sub_agent_bundle_segments(parent_spec, child_spec)
    if segments is None:
        return None
    workdir = parent_workdir
    for segment in segments:
        workdir = workdir / "agents" / segment
    return workdir if workdir.is_dir() else None


def _resolve_sub_agent_spec_entry(parent_entry: Any, sub_agent_name: str) -> ResolvedSpec | None:
    """Resolve a sub-agent by name into a spec entry rooted at its own bundle dir.

    The returned entry is always wrapped so downstream workdir lookups see
    the child's own directory (or ``None``) — never the parent's bundle
    root, which would expose the parent's skills and local tools to the
    child.

    :param parent_entry: Parent spec, bare or wrapped in ``ResolvedSpec``.
    :param sub_agent_name: Name of the sub-agent to resolve.
    :returns: The wrapped child entry, or ``None`` when the name does not
        resolve.
    """
    from omnigent.runtime.workflow import _find_spec_by_name

    parent_spec = _unwrap_resolved_spec(parent_entry)
    child_spec = _find_spec_by_name(parent_spec, sub_agent_name)
    if child_spec is None:
        # Runner callers refuse the miss (SUB_AGENT_UNRESOLVED) unless the
        # session is a native transcript mirror that keeps its owner's spec.
        _logger.warning(
            "Sub-agent %r not found under spec %r; no workdir resolved",
            sub_agent_name,
            getattr(parent_spec, "name", None),
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    return ResolvedSpec(
        spec=child_spec,
        workdir=_sub_agent_bundle_workdir(parent_entry, parent_spec, child_spec),
    )


def _forward_harness_response(resp: httpx.Response) -> Response:
    """Relay a non-streaming harness response through FastAPI."""
    if resp.status_code in _NO_BODY_STATUS_CODES:
        return Response(status_code=resp.status_code)
    content_type = resp.headers.get("content-type", "")
    if not resp.content:
        return Response(content=b"", status_code=resp.status_code, media_type=content_type or None)
    if "application/json" in content_type.lower():
        try:
            return JSONResponse(status_code=resp.status_code, content=resp.json())
        except ValueError:
            pass
    return Response(
        content=resp.content, status_code=resp.status_code, media_type=content_type or None
    )


def _resolved_spec_workdir(entry: object) -> Path | None:
    return entry.workdir if isinstance(entry, ResolvedSpec) else None


def _resolved_workdir_for_spec(
    spec: object,
    fallback: Path | None,
) -> Path | None:
    """Return the bundle workdir for a possibly wrapped spec entry."""
    if isinstance(spec, ResolvedSpec):
        return spec.workdir
    return fallback


def _rewrap_like(previous: object, spec: AgentSpec, workdir: Path | None) -> Any:  # type: ignore[explicit-any]
    """Re-wrap *spec* iff *previous* was wrapped, preserving a ``None`` workdir.

    A wrapped entry has a verdict on its bundle dir — including a sub-agent's
    ``None`` — and re-widening that to the runner workspace is the leak. A spec
    that never carried bundle information stays bare so it keeps the workspace
    fallback ordinary top-level sessions rely on.
    """
    return ResolvedSpec(spec=spec, workdir=workdir) if isinstance(previous, ResolvedSpec) else spec


def _is_spec_local_native_python_tool(
    spec: object,
    tool_name: str,
) -> bool:
    """Return whether *tool_name* is a spec-declared native python tool."""
    unwrapped = _unwrap_resolved_spec(spec)
    if unwrapped is None:
        return False
    return any(
        getattr(info, "name", None) == tool_name
        and getattr(info, "language", None) in ("python", "omnigent-python-callable")
        for info in getattr(unwrapped, "local_tools", [])
    )
