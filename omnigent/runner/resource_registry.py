"""Runner-side session resource registry.

Authoritative owner/facade for all session-scoped resources: the
primary OS environment, terminal instances, and terminal-specific
environments.  The public server API and runner-local tools call
this registry rather than reaching into ``TerminalRegistry`` or
``create_os_environment()`` directly.

See ``designs/SESSION_RESOURCES_API_DESIGN.md`` §Runner internal model.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict

from cachetools import TTLCache

from omnigent._platform import IS_WINDOWS
from omnigent.debug_logging import debug_event, runner_primary_session_id
from omnigent.entities.pagination import PagedList
from omnigent.entities.session_resources import (
    DEFAULT_ENVIRONMENT_ID,
    SessionResourceView,
    filter_resources_by_type,
    get_resource_by_id,
    list_session_resources_from_terminal_registry,
    terminal_environment_resource_id,
    terminal_resource_id,
    terminal_resource_view,
)
from omnigent.inner.async_utils import run_sync_cleanup
from omnigent.inner.sandbox import contained_realpath, containment_prefix, resolve_sandbox
from omnigent.inner.terminal_lifecycle import lifecycle_log_attributes
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.native.native_dispatch import resolve_hook_for_key
from omnigent.runner.identity import EXECUTION_SOURCE_ENV_VAR, EXECUTION_SOURCES
from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.telemetry.surface import CLIENT_SURFACE_ENV_VAR, CLIENT_SURFACES

# The automation a session's launches run for.
SCHEDULED_TASK_ID_ENV_VAR = "OMNIGENT_SCHEDULED_TASK_ID"

if TYPE_CHECKING:
    from omnigent.harnesses.claude_native.bridge import BackgroundAgentsAfterTurnReader
    from omnigent.harnesses.claude_native.program_status import ClaudeProgramStatusPoller
    from omnigent.harnesses.claude_native.status_file import SessionStatusPoller
    from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
    from omnigent.inner.os_env import OSEnvironment
    from omnigent.inner.sandbox import SandboxPolicy
    from omnigent.inner.terminal import TerminalInstance
    from omnigent.spec.types import AgentSpec
    from omnigent.terminals.registry import TerminalRegistry


class ClaudeApprovalWaitResolver(Protocol):
    """Closes the web prompt behind a Claude permission hook."""

    def __call__(
        self,
        session_id: str,
        *,
        elicitation_id: str,
    ) -> None: ...


class _TerminalLaunchOptions(TypedDict, total=False):
    program_status_app: str
    prepare_terminal: Callable[[TerminalInstance], Awaitable[None]]
    agent_accessible: bool


_logger = logging.getLogger(__name__)


_DEFAULT_WORKSPACE_PARENT = os.environ.get("TMPDIR", None if IS_WINDOWS else "/tmp")

CODEX_NATIVE_TERMINAL_ROLE = "codex-native"
CLAUDE_NATIVE_TERMINAL_ROLE = "claude-native"
PI_NATIVE_TERMINAL_ROLE = "pi-native"
OPENCODE_NATIVE_TERMINAL_ROLE = "opencode-native"
CURSOR_NATIVE_TERMINAL_ROLE = "cursor-native"
KIRO_NATIVE_TERMINAL_ROLE = "kiro-native"
GOOSE_NATIVE_TERMINAL_ROLE = "goose-native"
# Role marker for the runner-owned native Antigravity (agy) TUI terminal.
# A generic terminal launched with ``terminal=antigravity`` shares the same
# public resource id, so the ensure path uses this private marker to tell a
# runner-owned agy TUI apart from an arbitrary terminal before reusing it.
ANTIGRAVITY_NATIVE_TERMINAL_ROLE = "antigravity-native"
QWEN_NATIVE_TERMINAL_ROLE = "qwen-native"
KIMI_NATIVE_TERMINAL_ROLE = "kimi-native"
HERMES_NATIVE_TERMINAL_ROLE = "hermes-native"
DEVIN_NATIVE_TERMINAL_ROLE = "devin-native"

#: Terminal roles whose PTY-activity watcher drives the session's working
#: status (pane activity → ``running``, quiescence → ``idle``), not just the
#: activity badge. These are the native agent terminals whose ``run_turn`` injects
#: and returns immediately, leaving pane activity as their only running/idle
#: source — without membership here the web "Working…" badge never clears and the
#: turn times out. A generic shell's role is absent so its output can't move the
#: session status. A harness whose own forwarder posts authoritative running/idle
#: edges (devin-native, from its hook stream) is excluded instead, because pane
#: quiescence would clobber them; ``tests/runner/test_native_terminal_lock_coverage.py``
#: guards both sides.
_STATUS_EMITTING_TERMINAL_ROLES: frozenset[str] = frozenset(
    {
        CLAUDE_NATIVE_TERMINAL_ROLE,
        PI_NATIVE_TERMINAL_ROLE,
        CURSOR_NATIVE_TERMINAL_ROLE,
        KIRO_NATIVE_TERMINAL_ROLE,
        GOOSE_NATIVE_TERMINAL_ROLE,
        QWEN_NATIVE_TERMINAL_ROLE,
        KIMI_NATIVE_TERMINAL_ROLE,
        HERMES_NATIVE_TERMINAL_ROLE,
        # devin-native is deliberately ABSENT: its hook stream carries exact turn
        # boundaries (UserPromptSubmit -> Stop), so its forwarder posts
        # running/idle itself. Pane quiescence would flip the session to idle
        # after ~1s of any mid-turn lull and clobber that, which makes a follow-up
        # bypass the queue and always steer.
    }
)
# Role marker for the embedded Omnigent REPL terminal auto-created for
# runner-hosted SDK sessions (``omnigent attach`` in a tmux pane — the
# SDK mirror of the native terminals above). The attach WebSocket uses
# this marker to recreate the terminal when its tmux session has died
# (the REPL exited or crashed) instead of rejecting the attach.
OMNIGENT_REPL_TERMINAL_ROLE = "omnigent-repl"

_IS_ALIVE_CACHE_TTL_S = 2.0
_IS_ALIVE_CACHE_MAX = 256

# Diff-track idle threshold (seconds) for the claude-native agent
# terminal's status watcher. Claude Code redraws its busy line every
# ~200ms while a turn is in progress, so a poll that sees no pane change
# only happens once Claude has actually stopped — making a short
# threshold safe against mid-turn false-idle. Kept distinct from the
# generic terminal-activity watcher's longer default so the session's
# "Working…" indicator flips to idle promptly (~1s) after Claude stops,
# matching the responsiveness of the hook-based ``Stop`` edge it
# replaces.
_CLAUDE_NATIVE_STATUS_IDLE_THRESHOLD_SECONDS = 1.0

# Poll interval (seconds) for the claude-native agent terminal's status
# watcher. Tighter than the generic terminal-activity watcher's 1s so the
# session's running/idle transitions feel responsive (~200ms) and so a
# pane change can be attributed to a recent client interaction within a
# tight window. Applied ONLY to this watcher (gated by the role) so we
# don't 5x the capture-pane subprocess load on every terminal.
_CLAUDE_NATIVE_STATUS_POLL_INTERVAL_SECONDS = 0.2

# Minimum wall-clock interval (seconds) between consecutive
# ``session.terminal.activity`` emissions for a single terminal. The
# claude-native agent terminal polls its pane every 200ms
# (:data:`_CLAUDE_NATIVE_STATUS_POLL_INTERVAL_SECONDS`) and Claude redraws
# its busy line on nearly every poll, so emitting an event on every
# pane-changed tick would push ~5 activity events/second for the whole
# turn. The web only needs a pulse inside its 1.5s "active" window
# (``ACTIVE_OUTPUT_WINDOW_MS`` in ``useTerminalStatuses``) to keep the
# badge lit, so coalescing to at most one emit per second cuts the event
# volume ~5x while keeping the badge solid. Generic terminals already poll
# at 1s, so this throttle is a no-op for them (their own poll spacing
# already exceeds the threshold).
_TERMINAL_ACTIVITY_EMIT_MIN_INTERVAL_SECONDS = 1.0

# ``blocked_on`` reason for a running Claude turn whose input box has been
# replaced by a surface Claude does not report as waiting, e.g. a dialog
# opened while a reply streams. Chat points the user at the terminal.
NATIVE_TERMINAL_PROMPT_BLOCKED_ON = "terminal prompt"

# How long Claude's input box must stay hidden during a running turn before
# that reason is published. Claude reports its known dialogs within a poll,
# so this delay only matters for surfaces it does not report.
_HIDDEN_INPUT_BOX_ALERT_SECONDS = 15.0
# A permission hook younger than this may not have drawn its terminal dialog yet,
# so an empty pane says nothing about whether the prompt went away.
_STALE_PERMISSION_WAIT_GRACE_S = 3.0
# Marker-directory scans are file IO; the watcher ticks every 200ms.
_STALE_PERMISSION_WAIT_SCAN_INTERVAL_S = 1.0
_TERMINAL_EXIT_OUTPUT_MAX_LINES = 40
_TERMINAL_EXIT_OUTPUT_MAX_CHARS = 4000


class SessionStatusPublisher(Protocol):
    """
    Publish a session status edge on the event loop.

    ``inferred`` marks a reason read from the pane rather than reported by the
    harness, so the server lets it annotate a running turn but never reopen one.
    """

    def __call__(
        self, session_id: str, status: str, blocked_on: str | None, /, *, inferred: bool = False
    ) -> None: ...


class TerminalLifecycle(Enum):
    """Session-lifecycle relationship for a terminal resource."""

    REQUIRED = "required"
    AUXILIARY = "auxiliary"


@dataclass(frozen=True)
class TerminalExitEvent:
    """Terminal exit event emitted by :class:`SessionResourceRegistry`.

    :param session_id: Owning session/conversation identifier.
    :param terminal_id: Opaque terminal resource id.
    :param terminal_name: Terminal spec/resource name.
    :param session_key: Per-launch terminal key.
    :param lifecycle: Required/auxiliary lifecycle relationship.
    :param command: Executable launched in the terminal, if known.
    :param args_count: Number of arguments passed to the executable, if known.
        The event intentionally does not expose argv contents because terminal
        specs may contain credentials or other launch-only secrets.
    :param cwd: Working directory used to launch the terminal, if known.
    :param last_output: Last visible pane text captured before exit, if any.
    :param exit_status: The launched command's exit code, when tmux captured one
        from ``#{pane_dead_status}`` (terminals with ``keep_alive_after_exit``).
        ``None`` when unknown — e.g. the tmux server vanished before the status
        could be read, or the terminal doesn't keep the pane alive after exit.
    :param session_was_idle: Whether the session's last PTY-derived status was
        ``idle`` (or ``waiting`` on a finished turn's background agent) at exit.
        ``True`` marks a clean shutdown after the turn finished; ``False`` (the
        default — last seen ``running``, or never observed) keeps a mid-turn
        crash or boot failure a failure.
    :param session_was_waiting: Whether the last status edge published for the
        session was a finished turn's background-agent ``waiting``. Nothing
        else ends that wait once the pane is gone, so the exit settles it.
    :param expected_close: ``True`` when Omnigent killed the pane itself to
        fail the turn (a delivery timeout). That turn reports its own error,
        so the exit is not a second failure.
    :param closed_outside_omnigent: ``True`` when tmux reported the Claude
        session or its server gone and Omnigent had not killed it, e.g. a
        ``tmux kill-session`` or ``killall tmux`` run on the host.
    :param terminal_instance_id: Identity of the observed terminal instance.
    :param lifecycle_context: Content-free evidence captured before exit cleanup.
    :param exit_signal: Signal tmux reported for the dead pane, e.g. ``"SIGABRT"``;
        ``None`` when the command exited with a status or the signal is unknown.
    :param process_start_refused: Whether the runner was refused a new process
        (``EAGAIN``) shortly before the exit, i.e. the host hit its process limit.
    """

    session_id: str
    terminal_id: str
    terminal_name: str
    session_key: str
    lifecycle: TerminalLifecycle
    command: str | None = None
    args_count: int | None = None
    cwd: str | None = None
    last_output: str | None = None
    exit_status: int | None = None
    session_was_idle: bool = False
    session_was_waiting: bool = False
    expected_close: bool = False
    closed_outside_omnigent: bool = False
    terminal_instance_id: str | None = None
    lifecycle_context: dict[str, str] = field(default_factory=dict)
    exit_signal: str | None = None
    process_start_refused: bool = False


@dataclass(eq=False)
class ToolEnvironmentLease:
    """A session's reusable ``sys_os_*`` environment, leased to one call at a time.

    :param registry: Registry that owns the environment.
    :param session_id: Owning session/conversation identifier.
    :param spec: Effective spec the environment was built from.
    :param sandbox: Sandbox policy resolved from *spec* when it was built.
    :param environment: The live environment; its helper stays warm between calls.
    :param leased: Whether a call currently holds the environment.
    :param shell_launcher: Trusted host executable selected for this shell lease.
    """

    registry: SessionResourceRegistry
    session_id: str
    spec: OSEnvSpec
    sandbox: SandboxPolicy
    environment: OSEnvironment
    leased: bool = False
    shell_launcher: str | None = None

    async def release(self, *, reusable: bool) -> None:
        """End the call's hold; close the environment unless it stays reusable.

        :param reusable: ``False`` after shell, failed or cancelled calls,
            whose descendants may still be running.
        """
        await self.registry._release_tool_environment(self, reusable=reusable)


def _terminal_lifecycle_context(
    instance: TerminalInstance | None, resource_role: str | None
) -> dict[str, str]:
    """Freeze launch evidence before cleanup without changing exit handling.

    The size-bounded read assumes runner-local temporary storage for bridge files.
    """
    if instance is None:
        return {}
    context: dict[str, object] = {}
    if resource_role == CLAUDE_NATIVE_TERMINAL_ROLE:
        context.update(
            claude_session_end_reason="unknown",
            claude_session_end_evidence="not_observed",
        )
    try:
        context.update(instance.lifecycle_trace.snapshot())
        context["terminal_exit_signal"] = instance.last_exit_signal()
        if resource_role == CLAUDE_NATIVE_TERMINAL_ROLE:
            from omnigent.harnesses.claude_native.bridge import bridge_dir_from_launch_args
            from omnigent.harnesses.claude_native.lifecycle import read_lifecycle_snapshot

            evidence = read_lifecycle_snapshot(
                bridge_dir_from_launch_args(instance.args),
                instance.diagnostic_id,
                instance.lifecycle_trace.launch_id,
            )
            context.update(
                claude_lifecycle=evidence,
                claude_lifecycle_read_status=evidence.get("read_status"),
                claude_session_id=evidence.get("claude_session_id"),
                claude_session_end_reason=evidence["session_end_reason"],
                claude_session_end_evidence=evidence["session_end_evidence"],
                claude_session_end_identity=evidence.get("session_end_identity"),
                claude_hook_turn_in_progress=evidence.get("hook_turn_in_progress"),
            )
            session_end = evidence.get("session_end")
            if isinstance(session_end, dict):
                context.update(
                    claude_session_end_at=session_end.get("recorded_at"),
                    claude_session_end_last_observed_at=session_end.get("last_recorded_at"),
                    claude_session_end_event_id=session_end.get("event_id"),
                    claude_session_end_bridge_session_id=session_end.get("bridge_session_id"),
                    claude_session_end_reason_status=session_end.get("reason_status"),
                    claude_session_end_signal=session_end.get("signal"),
                    claude_session_end_observation_count=session_end.get("observation_count"),
                    claude_session_end_timestamp_source="hook_received",
                )
    except Exception as exc:  # noqa: BLE001 - diagnostics cannot replace the terminal outcome.
        context["lifecycle_capture_failed"] = True
        context["lifecycle_capture_error_type"] = type(exc).__name__
    try:
        return lifecycle_log_attributes(context)
    except Exception as exc:  # noqa: BLE001 - even serialization must not prevent exit cleanup.
        return {
            "lifecycle_capture_failed": "true",
            "lifecycle_capture_error_type": type(exc).__name__,
        }


def trim_terminal_output(text: str | None) -> str | None:
    """Bound terminal-output diagnostics so a failure report stays compact."""
    if text is None:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    # A tmux capture pads the screen with blank rows; left in, they fill the
    # line budget and push the real output out ahead of "pane is dead".
    lines = [line for line in stripped.splitlines() if line.strip()]
    full = "\n".join(lines)
    body = "\n".join(lines[-_TERMINAL_EXIT_OUTPUT_MAX_LINES:])
    # Keep the tail by characters: dropping whole lines would discard one long
    # error line (a usage dump, a JSON error) and leave only "pane is dead".
    body = body[-_TERMINAL_EXIT_OUTPUT_MAX_CHARS:]
    if len(body) < len(full):
        return f"... omitted {len(full) - len(body)} earlier character(s) ...\n{body}"
    return body


def redacted_terminal_output(text: str | None) -> str | None:
    """Redact credentials from a whole pane frame, then bound it for telemetry.

    Redacting before trimming keeps a long credential from losing its
    identifying prefix at the truncation boundary.
    """
    from omnigent.harnesses.diagnostics import sanitize_diagnostic_text

    return trim_terminal_output(sanitize_diagnostic_text(text or ""))


def _pane_closed_by_omnigent(private_dir: Path) -> bool:
    """Whether Omnigent killed the Claude pane in *private_dir* to fail its turn."""
    from omnigent.harnesses.claude_native.bridge import pane_closed_by_omnigent

    return pane_closed_by_omnigent(private_dir)


def _pane_killed_by_omnigent(private_dir: Path) -> bool:
    """Whether Omnigent itself killed the Claude pane in *private_dir*."""
    from omnigent.harnesses.claude_native.bridge import pane_killed_by_omnigent

    return pane_killed_by_omnigent(private_dir)


def _terminal_exit_diagnostics(
    instance: TerminalInstance | None,
) -> tuple[str | None, int | None, str | None, str | None, int | None]:
    """Extract generic launch/output diagnostics from a terminal instance.

    :returns: ``(command, args_count, cwd, last_output, exit_status)``.
    """
    if instance is None:
        return None, None, None, None, None

    raw_command = getattr(instance, "command", None)
    command = raw_command if isinstance(raw_command, str) and raw_command else None

    raw_args = getattr(instance, "args", None)
    args_count = len(raw_args) if isinstance(raw_args, list) else None

    raw_cwd = getattr(instance, "launch_cwd", None)
    cwd = raw_cwd if isinstance(raw_cwd, str) and raw_cwd else None

    last_output: str | None = None
    read_last_output = getattr(instance, "last_pane_text", None)
    if callable(read_last_output):
        try:
            raw_last_output = read_last_output()
        except Exception:
            _logger.exception(
                "Failed to read terminal pane diagnostics",
                extra={"session_id": runner_primary_session_id()},
            )
        else:
            if isinstance(raw_last_output, str):
                last_output = trim_terminal_output(raw_last_output)

    exit_status: int | None = None
    read_exit_status = getattr(instance, "last_exit_status", None)
    if callable(read_exit_status):
        try:
            raw_exit_status = read_exit_status()
        except Exception:
            _logger.exception(
                "Failed to read terminal exit status",
                extra={"session_id": runner_primary_session_id()},
            )
        else:
            if isinstance(raw_exit_status, int):
                exit_status = raw_exit_status

    return command, args_count, cwd, last_output, exit_status


def _terminal_exit_signal(instance: TerminalInstance | None) -> str | None:
    """The signal tmux reported for the instance's dead pane, e.g. ``"SIGABRT"``."""
    read_exit_signal = getattr(instance, "last_exit_signal", None)
    if not callable(read_exit_signal):
        return None
    try:
        raw_signal = read_exit_signal()
    except Exception:
        _logger.exception(
            "Failed to read terminal exit signal",
            extra={"session_id": runner_primary_session_id()},
        )
        return None
    return raw_signal if isinstance(raw_signal, str) and raw_signal else None


class _HiddenInputBoxWatch:
    """Time how long a native agent's input box has been hidden during a turn."""

    def __init__(self, threshold_s: float) -> None:
        """
        :param threshold_s: Seconds the input box must stay hidden, e.g. ``15.0``.
        """
        self._threshold_s = threshold_s
        self._hidden_since: float | None = None
        self._hidden_turn: int | None = None

    def observe(self, *, input_box_visible: bool, running_turn: int | None) -> bool:
        """
        Record one pane read and report whether the alert threshold has passed.

        :param input_box_visible: Whether the agent's input box is on screen.
        :param running_turn: Generation of the turn that reads as working with
            no reported blocking reason (or with this watch's own reason), or
            ``None`` when no such turn is running.
        :returns: ``True`` once the input box has stayed hidden for the
            whole threshold within the same running turn.
        """
        if input_box_visible or running_turn is None:
            self._hidden_since = None
            return False
        now = _monotonic()
        if self._hidden_since is None or self._hidden_turn != running_turn:
            self._hidden_since = now
            self._hidden_turn = running_turn
        return now - self._hidden_since >= self._threshold_s

    def reset(self) -> None:
        """Forget the current hidden spell, so the next hidden read starts the delay."""
        self._hidden_since = None


def _monotonic() -> float:
    """Return a monotonic timestamp for activity-emit throttling.

    Thin indirection over :func:`time.monotonic` so tests can patch this
    module-local symbol (per the project's mock-integrity guidance)
    instead of mutating the process-wide ``time`` module.

    :returns: Seconds from an arbitrary monotonic reference point.
    """
    return time.monotonic()


def _native_input_ready_probe(
    resource_role: str | None,
) -> Callable[[str, TerminalInstance], bool] | None:
    """Resolve the provider's ``input_ready_probe`` for a native terminal role.

    Native terminal roles are the harness names (``"pi-native"``), so the role
    maps straight onto the provider row that owns the probe.

    :param resource_role: Runner-private terminal role, e.g.
        :data:`PI_NATIVE_TERMINAL_ROLE`, or ``None`` for a generic terminal.
    :returns: The probe, or ``None`` for generic terminals or a probe that fails
        to import (logged loudly, but readiness logging must not block the
        terminal watcher).
    """
    agent = native_coding_agent_for_harness(resource_role)
    if agent is None:
        return None
    try:
        return resolve_hook_for_key(agent.key, "input_ready_probe")
    except Exception:
        _logger.warning(
            "Native input-ready probe unavailable for %s; native_input_ready will not be logged",
            resource_role,
            exc_info=True,
        )
        return None


# Allowlist rather than a denylist: a denylist only stops the separators it
# thought to enumerate, and the previous one let a backslash through — a real
# separator on a Windows host.
_UNSAFE_SESSION_ID_CHARS = re.compile(r"[^A-Za-z0-9._-]")


def _sanitize_session_id(session_id: str) -> str:
    """Sanitize a session id for safe use as a filesystem path component.

    Real ids are ``uuid4().hex``, so this is a no-op for them. It exists so a
    malformed or hostile id can never become a separator or a parent
    reference.

    Note the allowlist deliberately keeps ``.`` (ids may carry one), which
    means it does NOT by itself stop ``.`` or ``..`` — those are handled
    explicitly below. An allowlist that merely permits dots is not enough.

    :param session_id: Raw session/conversation identifier,
        e.g. ``"conv_abc123"`` or ``"user/session"``.
    :returns: A single path component: never empty, never a traversal.
    """
    safe = _UNSAFE_SESSION_ID_CHARS.sub("_", session_id)
    # "", ".", "..", "..." — empty or pure traversal once used as a component.
    if set(safe) <= {"."}:
        return "_" * max(len(safe), 1)
    return safe


def _contained_session_dir(root: str | Path, session_id: str) -> str:
    """Join *session_id* under *root* and prove the result stayed there.

    :func:`_sanitize_session_id` already reduces the id to one safe component.
    This asserts the property that actually matters — the joined path really
    is inside the runner workspace — instead of trusting that reduction. The
    two are independent, so a gap in either alone is not enough to escape.

    :param root: Runner workspace root, e.g. ``"/var/omnigent/sessions"``.
    :param session_id: Raw session/conversation identifier.
    :returns: Absolute path to the session directory.
    :raises ValueError: If the joined path escapes *root*.
    """
    prefix = containment_prefix(os.path.realpath(str(root)))
    contained = contained_realpath(
        os.path.join(str(root), _sanitize_session_id(session_id)), prefix
    )
    if contained is None:
        raise ValueError(f"session id {session_id!r} escapes the runner workspace root {root!r}")
    return contained


def _session_workspace(session_id: str) -> str:
    """Compute the workspace root for a session.

    :param session_id: Session/conversation identifier,
        e.g. ``"conv_abc123"``.
    :returns: Absolute path to the session workspace directory.
    :raises ValueError: If the session id escapes the workspace root.
    """
    root = os.environ.get("OMNIGENT_RUNNER_OS_ENV_ROOT")
    if root is None:
        workspace_parent = _DEFAULT_WORKSPACE_PARENT
        if workspace_parent is None:
            workspace_parent = tempfile.gettempdir()
        root = os.path.join(workspace_parent, "omnigent-sessions")
    return os.path.join(_contained_session_dir(root, session_id), "workspace")


def _retire_closed_terminal_poller(
    poller: SessionStatusPoller | ClaudeProgramStatusPoller | None,
) -> None:
    """
    Retire the Claude status poller of a pane that was closed.

    Closing a terminal or cleaning up its session skips the pane's exit
    callback, which would retire it. Retiring clears the session's
    background-shell flag, since the shells ended with the pane and nothing
    else would report that. It runs after the close, so the pane reads as
    stopped rather than moved to another session.

    :param poller: The pane's poller, or ``None`` when it had none.
    """
    if poller is not None:
        poller.retire()


class SessionResourceRegistry:
    """Runner-side registry that owns session-scoped resources.

    Wraps :class:`TerminalRegistry` for terminal resources and
    manages the primary :class:`OSEnvironment` per session.  The
    primary environment is lazily materialized on first
    :meth:`resolve_environment` call with
    ``DEFAULT_ENVIRONMENT_ID``. Runner-local ``sys_os_*`` calls lease a
    separate per-session environment keyed by their effective spec.

    :param terminal_registry: Existing terminal registry.
        ``None`` in test setups without terminals.
    :param runner_workspace: Optional CLI launch workspace.  When set,
        sessions whose spec cwd is unset or a placeholder (``"."``)
        use this path instead of a per-session temp directory, keeping
        the OS environment cwd aligned with the filesystem-registry
        watch path.
    :param per_session_workspace: When ``True`` and *runner_workspace*
        is set, each session gets an isolated subdirectory under
        *runner_workspace* instead of sharing the root.
        Out-of-process (shared) runners should set this to ``True``;
        in-process single-user runners leave it ``False`` so the agent
        sees the project root directly.
    """

    def __init__(
        self,
        terminal_registry: TerminalRegistry | None = None,
        runner_workspace: Path | None = None,
        *,
        per_session_workspace: bool = False,
    ) -> None:
        self._feature_flags = resolve_feature_flags()
        self._terminal_registry = terminal_registry
        if terminal_registry is not None:
            terminal_registry.environment_resolver = self._resolve_terminal_environment
        self._runner_workspace = runner_workspace
        self._per_session_workspace = per_session_workspace
        self._primary_envs: dict[str, OSEnvironment] = {}
        self._primary_env_specs: dict[str, OSEnvSpec | None] = {}
        self._client_surfaces: dict[str, str] = {}
        self._execution_sources: dict[str, str] = {}
        self._scheduled_task_ids: dict[str, str] = {}
        self._tool_envs: dict[str, ToolEnvironmentLease] = {}
        self._codex_skills_dirs: dict[str, tempfile.TemporaryDirectory[str]] = {}
        self._terminal_roles: dict[tuple[str, str], str] = {}
        self._terminal_lifecycles: dict[tuple[str, str], TerminalLifecycle] = {}
        self._is_alive_cache: TTLCache[str, TerminalInstance] = TTLCache(
            maxsize=_IS_ALIVE_CACHE_MAX,
            ttl=_IS_ALIVE_CACHE_TTL_S,
        )
        self._lock = threading.Lock()
        # Optional callback ``(session_id, terminal_id) -> None`` invoked
        # (on the event loop) when a terminal's pane produces output, so
        # the runner can emit a ``session.terminal.activity`` SSE event.
        # Set by the runner via :meth:`set_terminal_activity_publisher`.
        self._terminal_activity_publisher: Callable[[str, str], None] | None = None
        # Optional callback ``(session_id, status) -> None`` invoked (on
        # the event loop) when the claude-native *agent* terminal's pane
        # crosses an activity/idle edge, so the runner can emit a
        # ``session.status`` event. This is the PTY-activity-derived
        # working status that replaces the hook-based ``UserPromptSubmit``
        # → running / ``Stop`` → idle bracketing. Set by the runner via
        # :meth:`set_session_status_publisher`.
        self._session_status_publisher: SessionStatusPublisher | None = None
        self._accepts_inferred_status: Callable[[], bool] = lambda: False
        self._session_failure_publisher: Callable[[str, str], None] | None = None
        # Optional callback ``(session_id, running) -> None`` invoked on the
        # event loop when a claude-native session's background shells start
        # or stop outliving its turn. Set via
        # :meth:`set_session_background_publisher`.
        self._session_background_publisher: Callable[[str, bool], None] | None = None
        # Latest PTY-derived status (running/idle) per session. Lets
        # :meth:`_handle_terminal_exit` tell a clean shutdown (idle) from a
        # mid-turn crash. Written from the watcher thread and the turn-start
        # hook; all access goes through the ``_*_session_status_memo`` helpers
        # under ``self._lock``.
        self._last_session_status: dict[str, str] = {}
        self._session_activity_epoch: dict[str, int] = {}
        # Turns a dispatched prompt or forwarded edge started, never a status poll.
        self._prompted_session_turns: set[str] = set()
        self._active_session_turns: set[str] = set()
        # Bumped each time a session's turn becomes active, so a watcher can
        # tell a new turn from the one it was timing.
        self._session_turn_generation: dict[str, int] = {}
        # Last status *edge published to the server* per session, shared by the
        # watcher and the native forwarders' hook-derived edges so the two
        # dedup against one baseline. Kept separate from the exit memo above,
        # which the turn-start hook also writes — deduping against that one
        # would swallow the turn's real ``running``.
        self._published_session_status: dict[str, tuple[str, str | None]] = {}
        # Per-session pollers need re-arming after reconnects or forwarded
        # idle statuses because they keep their own edge/mtime baselines.
        self._status_pollers: dict[str, SessionStatusPoller | ClaudeProgramStatusPoller] = {}
        # Runner-installed callback (event loop) that closes web cards for Claude
        # permission hooks whose terminal dialog is gone.
        self._claude_approval_wait_resolver: ClaudeApprovalWaitResolver | None = None
        # ``time.monotonic()`` at which the watcher observed each session's latest status edge.
        self._status_observed_at: dict[str, float] = {}
        # Each Claude poller's background-agent reader, for the agents a
        # ``waiting`` edge names. Only read while that poller holds.
        self._background_agent_readers: dict[str, BackgroundAgentsAfterTurnReader] = {}
        # Optional callback invoked on the event loop when a watched terminal
        # disappears unexpectedly. The callback receives the terminal's
        # lifecycle relationship so the runner can decide whether the owning
        # session should fail.
        self._terminal_exit_publisher: Callable[[TerminalExitEvent], None] | None = None
        # Strong reference to the fire-and-forget terminal-exit cleanup tasks,
        # plus an event so loop-side callers can await scheduling/completion
        # instead of polling. Entries self-remove on completion.
        self._terminal_exit_tasks: set[asyncio.Task[None]] = set()
        self._terminal_exit_scheduled: asyncio.Event = asyncio.Event()

    def set_client_surface(self, session_id: str, surface: str | None) -> None:
        """Retain the session's creating surface across harness and terminal relaunches."""
        with self._lock:
            self._client_surfaces[session_id] = (
                surface if surface is not None and surface in CLIENT_SURFACES else "unknown"
            )

    def client_surface(self, session_id: str) -> str:
        """Return the session's creating interface, e.g. ``"web"``, or ``"unknown"``."""
        with self._lock:
            return self._client_surfaces.get(session_id, "unknown")

    def set_execution_source(self, session_id: str, source: str | None) -> None:
        """Retain the server's provenance for the session; anything unrecognized is unknown."""
        with self._lock:
            self._execution_sources[session_id] = (
                source if source is not None and source in EXECUTION_SOURCES else "unknown"
            )

    def execution_source(self, session_id: str) -> str:
        """Return ``"interactive"``, ``"automation"`` or ``"unknown"`` for the session."""
        with self._lock:
            return self._execution_sources.get(session_id, "unknown")

    def set_scheduled_task_id(self, session_id: str, task_id: str | None) -> None:
        """Retain the automation the session runs for, if any, across relaunches."""
        with self._lock:
            if task_id:
                self._scheduled_task_ids[session_id] = task_id
            else:
                self._scheduled_task_ids.pop(session_id, None)

    def client_surface_env(self, session_id: str) -> dict[str, str]:
        """Build launch metadata without inheriting another session's client identity."""
        env = {
            CLIENT_SURFACE_ENV_VAR: self.client_surface(session_id),
            EXECUTION_SOURCE_ENV_VAR: self.execution_source(session_id),
        }
        with self._lock:
            task_id = self._scheduled_task_ids.get(session_id)
        if task_id:
            env[SCHEDULED_TASK_ID_ENV_VAR] = task_id
        return env

    def set_terminal_activity_publisher(
        self,
        publisher: Callable[[str, str], None],
    ) -> None:
        """Install the terminal-activity publisher.

        The runner passes a callback that publishes a
        ``session.terminal.activity`` event onto the session's SSE
        queue. It is invoked on the event loop (the watcher thread hops
        via ``loop.call_soon_threadsafe``), so the callback itself may
        use the loop-only ``_publish_event`` directly.

        :param publisher: Callable ``(session_id, terminal_id) -> None``.
        """
        self._terminal_activity_publisher = publisher

    def set_session_status_publisher(
        self,
        publisher: SessionStatusPublisher,
        *,
        accepts_inferred_status: Callable[[], bool] = lambda: False,
    ) -> None:
        """Install the PTY-activity-derived session-status publisher.

        The runner passes a callback that publishes a ``session.status``
        event onto the session's SSE queue (which the Omnigent server relays
        through its normal status path). It is invoked on the event loop
        (the watcher thread hops via ``loop.call_soon_threadsafe``), so
        the callback itself may use the loop-only ``_publish_event``
        directly. Only the claude-native agent terminal's watcher calls
        it — see :meth:`_start_terminal_activity_watcher`.

        :param publisher: Callable ``(session_id, status, blocked_on) ->
            None`` where *status* is ``"running"`` or ``"idle"`` and
            *blocked_on* is a short reason the agent is parked on a dialog
            (e.g. ``"permission prompt"``), or ``None``. Edges inferred from
            the pane also pass ``inferred=True``.
        :param accepts_inferred_status: Whether the server keeps an inferred edge
            from reopening a finished turn. Inference stays off until it does.
        """
        self._session_status_publisher = publisher
        self._accepts_inferred_status = accepts_inferred_status

    def status_edge_observed_at(self, session_id: str) -> float | None:
        """When the watcher observed the status edge being published right now.

        Set on the event loop just before the publisher runs and cleared after it returns, so
        it is only readable while that edge is being recorded.

        :param session_id: Session whose edge is being recorded.
        :returns: ``time.monotonic()`` at observation, or ``None`` outside a watcher edge.
        """
        return self._status_observed_at.get(session_id)

    def set_claude_approval_wait_resolver(
        self, resolver: ClaudeApprovalWaitResolver | None
    ) -> None:
        """Install the callback that closes a Claude hook's web prompt.

        Invoked on the event loop. ``resolver(session_id, elicitation_id=eid)``
        releases that one elicitation.

        :param resolver: Callback, or ``None`` to remove it.
        """
        self._claude_approval_wait_resolver = resolver

    def set_session_failure_publisher(self, publisher: Callable[[str, str], None]) -> None:
        """Publish a native status failure with its available error detail on the event loop."""
        self._session_failure_publisher = publisher

    def set_session_background_publisher(
        self,
        publisher: Callable[[str, bool], None],
    ) -> None:
        """Install the background-shell publisher for claude-native sessions.

        Invoked on the event loop, like the session-status publisher, when
        Claude's status file starts or stops reporting a background shell that
        outlives the turn.

        :param publisher: Callable ``(session_id, running) -> None``.
        """
        self._session_background_publisher = publisher

    def set_terminal_exit_publisher(
        self,
        publisher: Callable[[TerminalExitEvent], None],
    ) -> None:
        """Install the terminal-exit publisher.

        The runner passes a callback that publishes resource/session lifecycle
        events when a watched terminal disappears. It is invoked on the event
        loop, not on the watcher thread.

        Mental model:
            required terminal:
                If this terminal dies, the session is dead.

            auxiliary terminal:
                If this terminal dies, only this terminal resource is gone.

        :param publisher: Callable receiving a :class:`TerminalExitEvent`.
        """
        self._terminal_exit_publisher = publisher

    async def wait_for_terminal_exit_cleanup(self) -> None:
        """Await the scheduled terminal-exit cleanup to completion so its
        ``session.resource.deleted`` publish is observable without polling.

        Single-shot: the "scheduled" event is never cleared, so this
        synchronizes on one terminal exit, not a sequence of them.
        """
        await self._terminal_exit_scheduled.wait()
        tasks = list(self._terminal_exit_tasks)
        if tasks:
            await asyncio.gather(*tasks)

    def _set_session_status_memo(
        self, session_id: str, status: str, *, record_activity: bool = True
    ) -> None:
        """Record the session's latest PTY status for exit classification."""
        with self._lock:
            self._set_session_status_memo_locked(session_id, status, record_activity)

    def _set_session_status_memo_locked(
        self, session_id: str, status: str, record_activity: bool
    ) -> None:
        if record_activity and status in {"running", "waiting"}:
            if session_id not in self._active_session_turns:
                self._session_turn_generation[session_id] = (
                    self._session_turn_generation.get(session_id, 0) + 1
                )
            self._active_session_turns.add(session_id)
            self._session_activity_epoch[session_id] = (
                self._session_activity_epoch.get(session_id, 0) + 1
            )
        if status in {"idle", "failed"}:
            self._active_session_turns.discard(session_id)
            self._prompted_session_turns.discard(session_id)
        self._last_session_status[session_id] = status

    def _note_session_turn_start(self, session_id: str) -> None:
        with self._lock:
            self._prompted_session_turns.add(session_id)
            self._set_session_status_memo_locked(session_id, "running", True)

    def _take_session_status_memo(self, session_id: str) -> str | None:
        """Pop and return the session's recorded PTY status (or ``None``)."""
        return self._take_session_exit_status(session_id)[0]

    def _take_session_exit_status(self, session_id: str) -> tuple[str | None, str | None]:
        """Pop the session's status state, returning ``(memo, last published status)``."""
        with self._lock:
            self._active_session_turns.discard(session_id)
            self._prompted_session_turns.discard(session_id)
            published = self._published_session_status.pop(session_id, None)
            self._status_pollers.pop(session_id, None)
            self._background_agent_readers.pop(session_id, None)
            memo = self._last_session_status.pop(session_id, None)
            return memo, published[0] if published is not None else None

    def _claim_status_edge(
        self,
        session_id: str,
        status: str,
        blocked_on: str | None,
        *,
        explicit_activity: bool = False,
        replay_activity_epoch: int | None = None,
        ended_with_shells: bool = False,
    ) -> bool:
        """Record an edge as published, reporting whether it was a change.

        Keyed on the ``(status, blocked_on)`` pair so a session that stays
        ``running`` while it parks on a dialog still delivers the reason.

        :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
        :param status: Status about to be published, e.g. ``"running"``.
        :param blocked_on: Reason the agent is parked, or ``None``.
        :param explicit_activity: Record native working state, even if deduplicated.
        :param replay_activity_epoch: Activity at an unchanged native read; a replay
            cannot clear failure or overwrite work that started after that read.
        :param ended_with_shells: Idle from a working report that only background
            shells outlive; it cannot end a turn a prompt started since the last idle.
        :returns: ``True`` when this differs from the last published edge
            (so the caller should publish), ``False`` when it is a duplicate.
        """
        with self._lock:
            if ended_with_shells and session_id in self._prompted_session_turns:
                return False
            published = self._published_session_status.get(session_id)
            if replay_activity_epoch is not None and (
                self._session_activity_epoch.get(session_id, 0) != replay_activity_epoch
                or (published is not None and published[0] == "failed")
            ):
                return False
            if explicit_activity:
                self._set_session_status_memo_locked(session_id, status, True)
            if published == (status, blocked_on):
                return False
            self._published_session_status[session_id] = (status, blocked_on)
            if not explicit_activity:
                self._set_session_status_memo_locked(session_id, status, False)
            return True

    def _published_status_edge(self, session_id: str) -> tuple[str, str | None] | None:
        """Return the last ``(status, blocked_on)`` edge published for a session."""
        with self._lock:
            return self._published_session_status.get(session_id)

    def _active_turn_generation(self, session_id: str) -> int | None:
        """Return the active turn's generation, or ``None`` between turns."""
        with self._lock:
            return self._active_turn_generation_locked(session_id)

    def _claim_inferred_status_edge(
        self,
        session_id: str,
        expected: tuple[str, str | None] | None,
        turn: int,
        claimed: tuple[str, str | None],
    ) -> bool:
        """Compare-and-set an inferred edge while its turn is still active.

        :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
        :param expected: Edge the caller based its inference on.
        :param turn: Turn generation the inference was made in.
        :param claimed: Edge to record, e.g. ``("running", "terminal prompt")``.
        :returns: ``True`` when *expected* was still published in *turn* and
            is replaced.
        """
        with self._lock:
            if (
                self._published_session_status.get(session_id) != expected
                or self._active_turn_generation_locked(session_id) != turn
            ):
                return False
            self._published_session_status[session_id] = claimed
            return True

    def _inferred_status_edge_is_current(
        self, session_id: str, edge: tuple[str, str | None], turn: int
    ) -> bool:
        """Whether *edge* is still published during active turn *turn*."""
        with self._lock:
            return (
                self._published_session_status.get(session_id) == edge
                and self._active_turn_generation_locked(session_id) == turn
            )

    def _active_turn_generation_locked(self, session_id: str) -> int | None:
        if session_id not in self._active_session_turns:
            return None
        return self._session_turn_generation.get(session_id, 0)

    def _sync_status_edge(self, session_id: str, status: str) -> None:
        """Adopt an external status and let native state reconcile a missing edge."""
        with self._lock:
            self._published_session_status[session_id] = (status, None)
            poller = self._status_pollers.get(session_id)
        # Replayed native state is guarded separately from genuine transitions.
        if status != "failed" and poller is not None:
            poller.resync()

    def resync_session_statuses(self) -> None:
        """Re-arm every status source so it republishes what it already sent.

        Called after the runner's tunnel reconnects. A server recycle (deploy,
        crash, replica failover) restarts the *listener*, wiping its in-memory
        status cache — but this runner keeps running, so every dedup baseline
        still asserts the pre-restart edge was delivered. Nothing re-asserts on
        its own: Claude's status file is written only when its value *changes*,
        and the pane watcher's edges are coalesced, so a session mid-turn during
        the restart would sit on a stale ``idle`` until its next turn boundary —
        no spinner, no stop button, for the rest of the turn.

        Dropping the published-edge baselines here makes the next poll publish
        the current status verbatim. The claude-native pollers are re-armed too:
        they hold their own edge/mtime baselines on the watcher thread, so
        clearing only this side would leave them silent.

        Deliberately does NOT clear ``_last_session_status`` — that memo
        classifies terminal exits (clean vs mid-turn crash) and is unrelated to
        what the server has heard.
        """
        with self._lock:
            sessions = sorted(self._published_session_status)
            self._published_session_status.clear()
            pollers = list(self._status_pollers.values())
        for poller in pollers:
            poller.resync()
        if sessions or pollers:
            _logger.info(
                "Re-arming session status after tunnel reconnect: "
                "cleared_edges=%d pollers=%d sessions=%s",
                len(sessions),
                len(pollers),
                sessions,
                extra={"session_id": runner_primary_session_id()},
            )

    def session_activity_epoch(self, session_id: str) -> int:
        """Count explicit turn activity, retaining it after idle or terminal exit."""
        with self._lock:
            return self._session_activity_epoch.get(session_id, 0)

    def session_turn_is_active(self, session_id: str) -> bool:
        """Whether an explicitly observed turn is unfinished, excluding pane repaints."""
        with self._lock:
            return session_id in self._active_session_turns

    def session_has_background_agents(self, session_id: str) -> bool:
        """Whether a settled Claude turn still has a background agent working.

        Such a session reports ``waiting`` so it accepts follow-ups, but its
        turn is over, so this is what keeps idle shutdown and the pane reaper
        off the agent's pane.
        """
        with self._lock:
            poller = self._status_pollers.get(session_id)
        return poller is not None and poller.holding_background_agents

    def session_background_agents(self, session_id: str) -> list[dict[str, object]]:
        """Display fields of the background agents a settled Claude turn left running.

        :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
        :returns: One entry per agent the turn's ``Stop`` named, e.g.
            ``[{"id": "a1", "type": "subagent", "description": "Audit"}]``;
            empty when the session is not waiting on one.
        """
        with self._lock:
            poller = self._status_pollers.get(session_id)
            reader = self._background_agent_readers.get(session_id)
        if poller is None or reader is None or not poller.holding_background_agents:
            return []
        return reader.agents

    def note_session_turn_started(self, session_id: str) -> None:
        """Mark a session as having an in-flight turn.

        Closes the window between a new turn starting and the watcher's first
        ``running`` edge: without it, a crash in that gap would read the prior
        turn's stale ``idle`` and be misclassified as a clean shutdown. The
        watcher flips the memo back to ``idle`` once the turn completes.

        :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
        """
        self._note_session_turn_start(session_id)
        self._note_terminal_status(session_id, "running", "runner_turn_start")

    def note_external_session_status(self, session_id: str, status: str) -> None:
        """Record a terminal-observed external status for exit classification.

        Structured native forwarders can know turn completion more reliably than
        a PTY diff heuristic. Keep the required-terminal exit memo aligned so a
        terminal that closes after a forwarded ``idle`` edge is treated as a
        clean shutdown, while ``running`` / ``waiting`` still classify a later
        exit as mid-turn.

        Also adopts *status* as the watcher's dedup baseline and re-arms its
        native poller after nonfailure edges. Unchanged reads reconcile a lost
        edge, but cannot clear a failure or overwrite newer activity.

        :param session_id: Session/conversation identifier, e.g. ``"conv_abc"``.
        :param status: External native status, e.g. ``"running"`` or ``"idle"``.
        """
        if status in {"idle", "failed"}:
            self._set_session_status_memo(session_id, status)
        elif status == "running":
            self._note_session_turn_start(session_id)
        elif status == "waiting":
            self._set_session_status_memo(session_id, "running")
        self._sync_status_edge(session_id, status)
        self._note_terminal_status(session_id, status, "forwarded_status")

    def _note_terminal_status(self, session_id: str, status: str, source: str) -> None:
        """Attach external status edges to the owning Claude terminal's history."""
        if self._terminal_registry is None:
            return
        for entry in self._terminal_registry.list_for_conversation(session_id):
            try:
                terminal_id = terminal_resource_id(entry.terminal_name, entry.session_key)
                if (
                    self.terminal_resource_role(session_id, terminal_id)
                    == CLAUDE_NATIVE_TERMINAL_ROLE
                ):
                    entry.instance.lifecycle_trace.note_status(status, source)
            except Exception as exc:  # noqa: BLE001 - diagnostics cannot affect status handling.
                _logger.debug("Terminal status telemetry failed (%s)", type(exc).__name__)

    def wake_session_terminal_watchers(self, session_id: str) -> None:
        """Return native agent terminals' idle watchers to their base cadence.

        A backed-off watcher polls tmux slowly; on a new turn the session
        status must track Claude promptly, so wake the status-emitting
        terminals' watchers at the turn edge. Generic terminals are left alone
        — their backoff is governed by pane quiescence and keystroke sends.
        """
        if self._terminal_registry is None:
            return
        for entry in self._terminal_registry.list_for_conversation(session_id):
            try:
                terminal_id = terminal_resource_id(entry.terminal_name, entry.session_key)
                if (
                    self.terminal_resource_role(session_id, terminal_id)
                    not in _STATUS_EMITTING_TERMINAL_ROLES
                ):
                    continue
                entry.instance.wake_idle_watcher(expect_output=True)
            except Exception as exc:  # noqa: BLE001 - waking is best-effort.
                _logger.debug("Terminal watcher wake failed for %s: %s", entry.terminal_name, exc)

    def note_terminal_control_request(self, session_id: str, action: str) -> None:
        """Record explicit runner requests separately from process exit and cleanup."""
        if self._terminal_registry is None:
            return
        for entry in self._terminal_registry.list_for_conversation(session_id):
            try:
                terminal_id = terminal_resource_id(entry.terminal_name, entry.session_key)
                if (
                    self.terminal_resource_role(session_id, terminal_id)
                    != CLAUDE_NATIVE_TERMINAL_ROLE
                ):
                    continue
                entry.instance.lifecycle_trace.note_request(action, "runner_request")
                if not _logger.isEnabledFor(logging.INFO):
                    continue
                _logger.info(
                    "Native terminal control requested: %s",
                    action,
                    extra=debug_event(
                        "native_terminal_control_requested",
                        session_id=session_id,
                        terminal_id=terminal_id,
                        terminal_instance_id=entry.instance.diagnostic_id,
                        action=action,
                        **_terminal_lifecycle_context(entry.instance, CLAUDE_NATIVE_TERMINAL_ROLE),
                    ),
                )
            except Exception as exc:  # noqa: BLE001 - diagnostics cannot prevent control requests.
                _logger.debug("Native terminal control telemetry failed (%s)", type(exc).__name__)

    @property
    def terminal_registry(self) -> TerminalRegistry | None:
        """The wrapped terminal registry."""
        return self._terminal_registry

    def terminal_resource_role(
        self,
        session_id: str,
        terminal_id: str,
    ) -> str | None:
        """Return the internal role marker for a terminal resource.

        Role markers are runner-private state used to distinguish
        runner-owned native terminals from generic terminals with the same
        public id. They are intentionally not projected into public resource
        metadata.

        :param session_id: Session/conversation identifier, e.g.
            ``"conv_abc123"``.
        :param terminal_id: Opaque terminal resource id, e.g.
            ``"terminal_codex_main"``.
        :returns: Role marker such as ``"codex-native"``, or ``None``.
        """
        with self._lock:
            return self._terminal_roles.get((session_id, terminal_id))

    def list_resources(
        self,
        session_id: str,
        *,
        resource_type: Literal["environment", "terminal", "file"] | None = None,
        agent_spec: AgentSpec | None = None,
    ) -> PagedList[SessionResourceView]:
        """List all resources for a session.

        Includes the logical default environment, running terminals,
        and terminal-specific environments.  When *agent_spec* is
        provided and has no ``os_env``, the default environment
        resource is omitted from the listing.

        :param session_id: Session/conversation identifier.
        :param resource_type: Optional filter by resource type.
        :param agent_spec: Optional agent spec.  When provided and
            ``agent_spec.os_env`` is ``None``, the logical default
            environment resource is suppressed.  ``None`` (the default)
            preserves legacy behaviour and always includes the default
            environment.
        :returns: Paginated list of session resources.
        """
        primary_os_env_spec = (
            getattr(agent_spec, "os_env", None) if agent_spec is not None else None
        )
        has_os_env = agent_spec is None or primary_os_env_spec is not None
        page = list_session_resources_from_terminal_registry(
            session_id,
            self._terminal_registry,
            has_os_env=has_os_env,
            primary_os_env_spec=primary_os_env_spec,
        )
        if resource_type is not None:
            return filter_resources_by_type(page, resource_type)
        return page

    def get_resource(
        self,
        session_id: str,
        resource_id: str,
    ) -> SessionResourceView | None:
        """Find a single resource by id.

        :param session_id: Session/conversation identifier.
        :param resource_id: Opaque resource id,
            e.g. ``"default"`` or ``"terminal_bash_s1"``.
        :returns: The matching resource or ``None``.
        """
        page = list_session_resources_from_terminal_registry(
            session_id,
            self._terminal_registry,
        )
        return get_resource_by_id(page, resource_id)

    async def get_terminal_resource(
        self,
        session_id: str,
        terminal_id: str,
    ) -> SessionResourceView | None:
        """
        Return a terminal resource after verifying tmux is still alive.

        ``TerminalInstance.running`` is an optimistic in-memory flag.
        A terminal command can exit and take down the tmux server before
        any send/read/close path updates that flag. Terminal GET uses
        this method so clients do not reconnect to a stale socket that
        can only print tmux's ``"no sessions"`` error.

        The ``is_alive()`` subprocess probe is cached for a short TTL
        so rapid polling from web clients does not fork a ``tmux
        has-session`` process on every request. The result belongs to the
        probed instance; a replacement at the same resource id needs its own probe.

        :param session_id: Session/conversation identifier.
        :param terminal_id: Opaque terminal resource id,
            e.g. ``"terminal_claude_main"``.
        :returns: A terminal resource view when the matching tmux
            server is alive; otherwise ``None``.
        """
        if self._terminal_registry is None:
            return None

        for entry in self._terminal_registry.list_for_conversation(
            session_id,
        ):
            if terminal_resource_id(entry.terminal_name, entry.session_key) != terminal_id:
                continue
            if not entry.instance.running:
                return None

            cache_key = f"{session_id}:{terminal_id}"
            cached = self._is_alive_cache.get(cache_key)
            if cached is entry.instance:
                return terminal_resource_view(session_id, entry)

            alive = await entry.instance.is_alive()
            if alive:
                self._is_alive_cache[cache_key] = entry.instance
            else:
                self._is_alive_cache.pop(cache_key, None)
                return None
            return terminal_resource_view(session_id, entry)
        return None

    def codex_skills_dir(self, session_id: str) -> Path:
        """Return the stable, private skills-only directory owned by this session."""
        with self._lock:
            return self._codex_skills_dir_locked(session_id)

    def _codex_skills_dir_locked(self, session_id: str) -> Path:
        """Allocate the session's skills directory while holding ``_lock``."""
        from omnigent.inner.codex_staging import CODEX_SKILLS_PREFIX

        directory = self._codex_skills_dirs.get(session_id)
        if directory is None:
            directory = tempfile.TemporaryDirectory(
                prefix=CODEX_SKILLS_PREFIX, dir=Path(tempfile.gettempdir()).resolve()
            )
            self._codex_skills_dirs[session_id] = directory
        return Path(directory.name)

    def resolve_environment(
        self,
        session_id: str,
        environment_id: str,
        agent_spec: AgentSpec | None = None,
    ) -> OSEnvironment:
        """Resolve an environment id to a live OSEnvironment.

        For ``DEFAULT_ENVIRONMENT_ID``, lazily creates the primary
        environment from the agent spec (or synthesizes a default).
        For terminal environment ids, resolves from the terminal
        registry.

        :param session_id: Session/conversation identifier.
        :param environment_id: Environment resource id.
        :param agent_spec: Agent spec for primary env creation.
        :returns: The live :class:`OSEnvironment`.
        :raises ValueError: If the environment id cannot be resolved.
        """
        if environment_id == DEFAULT_ENVIRONMENT_ID:
            return self._resolve_primary(session_id, agent_spec)

        if self._terminal_registry is not None:
            for entry in self._terminal_registry.list_for_conversation(
                session_id,
            ):
                if not entry.instance.running:
                    continue
                env_id = terminal_environment_resource_id(
                    entry.terminal_name,
                    entry.session_key,
                )
                if env_id == environment_id and entry.instance.os_env is not None:
                    return entry.instance.os_env

        raise ValueError(f"Environment {environment_id!r} not found for session {session_id!r}")

    async def lease_tool_environment(
        self, session_id: str, spec: OSEnvSpec, *, for_shell: bool = False
    ) -> ToolEnvironmentLease | None:
        """Lease the session's reusable ``sys_os_*`` environment for one call.

        Reuse keeps the helper process warm across calls; a changed spec
        replaces the environment.

        :param session_id: Session/conversation identifier.
        :param spec: Effective spec for this call, with a concrete cwd.
        :param for_shell: Require an independently contained Linux shell request.
        :returns: The lease, or ``None`` while another call holds it so
            concurrent calls fall back to their own environment.
        """
        from omnigent.inner.os_env import create_os_environment

        replaced: OSEnvironment | None = None
        # Resolution follows symlinks in the spec's paths, so compare a fresh one.
        cwd = Path(spec.cwd or ".").resolve(strict=False)
        sandbox = resolve_sandbox(spec, cwd)
        launcher = None
        if for_shell:
            from omnigent.inner._bwrap_shell_request import request_launcher

            if spec.fork or spec.start_in_scratch:
                return None
            launcher = await asyncio.to_thread(request_launcher, sandbox)
            if launcher is None:
                return None
        with self._lock:
            lease = self._tool_envs.get(session_id)
            if (
                lease is None
                or lease.spec != spec
                or lease.environment.cwd != cwd
                or lease.sandbox != sandbox
            ):
                environment = create_os_environment(
                    spec,
                    sandbox_policy=sandbox,
                    additional_read_roots=[self._codex_skills_dir_locked(session_id)],
                    relaunch_when_stale=True,
                )
                if environment is None:
                    raise RuntimeError(f"Failed to create OS environment for {session_id!r}")
                # A leased environment is closed by its holder on release.
                if lease is not None and not lease.leased:
                    replaced = lease.environment
                lease = ToolEnvironmentLease(
                    self, session_id, deepcopy(spec), deepcopy(sandbox), environment
                )
                self._tool_envs[session_id] = lease
            elif lease.leased:
                lease = None
            if lease is not None:
                lease.leased = True
                lease.shell_launcher = launcher
        if replaced is not None:
            try:
                await run_sync_cleanup(
                    replaced.close, component="runner_tool_os_env", session_id=session_id
                )
            except BaseException:
                # The caller never receives the lease; it may already be retired.
                if lease is not None:
                    await lease.release(reusable=False)
                raise
        return lease

    async def _release_tool_environment(
        self, lease: ToolEnvironmentLease, *, reusable: bool
    ) -> None:
        """Return *lease*; close its environment if stale or not reusable."""
        with self._lock:
            lease.leased = False
            current = self._tool_envs.get(lease.session_id) is lease
            if current and not reusable:
                del self._tool_envs[lease.session_id]
        if not (current and reusable):
            await run_sync_cleanup(
                lease.environment.close,
                component="runner_tool_os_env",
                session_id=lease.session_id,
            )

    def uses_copy_on_write(self, session_id: str) -> bool:
        """Preserve disposable semantics if a later spec lookup is unavailable."""
        with self._lock:
            environment = self._primary_envs.get(session_id)
            return bool(
                getattr(getattr(environment, "sandbox", None), "copy_on_write_roots", None)
            )

    def _resolve_terminal_environment(self, session_id: str, spec: OSEnvSpec) -> OSEnvironment:
        """Resolve the environment shared by inherited terminals and file tools."""
        return self._resolve_primary(session_id, None, os_env_spec=spec)

    def _resolve_primary(
        self,
        session_id: str,
        agent_spec: AgentSpec | None,
        *,
        os_env_spec: OSEnvSpec | None = None,
    ) -> OSEnvironment:
        """Get or create the primary OSEnvironment for a session.

        :param session_id: Session/conversation identifier.
        :param agent_spec: Agent spec for env creation.
        :returns: The primary :class:`OSEnvironment`.
        """
        with self._lock:
            requested_spec = os_env_spec or getattr(agent_spec, "os_env", None)
            if requested_spec is not None:
                requested_spec = self._effective_primary_spec(session_id, requested_spec)
            cached = self._primary_envs.get(session_id)
            if cached is not None:
                previous_spec = self._primary_env_specs.get(session_id)
                requested_cow = (
                    requested_spec is not None
                    and requested_spec.sandbox is not None
                    and any(p.copy_on_write for p in requested_spec.sandbox.write_path_specs)
                )
                cached_cow = bool(
                    getattr(getattr(cached, "sandbox", None), "copy_on_write_roots", None)
                )
                if requested_spec is not None and (requested_cow or cached_cow):
                    if previous_spec is None and not cached_cow:
                        # The filesystem panel may create a host read view before
                        # the agent's sandbox configuration becomes available.
                        cached.close()
                        self._primary_envs.pop(session_id)
                    elif previous_spec != requested_spec:
                        raise ValueError(
                            "Cannot change an active copy-on-write environment; "
                            "start a new session"
                        )
                    else:
                        return cached
                else:
                    return cached

            os_env = (
                self._create_primary_env(session_id, agent_spec, os_env_spec=os_env_spec)
                if os_env_spec is not None
                else self._create_primary_env(session_id, agent_spec)
            )
            self._primary_envs[session_id] = os_env
            self._primary_env_specs[session_id] = deepcopy(requested_spec)
            return os_env

    def _effective_primary_spec(self, session_id: str, spec: OSEnvSpec) -> OSEnvSpec:
        """Use the same workspace identity for tools and inherited terminals."""
        if self._runner_workspace is not None:
            cwd = (
                _contained_session_dir(self._runner_workspace, session_id)
                if self._per_session_workspace
                else str(self._runner_workspace)
            )
        elif spec.cwd is None or spec.cwd in ("", ".", "./"):
            cwd = _session_workspace(session_id)
        else:
            cwd = spec.cwd
        return replace(spec, cwd=str(Path(cwd).resolve()))

    def _create_primary_env(
        self,
        session_id: str,
        agent_spec: AgentSpec | None,
        *,
        os_env_spec: OSEnvSpec | None = None,
    ) -> OSEnvironment:
        """Create a new primary OSEnvironment.

        Follows the creation policy from the design:
        1. If agent_spec.os_env exists, clone it
        2. Resolve cwd to session workspace if unset
        3. If agent_spec is None, synthesize a default spec

        The default branch (no agent_spec) serves the
        filesystem-resource endpoints — a read view, never agent
        tool execution. Pin ``sandbox.type="none"`` so it can't
        inherit the Linux platform default (bwrap), which
        raises when the ``bwrap`` binary is missing and broke the
        working-folder panel for runners without it.

        :param session_id: Session/conversation identifier.
        :param agent_spec: Agent spec for env creation.
        :returns: The newly created :class:`OSEnvironment`.
        :raises ValueError: If ``agent_spec`` is provided but its
            ``os_env`` field is ``None``.  Callers must gate on
            ``os_env`` presence before materialising an environment.
        """
        from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
        from omnigent.inner.os_env import create_os_environment

        # Prefer the CLI launch workspace so that the OS environment
        # cwd matches the filesystem-registry watch path.  Fall back
        # to the per-session temp dir for remote/cloud runners that
        # have no workspace affinity.
        if self._runner_workspace is not None:
            if self._per_session_workspace:
                # Isolate sessions under the shared workspace.
                default_cwd = _contained_session_dir(self._runner_workspace, session_id)
                os.makedirs(default_cwd, mode=0o700, exist_ok=True)
                os.chmod(default_cwd, 0o700)  # ensure mode even if pre-existing
            else:
                default_cwd = str(self._runner_workspace)
        else:
            default_cwd = _session_workspace(session_id)
            # Restrict workspace visibility on shared hosts.
            os.makedirs(default_cwd, mode=0o700, exist_ok=True)
            os.chmod(default_cwd, 0o700)  # ensure mode even if pre-existing

        if agent_spec is not None or os_env_spec is not None:
            spec_os_env = (
                os_env_spec if os_env_spec is not None else getattr(agent_spec, "os_env", None)
            )
            if spec_os_env is None:
                raise ValueError(
                    "Agent spec has no os_env; cannot create a primary filesystem environment."
                )
            effective_spec = self._effective_primary_spec(session_id, spec_os_env)
            env = create_os_environment(
                effective_spec,
                additional_read_roots=[self._codex_skills_dir_locked(session_id)],
            )
            if env is not None:
                return env

        default_spec = OSEnvSpec(
            type="caller_process",
            cwd=default_cwd,
            sandbox=OSEnvSandboxSpec(type="none"),
        )
        env = create_os_environment(
            default_spec,
            additional_read_roots=[self._codex_skills_dir_locked(session_id)],
        )
        if env is None:
            raise RuntimeError(
                f"Failed to create default OS environment for session {session_id!r}"
            )
        return env

    def compute_default_env_root(
        self,
        session_id: str,
        agent_spec: AgentSpec | None,
    ) -> str | None:
        """Compute the resolved filesystem root for the default environment.

        Mirrors the cwd resolution logic in :meth:`_create_primary_env` without
        materializing the :class:`OSEnvironment`.  Safe to call from listing and
        single-fetch endpoints that must remain logical/lazy.

        Precedence (per
        designs/SESSION_WORKSPACE_SELECTION.md "How this maps onto runtime"):

        1. ``self._runner_workspace`` (sourced from
           ``OMNIGENT_RUNNER_WORKSPACE``) — when set, ALWAYS
           wins. Both CLI- and host-launched sessions populate it
           with the authoritative starting cwd; any spec cwd is
           treated as a session-create-time boundary, not a
           runtime override.
        2. The agent's absolute ``os_env.cwd``, when present and
           not a relative placeholder. Used for pure local runs
           that bypass the env-var path (e.g. unit tests that
           construct an ``AgentSpec`` directly).
        3. The per-session default workspace tmpdir.

        :param session_id: Session/conversation identifier.
        :param agent_spec: Agent spec for the session.  When provided and its
            ``os_env`` field is ``None``, the session has no filesystem and
            ``None`` is returned.  When ``None`` (dev/standalone mode) the
            default workspace path is returned.
        :returns: Resolved absolute root path string, or ``None`` when the
            session has no filesystem.
        """
        # No-os_env agents have no filesystem regardless of how the
        # runner was launched — keep that signal so the route layer
        # 404s on filesystem endpoints for headless agents.
        if agent_spec is not None:
            spec_os_env = getattr(agent_spec, "os_env", None)
            if spec_os_env is None:
                return None

        # Runner workspace wins when set. Per-session subdirectory
        # isolation is preserved so concurrent sessions
        # don't share a cwd.
        if self._runner_workspace is not None:
            if self._per_session_workspace:
                default_cwd = _contained_session_dir(self._runner_workspace, session_id)
            else:
                default_cwd = str(self._runner_workspace)
            return str(Path(default_cwd).resolve())

        # No runner workspace → fall back to the spec's cwd if it's
        # a real absolute path, otherwise the per-session tmpdir.
        if agent_spec is not None:
            spec_os_env = getattr(agent_spec, "os_env", None)
            cwd = getattr(spec_os_env, "cwd", None) if spec_os_env is not None else None
            if cwd is not None and cwd not in (".", "./"):
                return str(Path(cwd).resolve())

        # Last resort: compute path without os.makedirs — read-only computation.
        default_cwd = _session_workspace(session_id)
        return str(Path(default_cwd).resolve())

    async def launch_required_terminal(
        self,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        *,
        cwd_override: str | None = None,
        sandbox_override: str | None = None,
        parent_os_env: OSEnvSpec | None = None,
        resource_role: str | None = None,
        prepare_terminal: Callable[[TerminalInstance], Awaitable[None]] | None = None,
    ) -> SessionResourceView:
        """Launch a terminal required for the owning session to execute.

        Mental model:
            If this terminal dies, the session is dead.

        Use this when the terminal process is the session runtime, or an
        essential part of that runtime. This is agent-independent: callers
        declare a lifecycle relationship, not a vendor or harness type.
        """
        terminal_view = await self._launch_terminal_with_lifecycle(
            TerminalLifecycle.REQUIRED,
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            spec=spec,
            cwd_override=cwd_override,
            sandbox_override=sandbox_override,
            parent_os_env=parent_os_env,
            resource_role=resource_role,
            prepare_terminal=prepare_terminal,
        )
        if resource_role == CLAUDE_NATIVE_TERMINAL_ROLE:
            from omnigent.runner.session_instructions import restore_publication_authority

            # A reused pane can transfer while its liveness probe is awaited.
            with self._lock:
                if (
                    self._terminal_registry is not None
                    and self._terminal_registry.get(session_id, terminal_name, session_key)
                    is not None
                ):
                    restore_publication_authority(session_id)
        return terminal_view

    async def launch_auxiliary_terminal(
        self,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        *,
        cwd_override: str | None = None,
        sandbox_override: str | None = None,
        parent_os_env: OSEnvSpec | None = None,
        resource_role: str | None = None,
        agent_accessible: bool = False,
        prepare_terminal: Callable[[TerminalInstance], Awaitable[None]] | None = None,
    ) -> SessionResourceView:
        """Launch a terminal resource attached to the owning session.

        Mental model:
            If this terminal dies, only this terminal resource is gone.

        Use this for terminals that provide UI access, logs, debugging, REPLs,
        or optional interaction. This is agent-independent: callers declare a
        lifecycle relationship, not a vendor or harness type.
        """
        return await self._launch_terminal_with_lifecycle(
            TerminalLifecycle.AUXILIARY,
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            spec=spec,
            cwd_override=cwd_override,
            sandbox_override=sandbox_override,
            parent_os_env=parent_os_env,
            resource_role=resource_role,
            agent_accessible=agent_accessible,
            prepare_terminal=prepare_terminal,
        )

    async def _launch_terminal_with_lifecycle(
        self,
        lifecycle: TerminalLifecycle,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        cwd_override: str | None = None,
        sandbox_override: str | None = None,
        parent_os_env: OSEnvSpec | None = None,
        resource_role: str | None = None,
        agent_accessible: bool = False,
        prepare_terminal: Callable[[TerminalInstance], Awaitable[None]] | None = None,
    ) -> SessionResourceView:
        """Launch a terminal, then observe it with the requested lifecycle.

        *agent_accessible* applies only to an instance this call creates; an
        existing live instance for the key keeps its own origin.
        """
        if self._terminal_registry is None:
            raise RuntimeError("Terminal registry not configured")

        from omnigent.terminals.registry import TerminalExitedDuringLaunch

        spec = replace(spec, env={**spec.env, **self.client_surface_env(session_id)})
        launch_options: _TerminalLaunchOptions = {}
        if resource_role == CLAUDE_NATIVE_TERMINAL_ROLE and self._feature_flags.enabled(
            Feature.CLAUDE_OSC_STATUS
        ):
            launch_options["program_status_app"] = "claude-code"
        if prepare_terminal is not None:
            launch_options["prepare_terminal"] = prepare_terminal
        # Passed only when set, so a registry double without the keyword still launches.
        if agent_accessible:
            launch_options["agent_accessible"] = True
        try:
            instance = await self._terminal_registry.launch(
                conversation_id=session_id,
                terminal_name=terminal_name,
                session_key=session_key,
                spec=spec,
                parent_os_env=parent_os_env,
                cwd_override=cwd_override,
                sandbox_override=sandbox_override,
                **launch_options,
            )
        except TerminalExitedDuringLaunch as exc:
            await self._finalize_terminal_exit(
                session_id=session_id,
                terminal_name=terminal_name,
                session_key=session_key,
                lifecycle=lifecycle,
                instance=exc.instance,
                resource_role=resource_role,
                before_observation=True,
            )
            raise
        return await self._observe_terminal_with_lifecycle(
            lifecycle,
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            instance=instance,
            resource_role=resource_role,
        )

    async def observe_required_terminal(
        self,
        session_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
        *,
        resource_role: str | None = None,
    ) -> SessionResourceView:
        """Observe an existing terminal required for session execution.

        Mental model:
            If this terminal dies, the session is dead.
        """
        return await self._observe_terminal_with_lifecycle(
            TerminalLifecycle.REQUIRED,
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            instance=instance,
            resource_role=resource_role,
        )

    async def observe_auxiliary_terminal(
        self,
        session_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
        *,
        resource_role: str | None = None,
    ) -> SessionResourceView:
        """Observe an existing terminal attached to the owning session.

        Mental model:
            If this terminal dies, only this terminal resource is gone.
        """
        return await self._observe_terminal_with_lifecycle(
            TerminalLifecycle.AUXILIARY,
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            instance=instance,
            resource_role=resource_role,
        )

    async def _observe_terminal_with_lifecycle(
        self,
        lifecycle: TerminalLifecycle,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
        resource_role: str | None = None,
    ) -> SessionResourceView:
        """Project and observe an already-launched terminal instance."""
        if self._terminal_registry is None:
            raise RuntimeError("Terminal registry not configured")
        if not getattr(instance, "running", False) or not await instance.is_alive():
            from omnigent.terminals.registry import TerminalExitedDuringLaunch

            await self._finalize_terminal_exit(
                session_id=session_id,
                terminal_name=terminal_name,
                session_key=session_key,
                lifecycle=lifecycle,
                instance=instance,
                resource_role=resource_role,
                before_observation=True,
            )
            raise TerminalExitedDuringLaunch(instance)

        from omnigent.terminals.registry import TerminalListEntry

        resource_id = terminal_resource_id(terminal_name, session_key)
        with self._lock:
            previous = self._terminal_lifecycles.get((session_id, resource_id))
            if previous is not None and previous != lifecycle:
                raise RuntimeError(
                    f"terminal {terminal_name}:{session_key} for session {session_id} "
                    f"is already observed as {previous.value}"
                )
            self._terminal_lifecycles[(session_id, resource_id)] = lifecycle
            if resource_role is not None:
                self._terminal_roles[(session_id, resource_id)] = resource_role
        self._start_terminal_activity_watcher(
            session_id,
            terminal_name,
            session_key,
            instance,
            resource_role,
            lifecycle,
            replace=True,
        )
        return terminal_resource_view(
            session_id,
            TerminalListEntry(
                terminal_name=terminal_name,
                session_key=session_key,
                instance=instance,
            ),
        )

    def _start_terminal_activity_watcher(
        self,
        session_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
        resource_role: str | None,
        lifecycle: TerminalLifecycle,
        *,
        replace: bool = False,
    ) -> None:
        """Start (idempotently) the per-terminal pane-activity watcher.

        Drives the runner-determined "PTY had output" signal that powers
        the web terminal-activity badge, replacing the removed
        per-terminal client WS attach. The same watcher also reports
        unexpected terminal exit so resource/session lifecycle stays
        aligned with the underlying tmux process. No-op when no publisher
        is installed (e.g. embedded/test runners).

        For the claude-native *agent* terminal (``resource_role`` ==
        :data:`CLAUDE_NATIVE_TERMINAL_ROLE` or
        :data:`PI_NATIVE_TERMINAL_ROLE`) the same watcher also drives the
        session's working status: pane activity → ``running`` and a short
        quiescence → ``idle``, emitted via the session-status publisher.
        This PTY-derived status catches cases lifecycle hooks can miss
        because it observes the terminal directly. The status edges are
        gated to these roles so a side shell's output never flips the
        session's status.

        :param session_id: Session/conversation identifier.
        :param terminal_name: Terminal name from the agent spec.
        :param session_key: Per-launch session key.
        :param instance: The launched :class:`TerminalInstance`.
        :param resource_role: Runner-private role marker for this
            terminal, e.g. :data:`CLAUDE_NATIVE_TERMINAL_ROLE`, or
            ``None`` for a generic terminal (activity badge only).
        :param lifecycle: Required/auxiliary relationship between this
            terminal and the owning session.
        :param replace: Whether to replace an existing watcher so callbacks
            can be rebound after terminal ownership transfer.
        """
        activity_publisher = self._terminal_activity_publisher
        status_publisher = self._session_status_publisher
        failure_publisher = self._session_failure_publisher
        background_publisher = self._session_background_publisher
        exit_publisher = self._terminal_exit_publisher
        # Status edges are derived only from native agent terminals — a
        # generic shell's output must not move the session's working status.
        emit_status = (
            status_publisher is not None and resource_role in _STATUS_EMITTING_TERMINAL_ROLES
        )
        if activity_publisher is None and not emit_status and exit_publisher is None:
            return
        resource_id = terminal_resource_id(terminal_name, session_key)
        loop = asyncio.get_running_loop()

        def _owns_terminal() -> bool:
            return (
                self._terminal_registry is not None
                and self._terminal_registry.get(session_id, terminal_name, session_key) is instance
            )

        def _publish_activity() -> None:
            if activity_publisher is not None and _owns_terminal():
                activity_publisher(session_id, resource_id)

        # Monotonic time of the last activity pulse published for this
        # terminal, mutated only on the watcher daemon thread (so no lock),
        # used to throttle emissions to at most one per
        # :data:`_TERMINAL_ACTIVITY_EMIT_MIN_INTERVAL_SECONDS`. ``None``
        # means "never emitted", so the first changed tick always fires.
        last_activity_emit: dict[str, float | None] = {"value": None}

        def _status_observation(replay: bool = False) -> tuple[object, ...] | None:
            with contextlib.suppress(Exception):
                report = getattr(status_poller, "_last", None)
                if report is not None:
                    return ("osc", replay, report.state, None, None)
                fallback = getattr(status_poller, "_fallback", status_poller)
                s = getattr(fallback, "_last_status", None)
                if s is not None:
                    return ("status_file", replay, s.raw_status, s.status_updated_at, s.updated_at)
            return None

        def _publish_status_if_current(
            status: str,
            blocked_on: str | None,
            failure_detail: str | None = None,
            observation: tuple[object, ...] | None = None,
            observed_at: float | None = None,
        ) -> None:
            if not _owns_terminal():
                return
            try:
                if observed_at is not None:
                    # Read by the runner while it records this edge, so a prompt shown after
                    # the watcher saw the status is not taken as closed by it.
                    self._status_observed_at[session_id] = observed_at
                if (
                    status == "failed"
                    and failure_detail is not None
                    and failure_publisher is not None
                ):
                    failure_publisher(session_id, failure_detail)
                elif status_publisher is not None:
                    status_publisher(session_id, status, blocked_on)
            finally:
                self._status_observed_at.pop(session_id, None)
            if observation is not None:
                with contextlib.suppress(Exception):
                    _logger.info(
                        "Claude native status published: session=%s status=%s source=%s "
                        "replay=%s raw=%s statusUpdatedAt=%s updatedAt=%s",
                        session_id,
                        status,
                        *observation,
                        extra={"session_id": session_id},
                    )

        def _publish_status(
            status: str,
            blocked_on: str | None = None,
            *,
            record_activity: bool = False,
            failure_activity_epoch: int | None = None,
            failure_detail: str | None = None,
            replay_activity_epoch: int | None = None,
            observation: tuple[object, ...] | None = None,
            ended_with_shells: bool = False,
        ) -> None:
            if status_publisher is None:
                return
            observed_at = _monotonic()
            if record_activity and observation is None:
                observation = _status_observation()
            if status == "failed":
                if failure_activity_epoch is None:
                    epoch = self.session_activity_epoch(session_id)
                    loop.call_soon_threadsafe(
                        lambda: _publish_status(
                            status,
                            blocked_on,
                            record_activity=record_activity,
                            failure_activity_epoch=epoch,
                            failure_detail=failure_detail,
                            observation=observation,
                        )
                    )
                    return
                # A hook or another turn may arrive while the watcher callback is queued.
                if (
                    not self.session_turn_is_active(session_id)
                    or self.session_activity_epoch(session_id) != failure_activity_epoch
                ):
                    return
            if not _owns_terminal():
                return
            # A ``waiting`` hold comes after Claude's turn ended, so only
            # ``running`` reopens the turn.
            explicit_activity = record_activity and status == "running"
            if not self._claim_status_edge(
                session_id,
                status,
                blocked_on,
                explicit_activity=explicit_activity,
                replay_activity_epoch=replay_activity_epoch,
                ended_with_shells=ended_with_shells,
            ):
                return
            with contextlib.suppress(Exception):
                reader = getattr(instance, "program_status", None)
                instance.lifecycle_trace.note_status(
                    status,
                    "program_status"
                    if record_activity and reader is not None and reader.status is not None
                    else "claude_status_file"
                    if record_activity
                    else "pane_activity",
                )
            if status == "failed" or replay_activity_epoch is not None:
                _publish_status_if_current(
                    status, blocked_on, failure_detail, observation, observed_at
                )
            else:
                loop.call_soon_threadsafe(
                    _publish_status_if_current, status, blocked_on, None, observation, observed_at
                )

        def _ended_with_shells(status: str) -> bool:
            return status == "idle" and getattr(status_poller, "idle_with_shells", False)

        def _publish_replayed_status(status: str, blocked_on: str | None) -> None:
            if status_poller is None:
                return
            observation_version = status_poller.observation_version
            observation = _status_observation(True)
            epoch = self.session_activity_epoch(session_id)
            ended_with_shells = _ended_with_shells(status)

            def publish() -> None:
                # Compare and publish on the loop, without yielding to a newer turn.
                if status_poller.observation_version != observation_version:
                    return
                _publish_status(
                    status,
                    blocked_on,
                    record_activity=True,
                    replay_activity_epoch=epoch,
                    observation=observation,
                    ended_with_shells=ended_with_shells,
                )

            loop.call_soon_threadsafe(publish)

        def _structured_status_active() -> bool:
            # Explicit Claude state owns the indicator; pane changes still drive
            # activity badges and process-death detection.
            return status_poller is not None and status_poller.active

        def _may_report_background(running: bool) -> bool:
            # Only the session's current, running terminal reports shells. A
            # replacement, or the session a pane moved to, reports its own; a
            # terminal that stopped may still clear them, never set them.
            current = (
                self._terminal_registry.get(session_id, terminal_name, session_key)
                if self._terminal_registry is not None
                else None
            )
            if current is instance:
                return instance.running or not running
            return not running and current is None and not instance.running

        def _publish_background_if_current(running: bool) -> None:
            if background_publisher is not None and _may_report_background(running):
                background_publisher(session_id, running)

        def _publish_background(running: bool) -> None:
            # Runs on the watcher thread; hop to the loop for the loop-only publisher.
            if background_publisher is None or not _may_report_background(running):
                return
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_publish_background_if_current, running)

        # Claude reports explicit state through OSC when opted in, with its
        # sessions/<pid>.json file as fallback. Other roles retain pane inference.
        def _resolve_approval_wait(elicitation_id: str) -> None:
            # Runs on the watcher thread; the resolver posts from the event loop.
            def deliver() -> None:
                if not _owns_terminal():
                    return
                resolver = self._claude_approval_wait_resolver
                if resolver is not None:
                    resolver(session_id, elicitation_id=elicitation_id)

            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(deliver)

        status_poller = (
            self._build_claude_native_status_poller(
                session_id=session_id,
                instance=instance,
                on_status=lambda status, blocked_on=None: _publish_status(
                    status,
                    blocked_on,
                    record_activity=True,
                    ended_with_shells=_ended_with_shells(status),
                ),
                on_replay=_publish_replayed_status,
                on_failure=lambda detail: _publish_status(
                    "failed", record_activity=True, failure_detail=detail
                ),
                on_background=_publish_background,
            )
            if emit_status and resource_role == CLAUDE_NATIVE_TERMINAL_ROLE
            else None
        )
        if status_poller is not None:
            with self._lock:
                self._status_pollers[session_id] = status_poller

        def _idle_poll_backoff_allowed() -> bool:
            # Claude's OSC report or status file is authoritative, so back off
            # tmux polling only once it reads idle, keeping the turn edge timely;
            # without either, pane quiescence alone governs backoff.
            if not _structured_status_active():
                return True
            assert status_poller is not None
            return status_poller.reports_idle

        input_ready_probe = _native_input_ready_probe(resource_role)
        native_input_ready = False
        # Claude stays "busy" when a dialog opens while a reply streams, so only
        # its hidden input box shows that the terminal now needs the person.
        hidden_input_box_watch = (
            _HiddenInputBoxWatch(_HIDDEN_INPUT_BOX_ALERT_SECONDS)
            if status_poller is not None
            else None
        )
        # A sent alert can reach chat after the next turn starts, so that turn clears it at once.
        inferred_alert_sent = False

        def _publish_inferred_running(
            expected: tuple[str, str | None] | None, turn: int, blocked_on: str | None
        ) -> None:
            claimed = ("running", blocked_on)
            if not _owns_terminal() or not self._claim_inferred_status_edge(
                session_id, expected, turn, claimed
            ):
                return

            def deliver() -> None:
                nonlocal inferred_alert_sent
                if not self._accepts_inferred_status():
                    # A reconnect since the claim means the stream would drop this edge.
                    if expected is not None:
                        self._claim_inferred_status_edge(session_id, claimed, turn, expected)
                    return
                # Completion, failure or a reported reason may land while this is queued.
                if (
                    status_publisher is not None
                    and _owns_terminal()
                    and self._inferred_status_edge_is_current(session_id, claimed, turn)
                ):
                    status_publisher(session_id, "running", blocked_on, inferred=True)
                    inferred_alert_sent = blocked_on is not None

            loop.call_soon_threadsafe(deliver)

        def _check_hidden_input_box(watch: _HiddenInputBoxWatch) -> None:
            from omnigent.harnesses.claude_native.bridge import claude_pane_input_box_shown

            edge = self._published_status_edge(session_id)
            alerting = edge == ("running", NATIVE_TERMINAL_PROMPT_BLOCKED_ON)
            turn = self._active_turn_generation(session_id)
            running_turn = (
                turn
                if (edge == ("running", None) or alerting) and _structured_status_active()
                else None
            )
            pane = instance.last_pane_text()
            if pane is None:
                return  # A blank or missing capture says nothing about the input box.
            # Shell mode and the history search count: the person is typing there.
            input_box_visible = claude_pane_input_box_shown(pane)
            hidden_too_long = watch.observe(
                input_box_visible=input_box_visible, running_turn=running_turn
            )
            if hidden_too_long and not alerting and running_turn is not None:
                _logger.info(
                    "Native input box hidden during a running turn",
                    extra=debug_event(
                        "native_input_box_hidden",
                        session_id=session_id,
                        harness=resource_role,
                        terminal_instance_id=instance.diagnostic_id,
                    ),
                )
                _publish_inferred_running(edge, running_turn, NATIVE_TERMINAL_PROMPT_BLOCKED_ON)
            elif turn is not None and (
                (alerting and input_box_visible)
                or (inferred_alert_sent and edge == ("running", None))
            ):
                _publish_inferred_running(edge, turn, None)

        last_wait_scan_at = 0.0

        def _release_prompts_gone_from_pane() -> None:
            # Backstop for an answer that closed the dialog before any blocked
            # report was seen: Claude never closes the lingering permission hook.
            # Only a pane captured after the grace, showing no dialog, counts.
            nonlocal last_wait_scan_at
            if (
                self._claude_approval_wait_resolver is None
                or status_poller is None
                or not status_poller.active
                or status_poller.blocked_on is not None
            ):
                return
            now = time.monotonic()
            if now - last_wait_scan_at < _STALE_PERMISSION_WAIT_SCAN_INTERVAL_S:
                return
            last_wait_scan_at = now
            try:
                from omnigent.harnesses.claude_native.bridge import (
                    _user_prompt_visible,
                    claude_pane_input_box_shown,
                    fresh_approval_wait_elicitations,
                )

                aged = [
                    marker
                    for marker in fresh_approval_wait_elicitations(session_id)
                    if marker.kind == "permission"
                    and marker.started_at is not None
                    and now - marker.started_at >= _STALE_PERMISSION_WAIT_GRACE_S
                ]
                if not aged:
                    return
                captured_at = getattr(instance, "_last_capture_at", None)
                pane = instance.last_pane_text() or ""
                # Affirmative evidence only: a mounted composer and no dialog controls. A
                # clipped or unrecognized dialog has no composer and must not read as gone.
                if (
                    not pane.strip()
                    or not claude_pane_input_box_shown(pane)
                    or _user_prompt_visible(pane)
                ):
                    return
                for marker in aged:
                    assert marker.started_at is not None
                    # A capture older than the grace may predate the dialog.
                    if (
                        isinstance(captured_at, float)
                        and captured_at >= marker.started_at + _STALE_PERMISSION_WAIT_GRACE_S
                    ):
                        _resolve_approval_wait(marker.elicitation_id)
            except Exception:
                _logger.debug(
                    "Stale approval-wait scan failed",
                    exc_info=True,
                    extra={"session_id": session_id},
                )

        def _on_tick() -> None:
            nonlocal native_input_ready
            if not _owns_terminal():
                return
            if status_poller is not None:
                status_poller.tick()
                if not _owns_terminal():
                    return
            if resource_role == CLAUDE_NATIVE_TERMINAL_ROLE:
                _release_prompts_gone_from_pane()
                try:
                    from omnigent.harnesses.claude_native.bridge import (
                        acknowledge_auto_mode_billing_notice,
                        auto_mode_billing_notice_visible,
                        bridge_dir_for_conversation_id,
                        bridge_dir_from_launch_args,
                    )

                    # Recheck a cached match before sending any acknowledgement.
                    if auto_mode_billing_notice_visible(instance.last_pane_text() or ""):
                        bridge_dir = bridge_dir_from_launch_args(instance.args)
                        if bridge_dir is None:
                            bridge_dir = bridge_dir_for_conversation_id(session_id)
                        acknowledge_auto_mode_billing_notice(
                            bridge_dir,
                            expected_socket_path=str(instance.socket_path),
                            expected_tmux_target=instance.tmux_target,
                        )
                except Exception:
                    _logger.debug(
                        "Claude auto-mode billing notice acknowledgement failed",
                        exc_info=True,
                        extra={"session_id": session_id},
                    )
            if input_ready_probe is not None and not native_input_ready:
                # Readiness logging must not stop the lifecycle watcher on failure.
                with contextlib.suppress(Exception):
                    if input_ready_probe(session_id, instance):
                        native_input_ready = True
                        _logger.info(
                            "Native input ready",
                            extra=debug_event(
                                "native_input_ready",
                                session_id=session_id,
                                harness=resource_role,
                                terminal_instance_id=instance.diagnostic_id,
                                terminal_launch_id=instance.lifecycle_trace.launch_id,
                                stage="native_input",
                            ),
                        )
            if hidden_input_box_watch is not None and not self._accepts_inferred_status():
                # Skipped reads may have shown the box, so restart the delay once accepted.
                hidden_input_box_watch.reset()
            elif hidden_input_box_watch is not None:
                # The alert is advisory; a probe failure must not stop the watcher.
                try:
                    _check_hidden_input_box(hidden_input_box_watch)
                except Exception:
                    _logger.debug(
                        "Hidden input box check failed",
                        exc_info=True,
                        extra={"session_id": session_id},
                    )

        def _on_activity() -> None:
            if not _owns_terminal():
                return
            with contextlib.suppress(Exception):
                instance.lifecycle_trace.note_activity()
            # Runs on the watcher daemon thread; hop to the loop so the
            # loop-only publishers (queue.put_nowait) are touched safely.
            #
            # Throttle the activity pulse to one per second: the
            # claude-native pane changes on nearly every 200ms poll while
            # Claude works, but the web badge only needs a pulse inside its
            # 1.5s window — emitting on every tick would push ~5 events/sec
            # of redundant traffic.
            if activity_publisher is not None:
                now = _monotonic()
                previous = last_activity_emit["value"]
                if (
                    previous is None
                    or now - previous >= _TERMINAL_ACTIVITY_EMIT_MIN_INTERVAL_SECONDS
                ):
                    last_activity_emit["value"] = now
                    loop.call_soon_threadsafe(_publish_activity)
            # Pane changed → the agent is working. Coalesce to the
            # idle→running edge so a continuously-redrawing pane doesn't
            # re-emit ``running`` every poll. Skipped once the status file owns
            # the session (see :func:`_structured_status_active`) — a post-turn prompt
            # redraw is not a new turn, and the file already said so.
            if emit_status and not _structured_status_active():
                _publish_status("running")

        def _on_exit() -> None:
            with contextlib.suppress(Exception):
                instance.lifecycle_trace.note_exit()
            # The pane's process is gone, which the status file cannot report —
            # a killed Claude never unlinks it, so the record survives holding
            # its last value. Retire the poller before classifying the exit so
            # that stale value can't keep owning the session's status.
            if status_poller is not None:
                status_poller.retire()

            def _schedule() -> None:
                task = asyncio.create_task(
                    self._handle_terminal_exit(
                        session_id=session_id,
                        terminal_name=terminal_name,
                        session_key=session_key,
                        lifecycle=lifecycle,
                        instance=instance,
                        resource_role=resource_role,
                        reached_input_ready=(
                            native_input_ready if input_ready_probe is not None else None
                        ),
                    )
                )
                self._terminal_exit_tasks.add(task)
                self._terminal_exit_scheduled.set()
                task.add_done_callback(self._terminal_exit_tasks.discard)
                task.add_done_callback(_log_terminal_exit_task_result)

            try:
                loop.call_soon_threadsafe(_schedule)
            except RuntimeError:
                _logger.debug(
                    "Event loop unavailable while handling terminal exit: "
                    "session=%s terminal=%s:%s",
                    session_id,
                    terminal_name,
                    session_key,
                )

        def _log_terminal_exit_task_result(task: asyncio.Task[None]) -> None:
            try:
                task.result()
            except asyncio.CancelledError:
                return
            except Exception:
                _logger.exception(
                    "Terminal exit cleanup failed: session=%s terminal=%s:%s",
                    session_id,
                    terminal_name,
                    session_key,
                )

        if not emit_status:
            needs_tick = (
                resource_role == CLAUDE_NATIVE_TERMINAL_ROLE or input_ready_probe is not None
            )
            instance.start_idle_watcher_thread(
                on_activity=_on_activity if activity_publisher is not None else None,
                on_exit=_on_exit,
                on_tick=_on_tick if needs_tick else None,
                replace=replace,
            )
            return

        def _on_idle() -> None:
            # Pane quiet for the claude-native status threshold → the
            # agent has stopped. Edge-triggered: re-arms only after new
            # output mutates the pane (which flips back to ``running``).
            # Skipped once the status file owns the session: a dialog owning
            # the input quiets the pane without ending the turn, and only the
            # file can tell that from a finished one.
            # Edge ordering: the watcher thread runs idle/exit serially, so
            # this idle commits before any later on_exit reads the memo.
            if not _structured_status_active():
                _publish_status("idle")
            # Clear the activity throttle so the next working episode emits
            # its first pulse immediately, keeping the activity badge
            # aligned with the running-status edge (which also re-fires on
            # the next pane change) rather than lagging up to a second
            # behind it.
            last_activity_emit["value"] = None

        instance.start_idle_watcher_thread(
            on_activity=_on_activity,
            on_idle=_on_idle,
            on_exit=_on_exit,
            on_tick=_on_tick,
            idle_poll_backoff_allowed=(
                _idle_poll_backoff_allowed if status_poller is not None else None
            ),
            idle_threshold_s=_CLAUDE_NATIVE_STATUS_IDLE_THRESHOLD_SECONDS,
            poll_interval_s=_CLAUDE_NATIVE_STATUS_POLL_INTERVAL_SECONDS,
            replace=replace,
        )

    def _build_claude_native_status_poller(
        self,
        *,
        session_id: str,
        instance: TerminalInstance,
        on_status: Callable[[str, str | None], None],
        on_failure: Callable[[str], None],
        on_replay: Callable[[str, str | None], None],
        on_background: Callable[[bool], None] | None = None,
    ) -> SessionStatusPoller | ClaudeProgramStatusPoller:
        """Prefer opted-in OSC reports, then Claude's PID/session file, then pane activity.

        The file also supplies the background-shell signal, even while OSC owns status.
        """
        from omnigent.harnesses.claude_native.bridge import (
            BackgroundAgentsAfterTurnReader,
            bridge_dir_for_conversation_id,
            read_claude_session_id,
        )
        from omnigent.harnesses.claude_native.status_file import SessionStatusPoller

        bridge_dir = bridge_dir_for_conversation_id(session_id)
        background_agents = BackgroundAgentsAfterTurnReader(bridge_dir)
        with self._lock:
            self._background_agent_readers[session_id] = background_agents

        def _session_id_getter() -> str | None:
            # Best-effort: the bridge records Claude's uuid only after the
            # first hook fires. ``None`` before then simply means the poller
            # relies on the pid match (already scoped to this process) until
            # the cross-check becomes available.
            try:
                return read_claude_session_id(bridge_dir)
            except Exception:  # noqa: BLE001 - best-effort cross-check; never break the watcher.
                return None

        def _background_agents_after_turn() -> bool:
            try:
                return background_agents.read()
            except Exception:  # noqa: BLE001 - an unreadable mark reports Claude's status as is.
                return False

        reader = getattr(instance, "program_status", None)
        fallback = SessionStatusPoller(
            on_status=on_status,
            on_replay=on_replay,
            pane_pid_getter=(
                (lambda: reader.child_pid) if reader is not None else instance.pane_pid_sync
            ),
            session_id_getter=_session_id_getter,
            omnigent_session_id=session_id,
            on_background=on_background,
            background_agents_after_turn=_background_agents_after_turn,
        )
        if reader is not None:
            from omnigent.harnesses.claude_native.program_status import ClaudeProgramStatusPoller

            return ClaudeProgramStatusPoller(
                reader,
                fallback,
                on_status,
                on_replay=on_replay,
                omnigent_session_id=session_id,
                terminal_instance_id=instance.diagnostic_id,
                terminal_launch_id=instance.lifecycle_trace.launch_id,
                turn_is_active=lambda: self.session_turn_is_active(session_id),
                turn_activity_epoch=lambda: self.session_activity_epoch(session_id),
                on_failure=on_failure,
                background_agents_after_turn=_background_agents_after_turn,
            )
        return fallback

    async def _handle_terminal_exit(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        lifecycle: TerminalLifecycle,
        instance: TerminalInstance | None = None,
        resource_role: str | None = None,
        reached_input_ready: bool | None = None,
    ) -> None:
        """Clean up and publish lifecycle events for an unexpected terminal exit.

        :param reached_input_ready: Whether a native terminal's input-ready probe
            ever passed, or ``None`` when the terminal has no probe.
        """
        terminal_id = terminal_resource_id(terminal_name, session_key)
        with self._lock:
            current = (
                self._terminal_registry.get(session_id, terminal_name, session_key)
                if self._terminal_registry is not None
                else None
            )
            if instance is not None and current is not None and current is not instance:
                observed, observed_role = lifecycle, resource_role
            else:
                observed = self._terminal_lifecycles.pop((session_id, terminal_id), None)
                observed_role = self._terminal_roles.pop((session_id, terminal_id), None)
        if observed is None:
            return
        if observed != lifecycle:
            _logger.warning(
                "Terminal lifecycle changed before exit handling: session=%s terminal=%s:%s "
                "observed=%s callback=%s",
                session_id,
                terminal_name,
                session_key,
                observed.value,
                lifecycle.value,
            )
            lifecycle = observed

        await self._finalize_terminal_exit(
            session_id=session_id,
            terminal_name=terminal_name,
            session_key=session_key,
            lifecycle=lifecycle,
            instance=instance,
            resource_role=observed_role,
            reached_input_ready=reached_input_ready,
        )

    async def _finalize_terminal_exit(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        lifecycle: TerminalLifecycle,
        instance: TerminalInstance | None,
        resource_role: str | None,
        before_observation: bool = False,
        reached_input_ready: bool | None = None,
    ) -> None:
        """Preserve exit evidence even when a pane dies before observation starts."""
        terminal_id = terminal_resource_id(terminal_name, session_key)
        if instance is not None:
            with contextlib.suppress(Exception):
                instance.lifecycle_trace.note_exit()
        lifecycle_context = _terminal_lifecycle_context(instance, resource_role)
        lifecycle_context.update(
            terminal_exit_status_source="tmux_pane_dead_status",
            terminal_exit_status_process="launched_command",
        )
        lifecycle_context["session_turn_active_before_exit"] = str(
            self.session_turn_is_active(session_id)
        ).lower()
        lifecycle_context["session_activity_epoch"] = str(self.session_activity_epoch(session_id))
        command, args_count, cwd, last_output, exit_status = _terminal_exit_diagnostics(instance)
        expected_close = (
            instance is not None
            and resource_role == CLAUDE_NATIVE_TERMINAL_ROLE
            and _pane_closed_by_omnigent(instance.private_dir)
        )
        closed_outside_omnigent = (
            instance is not None
            and resource_role == CLAUDE_NATIVE_TERMINAL_ROLE
            and instance.session_killed_by_tmux()
            and not _pane_killed_by_omnigent(instance.private_dir)
        )
        lifecycle_context["terminal_closed_outside_omnigent"] = str(
            closed_outside_omnigent
        ).lower()
        from omnigent.inner.terminal import process_start_refused_recently

        host_process_start_refused = process_start_refused_recently()
        lifecycle_context["host_process_start_refused"] = str(host_process_start_refused).lower()
        # An outside close explains the exit; a host-wide refusal would mislabel it.
        process_start_refused = host_process_start_refused and not closed_outside_omnigent
        exit_signal = _terminal_exit_signal(instance)

        superseded_by: TerminalInstance | None = None
        if self._terminal_registry is not None:
            try:
                await self._terminal_registry.close(
                    session_id, terminal_name, session_key, expected=instance
                )
            except Exception:
                _logger.exception(
                    "Error evicting exited terminal: session=%s terminal=%s:%s",
                    session_id,
                    terminal_name,
                    session_key,
                )
            else:
                current = self._terminal_registry.get(session_id, terminal_name, session_key)
                if current is not None and instance is not None and current is not instance:
                    superseded_by = current

        # A replaced launch must not consume its successor's status memo.
        session_status_before_exit, published_before_exit = (
            self._take_session_exit_status(session_id)
            if superseded_by is None and not before_observation
            else (None, None)
        )
        # A turn waiting on its background agent had already ended.
        session_was_idle = session_status_before_exit in {"idle", "waiting"}
        # The server holds ``waiting`` only while that was the last edge sent.
        session_was_waiting = session_status_before_exit == "waiting" == published_before_exit
        lifecycle_context["session_status_before_exit"] = session_status_before_exit or "unknown"
        if superseded_by is not None:
            lifecycle_context.pop("session_turn_active_before_exit", None)
            lifecycle_context.pop("session_activity_epoch", None)

        # Codex keeps its existing final-screen event. A native agent that dies
        # before its input is ready gets one too: with no turn pending, nothing
        # else records why its launch failed. Pre-observation diagnostics may
        # include recent history only under explicit opt-in.
        startup_exit = native_coding_agent_for_harness(resource_role) is not None and (
            before_observation or reached_input_ready is False
        )
        redacted_last_output: str | None = None
        output_attributes: dict[str, str] = {}
        if resource_role == CODEX_NATIVE_TERMINAL_ROLE or startup_exit:
            from omnigent.process_logging import harness_stderr_capture_enabled

            output_allowed = not before_observation or harness_stderr_capture_enabled()
            if output_allowed:
                raw_output = last_output
                if instance is not None:
                    raw_output = (
                        instance.last_exit_text()
                        if before_observation
                        else instance.last_pane_text()
                    )
                redacted_last_output = redacted_terminal_output(raw_output)
            if startup_exit:
                output_attributes["terminal_exit_during_startup"] = "true"
                output_attributes["terminal_last_output_status"] = (
                    "captured"
                    if redacted_last_output
                    else "unavailable"
                    if output_allowed
                    else "withheld"
                )

        publisher = self._terminal_exit_publisher
        _logger.info(
            "Terminal exit observed: session=%s terminal=%s:%s "
            "lifecycle=%s status=%s superseded=%s",
            session_id,
            terminal_name,
            session_key,
            lifecycle.value,
            session_status_before_exit or "unknown",
            superseded_by is not None,
            extra=debug_event(
                "terminal_exit_observed",
                session_id=session_id,
                terminal_instance_id=instance.diagnostic_id if instance is not None else None,
                terminal_id=terminal_id,
                terminal_name=terminal_name,
                terminal_key=session_key,
                terminal_lifecycle=lifecycle.value,
                terminal_exit_status=exit_status,
                terminal_last_output=redacted_last_output,
                before_observation=before_observation,
                superseded=superseded_by is not None,
                **output_attributes,
                **lifecycle_context,
            ),
        )
        if superseded_by is not None:
            _logger.info(
                "Skipping exit event for superseded terminal: session=%s terminal=%s:%s",
                session_id,
                terminal_name,
                session_key,
            )
        elif publisher is not None and not before_observation:
            publisher(
                TerminalExitEvent(
                    session_id=session_id,
                    terminal_id=terminal_id,
                    terminal_name=terminal_name,
                    session_key=session_key,
                    lifecycle=lifecycle,
                    command=command,
                    args_count=args_count,
                    cwd=cwd,
                    last_output=last_output,
                    exit_status=exit_status,
                    session_was_idle=session_was_idle,
                    session_was_waiting=session_was_waiting,
                    expected_close=expected_close,
                    closed_outside_omnigent=closed_outside_omnigent,
                    terminal_instance_id=instance.diagnostic_id if instance is not None else None,
                    lifecycle_context=lifecycle_context,
                    exit_signal=exit_signal,
                    process_start_refused=process_start_refused,
                )
            )

    async def close_terminal(
        self,
        session_id: str,
        terminal_id: str,
    ) -> bool:
        """Close a terminal resource by id.

        :param session_id: Session/conversation identifier.
        :param terminal_id: Opaque terminal resource id.
        :returns: ``True`` if a terminal was closed.
        """
        if self._terminal_registry is None:
            return False

        for entry in self._terminal_registry.list_for_conversation(
            session_id,
        ):
            if terminal_resource_id(entry.terminal_name, entry.session_key) == terminal_id:
                with contextlib.suppress(Exception):
                    entry.instance.lifecycle_trace.note_request(
                        "close_terminal", "resource_request"
                    )
                _logger.info(
                    "Terminal close requested: session=%s terminal=%s",
                    session_id,
                    terminal_id,
                    extra=debug_event(
                        "terminal_close_requested",
                        session_id=session_id,
                        terminal_id=terminal_id,
                        terminal_instance_id=entry.instance.diagnostic_id,
                        terminal_name=entry.terminal_name,
                        **_terminal_lifecycle_context(
                            entry.instance, self.terminal_resource_role(session_id, terminal_id)
                        ),
                    ),
                )
                reports_status = (
                    self.terminal_resource_role(session_id, terminal_id)
                    == CLAUDE_NATIVE_TERMINAL_ROLE
                )
                with self._lock:
                    poller = self._status_pollers.get(session_id) if reports_status else None
                closed = await self._terminal_registry.close(
                    session_id,
                    entry.terminal_name,
                    entry.session_key,
                )
                if closed:
                    with self._lock:
                        self._terminal_roles.pop((session_id, terminal_id), None)
                        self._terminal_lifecycles.pop((session_id, terminal_id), None)
                        # A replacement launched during the close keeps its own poller.
                        if poller is not None and self._status_pollers.get(session_id) is poller:
                            del self._status_pollers[session_id]
                    _retire_closed_terminal_poller(poller)
                return closed
        return False

    async def transfer_terminal(
        self,
        source_session_id: str,
        target_session_id: str,
        terminal_id: str,
    ) -> SessionResourceView | None:
        """Move a terminal resource between sessions without closing it.

        The underlying tmux pane remains live. Only the registry owner
        key changes, and the returned resource is projected under the
        target session id.

        :param source_session_id: Current owning session id, e.g.
            ``"conv_old"``.
        :param target_session_id: New owning session id, e.g.
            ``"conv_new"``.
        :param terminal_id: Opaque terminal resource id, e.g.
            ``"terminal_claude_main"``.
        :returns: The transferred terminal resource view under
            *target_session_id*, or ``None`` if no matching source
            terminal exists.
        :raises RuntimeError: If the target session already has a
            terminal with the same name and session key.
        """
        if self._terminal_registry is None:
            return None

        from omnigent.terminals.registry import TerminalListEntry

        for entry in self._terminal_registry.list_for_conversation(
            source_session_id,
        ):
            if not entry.instance.running:
                continue
            if terminal_resource_id(entry.terminal_name, entry.session_key) != terminal_id:
                continue
            moved = self._terminal_registry.transfer(
                source_session_id,
                target_session_id,
                entry.terminal_name,
                entry.session_key,
            )
            if not moved:
                return None
            with self._lock:
                role = self._terminal_roles.pop((source_session_id, terminal_id), None)
                if role is not None:
                    self._terminal_roles[(target_session_id, terminal_id)] = role
                lifecycle = self._terminal_lifecycles.pop((source_session_id, terminal_id), None)
                if lifecycle is not None:
                    self._terminal_lifecycles[(target_session_id, terminal_id)] = lifecycle
            # Move the PTY-status memo with the pane so a post-transfer exit is
            # classified against the right session. Don't clobber a status the
            # target already has from its own terminal.
            with self._lock:
                moved_status = self._last_session_status.pop(source_session_id, None)
                if moved_status is not None and target_session_id not in self._last_session_status:
                    self._last_session_status[target_session_id] = moved_status
                    if source_session_id in self._active_session_turns:
                        self._active_session_turns.add(target_session_id)
                        self._session_activity_epoch[target_session_id] = (
                            self._session_activity_epoch.get(target_session_id, 0) + 1
                        )
                self._active_session_turns.discard(source_session_id)
                self._session_turn_generation.pop(source_session_id, None)
                if role == CLAUDE_NATIVE_TERMINAL_ROLE:
                    from omnigent.runner.session_instructions import transfer_session_instructions

                    transfer_session_instructions(source_session_id, target_session_id)
                    # The watcher restart below rebuilds the poller under the
                    # target, so drop the source's entry rather than leaving a
                    # retired poller to be re-armed on every later reconnect.
                    self._status_pollers.pop(source_session_id, None)
                    self._background_agent_readers.pop(source_session_id, None)
            if (
                role == CLAUDE_NATIVE_TERMINAL_ROLE
                and self._session_background_publisher is not None
            ):
                # The pane's background shells now belong to the target, which reports its own.
                self._session_background_publisher(source_session_id, False)
            try:
                await entry.instance.set_conversation_link(
                    self._terminal_registry.conversation_link_for_id(target_session_id)
                )
            except (RuntimeError, OSError) as exc:
                _logger.warning(
                    "Failed to update terminal status link after transfer to %s: %s",
                    target_session_id,
                    exc,
                )
            if lifecycle is not None:
                self._start_terminal_activity_watcher(
                    target_session_id,
                    entry.terminal_name,
                    entry.session_key,
                    entry.instance,
                    role,
                    lifecycle,
                    replace=True,
                )
            return terminal_resource_view(
                target_session_id,
                TerminalListEntry(
                    terminal_name=entry.terminal_name,
                    session_key=entry.session_key,
                    instance=entry.instance,
                ),
            )
        return None

    async def cleanup_session(self, session_id: str) -> None:
        """Close all resources owned by a session.

        Closes the primary OSEnv and delegates terminal cleanup
        to the terminal registry.  Preserves workspace files for
        post-mortem inspection per the design.

        :param session_id: Session/conversation identifier.
        """
        with self._lock:
            status_poller = self._status_pollers.get(session_id)
        self._take_session_status_memo(session_id)
        with self._lock:
            self._session_activity_epoch.pop(session_id, None)
            self._session_turn_generation.pop(session_id, None)
            self._client_surfaces.pop(session_id, None)
            self._execution_sources.pop(session_id, None)
            self._scheduled_task_ids.pop(session_id, None)
            primary = self._primary_envs.pop(session_id, None)
            self._primary_env_specs.pop(session_id, None)
            tool_lease = self._tool_envs.pop(session_id, None)
            # A leased environment is closed by its holder on release.
            tool_env = tool_lease.environment if tool_lease and not tool_lease.leased else None
            skills_directory = self._codex_skills_dirs.pop(session_id, None)
            stale_role_keys = [key for key in self._terminal_roles if key[0] == session_id]
            for key in stale_role_keys:
                self._terminal_roles.pop(key, None)
            stale_lifecycle_keys = [
                key for key in self._terminal_lifecycles if key[0] == session_id
            ]
            for key in stale_lifecycle_keys:
                self._terminal_lifecycles.pop(key, None)
        cancelled: asyncio.CancelledError | None = None
        if self._terminal_registry is not None:
            try:
                await self._terminal_registry.cleanup_conversation(
                    session_id,
                )
            except asyncio.CancelledError as exc:
                cancelled = exc
            except Exception:
                _logger.exception(
                    "Error cleaning up terminals for session=%s",
                    session_id,
                )
        _retire_closed_terminal_poller(status_poller)

        for environment, component in (
            (primary, "runner_primary_os_env"),
            (tool_env, "runner_tool_os_env"),
        ):
            if environment is None:
                continue
            try:
                await run_sync_cleanup(
                    environment.close,
                    component=component,
                    session_id=session_id,
                )
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            except Exception:
                _logger.exception(
                    "Error closing %s for session=%s",
                    component,
                    session_id,
                )
        if skills_directory is not None:
            try:
                await run_sync_cleanup(
                    skills_directory.cleanup,
                    component="runner_codex_skills",
                    session_id=session_id,
                )
            except asyncio.CancelledError as exc:
                cancelled = cancelled or exc
            except OSError:
                _logger.exception(
                    "Error cleaning up Codex skills for session=%s",
                    session_id,
                )
        if cancelled is not None:
            raise cancelled

    def has_primary_env(self, session_id: str) -> bool:
        """Check if a primary env has been materialized.

        :param session_id: Session/conversation identifier.
        :returns: ``True`` if the primary env is cached.
        """
        with self._lock:
            return session_id in self._primary_envs
