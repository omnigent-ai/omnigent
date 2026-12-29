"""Terminal environment: managed tmux sessions with optional OS environments.

Each terminal instance runs a command in its own tmux server (isolated socket)
with optional filesystem isolation (fork) and sandboxing (bwrap/seccomp).
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import functools
import json
import logging
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeAlias, cast

from omnigent._platform import IS_WINDOWS
from omnigent.cli_invocation import cli_invocation
from omnigent.debug_logging import debug_event
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.native import owner_claim
from omnigent.process_logging import redact_log_text
from omnigent.runner.identity import strip_runner_auth_secrets
from omnigent.util.tmux_compat import tmux_unavailable_reason

if TYPE_CHECKING:
    from omnigent.terminals.file_staging import StagingArea
    from omnigent.terminals.program_status import ProgramStatusReader
    from omnigent.terminals.shell_inspection import ShellInspection

from . import _proc
from ._subprocess_lifecycle import await_cleanup_task
from .agent_env import strip_desktop_session_env
from .claude_gateway_shim import gateway_body_transform
from .claude_model_access import ClaudeModelAccess
from .credential_proxy import prepare_credential_proxy_runtime
from .datamodel import EgressRuleEntry, OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from .egress import EgressProxyHandle, apply_egress_env, start_egress_proxy
from .git_ssh import GitSshBroker, apply_git_ssh_env, start_git_ssh_broker
from .os_env import (
    OSEnvironment,
    _build_credential_proxy_parent_env,
    _copy_tree,
    _write_credential_proxy_files,
    build_helper_env,
    create_os_environment,
)
from .sandbox import (
    SandboxPolicy,
    cleanup_private_tmpdir,
    containment_prefix,
    create_exec_launcher,
    create_private_tmpdir,
    has_unresolved_symlink,
    resolve_sandbox,
    with_additional_read_roots,
    with_additional_write_roots,
    with_denied_unix_sockets,
)
from .tcp_egress import (
    TcpEgressBroker,
    apply_tcp_egress_env,
    attach_tcp_egress_to_policy,
    start_tcp_egress_broker,
)
from .terminal_clipboard import TerminalClipboardBridge
from .terminal_lifecycle import (
    TERMINAL_INSTANCE_ID_ENV,
    TERMINAL_LAUNCH_ID_ENV,
    TERMINAL_LAUNCH_SESSION_ID_ENV,
    TerminalLifecycleTrace,
)

# Heterogeneous JSON-shaped result returned by :meth:`TerminalInstance.send`
# and :meth:`TerminalInstance.read`. In practice the dicts carry a mix of
# ``{"status": str}``, ``{"error": str}``, and ``{"terminal": str, "screen":
# str, "scrollback_lines": int}`` — a TypedDict union would spread across
# every caller (session.py's ``_terminal_send`` / ``_terminal_read``) so we
# keep the boundary open and let those callers pass it through as a
# ``ToolResult``.
TerminalResult: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

logger = logging.getLogger(__name__)

_TMUX_CONFIG_PATH = os.devnull
_TMUX_CONVERSATION_LINK_OPTION = "@omnigent-conversation-link"
# Holds the launch directory: ``new-session -c`` would expand a format in the
# path (e.g. ``#(cmd)``) as a tmux job outside the sandbox, while an option's
# value is substituted without a second expansion.
_TMUX_START_DIR_OPTION = "@omnigent-start-dir"

_TMUX_START_ON_ATTACH_CHANNEL = "omnigent-start-on-attach"
# Each terminal instance lives in a private tmpdir with this prefix
# (see ``create_terminal_instance``). The owner-pid marker inside it
# records the process that launched the instance so a later startup
# can reap tmux servers whose owner died without graceful shutdown
# (``reap_orphaned_terminals``).
_TERMINAL_DIR_PREFIX = "omnigent-terminal-"
# Bound for each ``tmux kill-server`` in the orphan sweep; a wedged
# tmux must not stall runner startup.
_REAP_KILL_TIMEOUT_S = 10.0
# Literal tmux empty option value. Passing this as an argv value clears
# status segments and window formats; it is not an application sentinel.
_TMUX_EMPTY_OPTION_VALUE = ""


def _tmux_command_sequence(commands: list[list[str]]) -> list[str]:
    """
    Flatten tmux commands into one client command sequence.

    Tmux accepts multiple commands in one invocation when separated by
    a literal ``;`` argv. This lets Omnigent configure a fresh
    private server and create the session without writing a tmux conf
    file.

    :param commands: Tmux commands without the leading ``tmux`` argv,
        e.g. ``[["set-option", "-g", "mouse", "on"], ["new-session"]]``.
    :returns: Flattened argv suffix with command separators.
    """
    sequence: list[str] = []
    for command in commands:
        if sequence:
            sequence.append(";")
        sequence.extend(command)
    return sequence


def _tmux_managed_option_commands(
    scrollback: int,
    *,
    allow_passthrough: bool = False,
    keep_alive_after_exit: bool = False,
) -> list[list[str]]:
    """
    Build tmux commands for Omnigent-managed global options.

    :param scrollback: Tmux history limit, e.g. ``10000``.
    :param allow_passthrough: Whether to allow pane programs to send
        passthrough escape sequences to the real attached terminal.
    :param keep_alive_after_exit: When ``True``, keep the private tmux server
        alive after the pane's process exits (see
        :func:`_tmux_session_persistence_commands`). Opt-in because it changes
        the ``has-session``-means-alive contract that liveness probes rely on;
        callers that enable it must use pane-dead-aware liveness checks.
    :returns: List of tmux commands to run before ``new-session``.
    """
    commands = [
        *_tmux_input_option_commands(scrollback),
        *_tmux_lockdown_commands(),
        *_tmux_scrollback_key_commands(),
        *_tmux_status_option_commands(),
    ]
    if keep_alive_after_exit:
        commands.extend(_tmux_session_persistence_commands())
    if allow_passthrough:
        commands.append(["set-option", "-g", "allow-passthrough", "on"])
    return commands


def _tmux_session_persistence_commands() -> list[list[str]]:
    """Keep the private tmux server alive when the pane's process exits.

    Each managed terminal runs exactly ONE inner CLI (claude / codex / cursor /
    pi / a shell) in a private, single-pane tmux server. Under tmux's defaults
    (``exit-empty on`` + ``remain-on-exit off``) the instant that CLI exits —
    a crash, ``/exit``, or an environment-specific early exit (issue #540: a
    claude-native sub-agent on WSL2 that renders its prompt then exits) — the
    pane closes, the lone session is destroyed, and the server exits on its
    private socket. Every later control command (send-keys, model / effort
    change, interrupt, stop) then fails with ``no server running`` and the CLI's
    final output is gone, so a single child-process exit becomes an
    unrecoverable, undiagnosable cascade and delegated messages are silently
    lost.

    ``remain-on-exit on`` keeps the dead pane — and therefore the session and
    server — present after the inner process exits, so the socket stays usable
    and the pane's last output stays capturable for diagnostics. The idle
    watcher then reports the exit deterministically by detecting the dead pane
    (see :meth:`TerminalInstance._capture_pane_state_or_none`) instead of racing
    the server's disappearance. ``exit-empty off`` is belt-and-suspenders for the case where
    the session is removed without the server being explicitly killed. Both use
    ``-q`` so a tmux too old to know the option does not fail launch;
    :meth:`TerminalInstance.close` still tears the server down unconditionally
    via ``kill-server``, so nothing leaks.

    :returns: Tmux option commands that keep the server alive past inner-CLI
        exit.
    """
    return [
        ["set-option", "-gq", "remain-on-exit", "on"],
        ["set-option", "-sq", "exit-empty", "off"],
    ]


def _tmux_input_option_commands(scrollback: int) -> list[list[str]]:
    """
    Build tmux options for scrollback and pane input behavior.

    ``history-limit`` is generated per terminal because it comes from
    ``TerminalEnvSpec.scrollback``. ``set-clipboard external`` exports tmux
    copy-mode selections without trusting pane OSC 52 requests. ``mouse on``
    is what lets a native ``tmux attach`` client reach the pane's scrollback:
    tmux's default ``WheelUpPane`` binding forwards the wheel to the pane when
    it is on the alternate screen or tracking the mouse, and only scrolls tmux
    history for the inline CLIs that ignore it. The cost is that click-drag
    selection on such a pane goes through tmux copy mode (which exports to the
    attached terminal via ``set-clipboard``) rather than the terminal's own
    selection, so native selection uses its Shift/Option-drag override.
    ``focus-events on`` lets interactive programs observe pane
    focus changes. ``extended-keys`` with CSI-u formatting
    lets programs inside tmux receive Kitty Keyboard Protocol keys such
    as Shift+Enter when the attached terminal supports them. Terminals
    without that protocol ignore tmux's request, and the quiet tmux
    options keep older tmux versions from failing launch. ``escape-time
    0`` prevents pasted ANSI escape bytes from accumulating tmux's
    default delay.

    :param scrollback: Tmux history limit, e.g. ``10000``.
    :returns: Tmux commands configuring pane input and scrollback.
    """
    return [
        ["set-option", "-g", "history-limit", str(scrollback)],
        ["set-option", "-sq", "extended-keys", "on"],
        ["set-option", "-sq", "extended-keys-format", "csi-u"],
        # Export tmux copy-mode selections to attached terminals without letting
        # pane applications create tmux buffers through OSC 52.
        ["set-option", "-sq", "set-clipboard", "external"],
        ["set-option", "-g", "mouse", "on"],
        ["set-option", "-g", "focus-events", "on"],
        ["set-option", "-g", "escape-time", "0"],
    ]


def _tmux_scrollback_key_commands() -> list[list[str]]:
    """
    Build root-table bindings that let attached users reach scrollback.

    The managed lockdown removes the prefix-key routes into tmux copy mode
    (``prefix None``, ``prefix2 None``, an emptied prefix table), and native
    clients attach with ``-f /dev/null`` so a user's own tmux.conf cannot
    restore one. The wheel reaches history through ``mouse on``; Page Up is
    the keyboard equivalent, entering copy mode scrolled up one page (``-e``
    returns to the live view once the user scrolls back to the bottom). On the
    alternate screen the key passes through instead, so full-screen programs
    keep their own Page Up handling.

    :returns: Tmux commands binding scrollback entry keys in the root table.
    """
    return [
        [
            "bind-key",
            "-T",
            "root",
            "PPage",
            "if-shell",
            "-F",
            "#{alternate_on}",
            "send-keys PPage",
            "copy-mode -eu",
        ],
    ]


def _tmux_lockdown_commands() -> list[list[str]]:
    """
    Build tmux commands that remove user-facing pane/window creation controls.

    Managed terminals must stay inside Omnigent' terminal registry.
    Disabling the prefix table and right-click context menus prevents an
    attached user from creating extra panes, windows, or sessions through
    tmux UI controls. The root-table unbinds are quiet so missing default
    mouse bindings on a tmux version do not fail terminal launch.

    :returns: Tmux commands that disable prefix and creation menus.
    """
    return [
        ["set-option", "-g", "prefix", "None"],
        ["set-option", "-g", "prefix2", "None"],
        ["unbind-key", "-a", "-T", "prefix"],
        ["unbind-key", "-q", "-T", "root", "MouseDown3Pane"],
        ["unbind-key", "-q", "-T", "root", "M-MouseDown3Pane"],
        ["unbind-key", "-q", "-T", "root", "MouseDown3Status"],
        ["unbind-key", "-q", "-T", "root", "M-MouseDown3Status"],
        ["unbind-key", "-q", "-T", "root", "MouseDown3StatusLeft"],
        ["unbind-key", "-q", "-T", "root", "M-MouseDown3StatusLeft"],
    ]


def _tmux_status_option_commands() -> list[list[str]]:
    """
    Build tmux status-line options for managed terminals.

    The status line carries the conversation link while hiding tmux's
    window list so users do not see irrelevant tmux chrome for the
    private single-window server.

    :returns: Tmux commands configuring the managed status line.
    """
    return [
        ["set-option", "-g", "status", "on"],
        ["set-option", "-g", "status-style", "fg=default,bg=default"],
        [
            "set-option",
            "-g",
            "status-left",
            f"Omnigent: #{{{_TMUX_CONVERSATION_LINK_OPTION}}}",
        ],
        ["set-option", "-g", "status-left-style", "fg=default,bg=default"],
        ["set-option", "-g", "status-left-length", "200"],
        ["set-option", "-g", "status-right", _TMUX_EMPTY_OPTION_VALUE],
        ["set-option", "-g", "status-right-style", "fg=default,bg=default"],
        ["set-option", "-g", "status-right-length", "0"],
        ["set-option", "-g", "window-status-separator", _TMUX_EMPTY_OPTION_VALUE],
        ["set-window-option", "-g", "window-status-format", _TMUX_EMPTY_OPTION_VALUE],
        [
            "set-window-option",
            "-g",
            "window-status-current-format",
            _TMUX_EMPTY_OPTION_VALUE,
        ],
    ]


# How long the tmux pane must show no changes to be considered idle, and how
# often we poll capture-pane to check. Exposed as module-level constants so
# tests can lower them instead of waiting the full threshold per assertion.
_IDLE_THRESHOLD_SECONDS = 10.0
_IDLE_POLL_INTERVAL_SECONDS = 1.0
# A running tmux client can fail transiently while the server and pane remain
# healthy. Require repeated capture + session-probe failures before exit.
_IDLE_EXIT_FAILURE_THRESHOLD = 3
_PROBE_ERROR_MAX_CHARS = 1024
_EXIT_DIAGNOSTIC_SCROLLBACK_LINES = 100
_EXIT_STATUS_REFRESH_SECONDS = 0.1
_EXIT_STATUS_POLL_SECONDS = 0.01
_PANE_EXIT_STATUS_FORMAT = "#{pane_dead}|#{pane_dead_status}|#{pane_dead_signal}"
# Avoid adding probe pressure while the host cannot start another process.
_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS = 1.0
# A watcher whose last capture is older than this has stalled or stopped, so its
# view of the screen no longer says whether the pane is producing output.
_SCREEN_WATCH_STALE_SECONDS = 10.0

# Process creation can fail temporarily while the host is under resource
# pressure. Only those errno values leave terminal liveness unknown; permanent
# launch failures retain the existing confirmed-failure behavior.
_TRANSIENT_TMUX_PROCESS_START_ERRNOS = frozenset(
    {
        errno.EAGAIN,
        errno.EWOULDBLOCK,
        errno.ENOMEM,
        errno.EMFILE,
        errno.ENFILE,
    }
)


class _TmuxCommandError(RuntimeError):
    """Retain subprocess evidence without parsing a human-readable error."""

    def __init__(
        self,
        cmd: list[str],
        *,
        returncode: int | None,
        stderr: bytes,
    ) -> None:
        self.returncode = returncode
        self.detail = stderr.decode(errors="replace").strip() or "<no stderr>"
        super().__init__(
            f"tmux command failed (rc={returncode}): "
            + json.dumps({"cmd": cmd, "detail": self.detail})
        )


class _TmuxProcessStartError(RuntimeError):
    """A tmux subprocess transiently could not start, so liveness is unknown."""


def _is_transient_tmux_process_start_error(exc: OSError) -> bool:
    """Return whether a tmux process launch can reasonably be retried."""
    return exc.errno in _TRANSIENT_TMUX_PROCESS_START_ERRNOS


async def _communicate_or_kill(proc: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    """A tmux command's output; if its caller gives up, e.g. at a deadline, it's killed."""
    try:
        return await proc.communicate()
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()


# When this process was last refused a new process for lack of process or thread
# slots (EAGAIN), on the monotonic clock. Host-wide evidence: the limit is shared
# by everything the user runs, so a terminal that dies soon after likely hit it too.
_process_start_refused_at: float | None = None


def note_process_start_refusal(exc: OSError) -> None:
    """Remember an ``EAGAIN`` refusal to start a process, the host's process limit.

    :param exc: The error a process launch raised.
    """
    global _process_start_refused_at
    if exc.errno == errno.EAGAIN:
        _process_start_refused_at = time.monotonic()


def process_start_refused_recently(within_s: float = 300.0) -> bool:
    """Whether a process launch here was refused with ``EAGAIN`` in the last *within_s* seconds.

    :param within_s: How far back a refusal still counts, e.g. ``300.0``.
    """
    refused_at = _process_start_refused_at
    return refused_at is not None and time.monotonic() - refused_at <= within_s


def _tmux_process_start_error(cmd: list[str], exc: OSError) -> RuntimeError:
    """Classify a tmux launch failure without masking permanent errors."""
    detail = f"tmux command could not start: {' '.join(cmd)}: {exc}"
    note_process_start_refusal(exc)
    if _is_transient_tmux_process_start_error(exc):
        return _TmuxProcessStartError(detail)
    return RuntimeError(detail)


# has-session stderr when tmux answered but the session no longer exists, or when
# the socket is still there but its server is gone (``kill-server``, ``killall tmux``).
_TMUX_SESSION_KILLED_MARKERS = (
    "no current target",
    "can't find session",
    "session not found",
    "no such session",
    "no server running on",
)

# Unrecognized failures leave liveness unknown and are retried.
_TMUX_TARGET_GONE_STDERR_MARKERS = (
    "no server running on",
    "server exited",
    "lost server",
    "can't find session",
    "can't find window",
    "can't find pane",
    "no current target",
    "session not found",
    "no such session",
)


class _TmuxTargetGoneError(_TmuxCommandError):
    """tmux reported that the server or target is gone."""


class _TmuxCommandFailedError(_TmuxCommandError):
    """tmux failed without confirming whether the target is alive."""


def _tmux_reports_target_gone(detail: str) -> bool:
    lowered = detail.lower()
    return lowered.startswith(_TMUX_TARGET_GONE_STDERR_MARKERS) or (
        lowered.startswith("error connecting to ")
        and lowered.endswith("(no such file or directory)")
    )


def _tmux_command_failed_error(
    cmd: list[str], returncode: int | None, stderr: bytes
) -> _TmuxCommandError:
    detail = stderr.decode(errors="replace").strip()
    error_type = (
        _TmuxTargetGoneError if _tmux_reports_target_gone(detail) else _TmuxCommandFailedError
    )
    return error_type(cmd, returncode=returncode, stderr=stderr)


# When a web client interacts with the terminal (attach/detach, focus
# in/out, mouse, keystroke, resize — all stamped via
# ``TerminalInstance.note_client_interaction``), the TUI repaints in
# response. Those repaints are client-driven, not agent work, so the idle
# watcher discounts any pane change that lands within this window of the
# last interaction. The window must comfortably exceed the poll interval so
# a repaint that trails its triggering event by a tick (or a browser's
# burst of resizes on attach) is still absorbed. It only suppresses the
# *activity* edge — idle detection is unaffected — so the cost is at most a
# slightly-late ``running`` if the agent starts working within the window
# of an interaction.
_CLIENT_INTERACTION_WINDOW_SECONDS = 0.75

# Substrings that indicate the terminal is waiting for a human response even
# while other cells on the pane keep changing (e.g. Codex's blinking spinner
# glyph during a permission prompt). When any marker has been continuously
# visible in the ANSI-stripped pane capture for _IDLE_MARKER_THRESHOLD_SECONDS,
# the watcher treats the pane as idle. This is an alternative trigger to the
# diff-based one above; both tracks share a single ``idle_notified`` gate so
# at most one ``on_idle`` call fires per idle episode.
#
# Tests monkey-patch this list at the module level by rebinding (not by
# ``.append``/``.clear``), so production code must only read — never mutate —
# this list at runtime. Keep marker substrings short (well under 80 chars)
# so tmux's pane-width line wrapping (``-x 80`` at creation in ``launch``;
# wider once a client attaches) doesn't split them across a newline and
# defeat the substring match.
_IDLE_MARKER_SUBSTRINGS: list[str] = [
    "Press enter to confirm or esc to cancel",
    "1. Yes",
]
# Defaults to the same threshold as the diff path for simplicity. Kept as a
# separate name so tests (and future callers) can tune it independently; any
# future runtime change to _IDLE_THRESHOLD_SECONDS does NOT propagate here.
_IDLE_MARKER_THRESHOLD_SECONDS: float = _IDLE_THRESHOLD_SECONDS

# Bounded join window when stopping a threaded idle watcher. Long enough
# to let a tick that's currently inside ``subprocess.run`` finish, short
# enough that ``close()`` doesn't block the event loop visibly. The
# tmux capture-pane subprocess is the only operation in the loop body
# that can outlast a single Python frame; it normally returns in <50ms.
_IDLE_WATCHER_JOIN_TIMEOUT_S = 1.0

# tmux's client→server protocol rejects any single command larger than
# its 16KB imsg cap — the client exits non-zero with "command too long".
# Literal text typed via ``send-keys -l`` is therefore chunked so each
# invocation stays far under the cap even at 4 UTF-8 bytes per character
# (1024 chars ≤ 4KB packed). tmux writes each invocation's bytes to the
# pane in submission order, so the program sees one contiguous stream.
_SEND_KEYS_LITERAL_CHARS_PER_CALL = 1024
# The same cap covers the whole launch invocation, setup options included, so a
# shell-quoted pane command above this size runs from a private script instead.
_TMUX_INLINE_COMMAND_BYTES = 8192


def _tmux_literal_arg(value: str) -> str:
    """Return *value* so tmux passes it to ``send-keys`` as one operand, unchanged.

    When tmux parses its own argv into commands, an argument that ends in ``;``
    ends the command and starts another one; tmux strips one backslash from a
    trailing ``\\;`` instead. So a trailing ``;`` gets a backslash in front.
    Callers also pass ``--`` before the operands, so a value starting with ``-``
    is not read as an option.
    """
    if value.endswith(";"):
        return value[:-1] + "\\;"
    return value


# Idle poll backoff: after _IDLE_POLL_BACKOFF_AFTER_SECONDS of quiet the watcher
# grows its poll interval toward a ceiling (any pane change, wake, or kill switch
# resets it), so idle/exit edges can be reported up to one backed-off interval late.
_IDLE_POLL_BACKOFF_AFTER_SECONDS = 2.0
_IDLE_POLL_BACKOFF_FACTOR = 2.0
# Growth stops at the lesser of this multiple of the base and the global cap, so
# every watcher's quiet interval tops out at the same 2s.
_IDLE_POLL_BACKOFF_MAX_MULTIPLE = 10.0
_IDLE_POLL_MAX_INTERVAL_SECONDS = 2.0

# Hold the base cadence this long after an output-expecting wake (a turn
# starting) so the setup lull before the first output does not immediately
# back the watcher off and delay catching that output.
_IDLE_POLL_WAKE_GRACE_SECONDS = 15.0

# Set to a falsy value (0/false/no/off) to pin the watcher at its base interval,
# restoring the pre-backoff polling rate without a code rollback.
_IDLE_POLL_BACKOFF_ENV_VAR = "OMNIGENT_TERMINAL_IDLE_POLL_BACKOFF"


def _idle_poll_backoff_enabled() -> bool:
    """Report whether the threaded watcher may back off when a pane goes quiet."""
    raw = os.environ.get(_IDLE_POLL_BACKOFF_ENV_VAR)
    if raw is None:
        return True
    return raw.strip().lower() not in ("0", "false", "no", "off")


def _next_idle_poll_interval(current: float, base: float) -> float:
    """Grow a quiet watcher's poll interval one step toward its ceiling."""
    ceiling = min(base * _IDLE_POLL_BACKOFF_MAX_MULTIPLE, _IDLE_POLL_MAX_INTERVAL_SECONDS)
    return min(current * _IDLE_POLL_BACKOFF_FACTOR, max(ceiling, base))


class _WakeSignal:
    """Cross-thread, coalescing wake for the threaded idle watcher.

    The watcher sleeps out any backed-off time waiting on this signal; a
    producer (turn start, client interaction, send, close) raises a wake so the
    watcher returns to its base interval without finishing the grown sleep.
    ``expect_output`` marks that agent output should follow, which the watcher
    uses to hold the base cadence through a turn's setup lull.
    """

    def __init__(self) -> None:
        """Start with no wake pending."""
        self._condition = threading.Condition()
        self._pending = False
        self._expects_output = False

    def wake(self, *, expect_output: bool) -> None:
        """Raise a wake, optionally marking that output is expected to follow."""
        with self._condition:
            self._pending = True
            self._expects_output = self._expects_output or expect_output
            self._condition.notify_all()

    def consume(self, timeout: float) -> tuple[bool, bool]:
        """Wait up to *timeout* for a wake and take it, clearing both halves."""
        with self._condition:
            if timeout > 0:
                self._condition.wait_for(lambda: self._pending, timeout)
            woken = self._pending
            expects_output = self._expects_output
            self._pending = False
            self._expects_output = False
            return woken, expects_output


class _IdleDetector:
    """
    Pure state machine for the pane-idle decision.

    One instance per watcher invocation. Drive it by passing a fresh
    pane snapshot to :meth:`tick` once per poll interval; the return
    value indicates whether ``on_idle`` should fire this tick.

    Two parallel tracks share a single ``idle_notified`` gate so at
    most one notification fires per idle episode:

    1. **Marker track:** any substring in :data:`_IDLE_MARKER_SUBSTRINGS`
       that has been continuously visible for
       :data:`_IDLE_MARKER_THRESHOLD_SECONDS` triggers idleness even
       while other cells on the pane keep changing (e.g. a blinking
       spinner under a permission prompt).
    2. **Diff track:** the snapshot bytes have been unchanged for
       :data:`_IDLE_THRESHOLD_SECONDS`.

    Extracted from :meth:`TerminalInstance._idle_watch_loop` so the
    asyncio watcher (legacy inner Session path) and the threading
    watcher (AP ``sys_terminal_launch`` path) share one source of
    truth for the detection logic — refactoring the watcher to add a
    tracker now updates both paths automatically.
    """

    def __init__(self, *, idle_threshold_s: float | None = None) -> None:
        """Initialize per-watcher state.

        Each watcher invocation creates a fresh detector. The diff-track
        idle threshold defaults to the module constant (which tests
        rebind), but a caller can override it per-watcher — the
        claude-native status watcher uses a short threshold (~1s) so the
        session flips to ``idle`` promptly after Claude stops redrawing,
        while the generic terminal-activity watcher keeps the longer
        default.

        :param idle_threshold_s: Per-watcher diff-track idle threshold in
            seconds, e.g. ``1.0``. ``None`` falls back to the module
            constant :data:`_IDLE_THRESHOLD_SECONDS` at each tick (so
            tests that rebind the module constant still take effect).
            Does not affect the marker track, which always uses
            :data:`_IDLE_MARKER_THRESHOLD_SECONDS`.
        """
        self._last_snapshot: str | None = None
        self._last_change_at: float = time.monotonic()
        self._idle_notified: bool = False
        # Pane-quiet listener gate. Unlike ``_idle_notified`` it re-arms on
        # every pane change, including a client-driven repaint.
        self._quiet_notified: bool = False
        self._last_pane_change_at: float = time.monotonic()
        self._marker_first_seen_at: dict[str, float] = {}
        self._marker_notified: dict[str, bool] = {}
        # Per-watcher idle-threshold override; ``None`` means "read the
        # live module constant in ``tick``" so test rebinds still apply.
        self._idle_threshold_s: float | None = idle_threshold_s
        # Set by ``tick`` to whether the pane content changed *this* tick
        # (the diff track's edge). Read by the watcher loop to drive an
        # ``on_activity`` callback — the runner-determined "this terminal's
        # PTY produced output" signal that powers the web activity badge,
        # without any browser client attached.
        self.changed_this_tick: bool = False
        # Set by ``tick`` when the pane has settled since its last change,
        # suppressed or not. Drives the idle listeners only.
        self.quiet_edge_this_tick: bool = False

    def quiescent_for(self, seconds: float) -> bool:
        """Whether the pane has been unchanged for at least *seconds*.

        Drives the watcher's poll backoff independently of the user-facing
        idle edge, so polling can slow down long before
        :data:`_IDLE_THRESHOLD_SECONDS` elapses. A suppressed client-driven
        repaint does not count as a change here either, matching
        :attr:`changed_this_tick`.
        """
        return time.monotonic() - self._last_change_at >= seconds

    def tick(self, snapshot: str, suppress_activity: bool = False) -> bool:
        """
        Feed a fresh pane snapshot and report whether idle fired.

        :param snapshot: The pane bytes from ``tmux capture-pane -p
            -e``, e.g. the raw ANSI-laden output of one capture call.
            Marker matching strips ANSI internally; the diff track
            compares the raw bytes verbatim.
        :param suppress_activity: When ``True``, a content change this
            tick is treated as a client-driven repaint (attach/detach
            reflow, focus, mouse, keystroke) rather than agent output: the
            snapshot is re-baselined but does NOT register as activity and
            does NOT reset the idle timer. The caller sets this when a web
            client interacted with the terminal within the recent window
            (see :data:`_CLIENT_INTERACTION_WINDOW_SECONDS`).
        :returns: ``True`` if this tick crosses an idle edge and the
            caller should invoke ``on_idle`` once. ``False`` on every
            subsequent tick of the same idle episode (re-arm requires
            new output that mutates the snapshot).
        """
        now = time.monotonic()
        # Reset the per-tick edges; set True below only when the matching
        # condition holds this tick.
        self.changed_this_tick = False
        self.quiet_edge_this_tick = False
        stripped = _strip_ansi(snapshot) if _IDLE_MARKER_SUBSTRINGS else ""

        # Marker pass 1: update per-marker timers and cleanup absent
        # markers. Cleanup runs for ALL markers before the fire pass
        # so we don't leave stale per-marker state behind when we
        # break out of the fire pass below.
        for marker in _IDLE_MARKER_SUBSTRINGS:
            if marker in stripped:
                self._marker_first_seen_at.setdefault(marker, now)
            else:
                self._marker_first_seen_at.pop(marker, None)
                self._marker_notified.pop(marker, None)

        # Marker pass 2: pick the first eligible marker and fire once.
        # When we fire, mark EVERY currently-present marker as notified
        # so that if the diff track later clears ``idle_notified``
        # (because pane bytes keep changing under a persistent spinner),
        # another currently-visible marker cannot sneak through and
        # fire a second time within the same idle episode.
        if not self._idle_notified:
            for marker in _IDLE_MARKER_SUBSTRINGS:
                if (
                    marker in stripped
                    and not self._marker_notified.get(marker, False)
                    and now - self._marker_first_seen_at[marker] >= _IDLE_MARKER_THRESHOLD_SECONDS
                ):
                    self._idle_notified = True
                    self._quiet_notified = True
                    for other in _IDLE_MARKER_SUBSTRINGS:
                        if other in stripped:
                            self._marker_notified[other] = True
                    return True

        # Diff track: shares ``idle_notified`` with the marker track
        # so we never double-fire.
        idle_threshold_s = (
            self._idle_threshold_s
            if self._idle_threshold_s is not None
            else _IDLE_THRESHOLD_SECONDS
        )
        if self._last_snapshot is None:
            self._last_snapshot = snapshot
            self._last_change_at = now
            self._last_pane_change_at = now
            return False

        if snapshot != self._last_snapshot:
            self._last_snapshot = snapshot
            self._last_pane_change_at = now
            self._quiet_notified = False
            if suppress_activity:
                # A client-driven repaint: re-arms the listener edge only, so
                # it neither reads as ``running`` nor re-arms ``on_idle``.
                return False
            self._last_change_at = now
            self._idle_notified = False
            self.changed_this_tick = True
            return False

        # The listener edge ignores suppression, so a settled repaint is still reported.
        if not self._quiet_notified and now - self._last_pane_change_at >= idle_threshold_s:
            self._quiet_notified = True
            self.quiet_edge_this_tick = True

        if self._idle_notified:
            return False

        visible_notified_marker = any(
            marker in stripped and self._marker_notified.get(marker, False)
            for marker in _IDLE_MARKER_SUBSTRINGS
        )
        if now - self._last_change_at >= idle_threshold_s:
            self._idle_notified = True
            # If the diff track fires while an idle marker is visible, treat
            # that marker as having delivered this idle episode too. Otherwise
            # a shell can emit the marker, quiesce long enough for the diff
            # track to fire, repaint the prompt, and then let the still-visible
            # marker fire a duplicate notification before it disappears.
            for marker in _IDLE_MARKER_SUBSTRINGS:
                if marker in stripped:
                    self._marker_notified[marker] = True
            if visible_notified_marker:
                return False
            return True

        return False


def _clone_sandbox_spec(sandbox: OSEnvSandboxSpec | None) -> OSEnvSandboxSpec | None:
    """Deep-copy an :class:`OSEnvSandboxSpec` for a terminal launch.

    Uses :func:`dataclasses.replace` so every scalar/bool field is
    carried through automatically — the previous hand-written
    field-by-field constructor silently dropped fields added after
    it was written (``egress_rules``, ``egress_allow_private_destinations``,
    ``cwd_allow_hidden``, ``env_passthrough``,
    ``cwd_hidden_scan_max_entries``, ``cwd_hidden_scan_overflow``),
    which downgraded terminal sandboxes to "no MITM proxy, default
    env, only ``.venv`` allowed through" even when the YAML defined
    a strict policy. List fields are explicitly cloned to preserve
    the "doesn't mutate the original" invariant covered by
    :func:`test_build_terminal_os_env_spec_does_not_mutate_original_spec`.
    """
    if sandbox is None:
        return None
    return replace(
        sandbox,
        read_paths=list(sandbox.read_paths) if sandbox.read_paths is not None else None,
        write_paths=list(sandbox.write_paths) if sandbox.write_paths is not None else None,
        write_files=list(sandbox.write_files) if sandbox.write_files is not None else None,
        cwd_allow_hidden=(
            list(sandbox.cwd_allow_hidden) if sandbox.cwd_allow_hidden is not None else None
        ),
        env_passthrough=(
            list(sandbox.env_passthrough) if sandbox.env_passthrough is not None else None
        ),
        egress_rules=list(sandbox.egress_rules) if sandbox.egress_rules is not None else None,
        git_ssh=list(sandbox.git_ssh) if sandbox.git_ssh is not None else None,
        tcp_egress=list(sandbox.tcp_egress) if sandbox.tcp_egress is not None else None,
    )


def _clone_os_env_spec(spec: OSEnvSpec) -> OSEnvSpec:
    """Deep-copy an :class:`OSEnvSpec` for a terminal launch.

    Uses :func:`dataclasses.replace` (with an explicitly-cloned
    ``sandbox`` via :func:`_clone_sandbox_spec`) so every
    :class:`OSEnvSpec` field — including ``start_in_scratch`` —
    is carried through. The previous hand-written constructor
    omitted ``start_in_scratch``, silently resetting it to
    ``False`` whenever a terminal inherited its parent's os_env.
    """
    return replace(spec, sandbox=_clone_sandbox_spec(spec.sandbox))


# Regex to strip ANSI escape codes from terminal output.
_ANSI_RE = re.compile(
    r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\].*?(?:\x07|\x1b\\)|\x1b[()][AB012]|\x1b\[[\?]?[0-9;]*[hlm]"
)


def _strip_ansi(text: str) -> str:
    """Remove ANSI escape codes from terminal output."""
    return _ANSI_RE.sub("", text)


def _is_utf8_locale_value(value: str | None) -> bool:
    """Whether a locale string names a UTF-8 codeset.

    A POSIX locale looks like ``language[_TERRITORY][.codeset][@modifier]``;
    the codeset after the dot is what selects the encoding (``en_US.UTF-8``,
    ``C.UTF-8``). Bare ``C`` / ``POSIX`` and empty values are not UTF-8.
    Matching is case- and separator-insensitive (``utf8`` == ``UTF-8``).

    :param value: A locale string such as ``"C.UTF-8"``, or ``None``.
    :returns: ``True`` when the codeset is UTF-8.
    """
    if not value:
        return False
    codeset = value.split("@", 1)[0]
    codeset = codeset.rsplit(".", 1)[-1] if "." in codeset else ""
    return codeset.replace("-", "").lower() == "utf8"


def _has_utf8_locale(env: dict[str, str]) -> bool:
    """Whether the env already carries a UTF-8 signal the TUI CLIs honor.

    The CLIs that mis-decode (opencode/pi/hermes) read ``LC_ALL`` / ``LANG``
    directly rather than calling ``setlocale``, so only those two vars count
    here; a UTF-8 ``LC_CTYPE`` alone does not help them. Per POSIX precedence
    a non-empty ``LC_ALL`` overrides ``LANG``.

    :param env: The prospective terminal spawn environment.
    :returns: ``True`` when the effective ``LC_ALL``/``LANG`` names UTF-8.
    """
    lc_all = env.get("LC_ALL")
    if lc_all:
        return _is_utf8_locale_value(lc_all)
    return _is_utf8_locale_value(env.get("LANG"))


def terminal_pane_environment(
    *,
    inherit_env: bool,
    env: Mapping[str, str],
    env_unset: Iterable[str],
    launch_environment: Mapping[str, str] | None = None,
    sandbox_policy: SandboxPolicy | None = None,
) -> dict[str, str]:
    """
    Build the environment a terminal pane's command starts with.

    Clipboard and sandbox adjustments made later by :meth:`TerminalInstance.launch`
    are not included.

    :param inherit_env: Whether the pane inherits the current process environment.
    :param env: Per-terminal overrides, e.g. ``{"CLAUDE_CONFIG_DIR": "/srv/claude"}``.
    :param env_unset: Names removed after the overrides, e.g. ``["ANTHROPIC_API_KEY"]``.
    :param launch_environment: This launch's lifecycle identity variables, or
        ``None`` when there are none.
    :param sandbox_policy: Active sandbox whose env allowlist filters the inherited
        environment, or ``None`` when the pane is not sandboxed.
    :returns: The pane environment, e.g. ``{"HOME": "/home/user", "LANG": "C.UTF-8"}``.
    """
    # Do NOT advertise the tmux control socket path to the
    # pane. The tmux server runs unsandboxed, so exposing its socket
    # let pane code run ``tmux -S <sock> run-shell '...'`` to execute
    # commands outside the sandbox. The host-side control plane
    # addresses the socket via the instance's ``socket_path`` and never
    # needs the env var; any inherited value is stripped below too.
    if not inherit_env:
        result: dict[str, str] = {}
    elif sandbox_policy is not None and sandbox_policy.active:
        result = build_helper_env(os.environ, sandbox_policy)
    else:
        result = os.environ.copy()
    result.pop("OMNIGENT_TMUX_SOCK", None)
    # Apply per-terminal env overrides (takes precedence over inherited env).
    result.update(env)
    # Apply exclusions last so overrides cannot leak credentials to MCP servers.
    for key in env_unset:
        result.pop(key, None)
    # Never reuse a parent's launch identity if diagnostic initialization fails.
    for key in (
        TERMINAL_INSTANCE_ID_ENV,
        TERMINAL_LAUNCH_ID_ENV,
        TERMINAL_LAUNCH_SESSION_ID_ENV,
    ):
        result.pop(key, None)
    result.update(launch_environment or {})
    # Strip the runner-auth secret: native agents run their shell in
    # this tmux pane, so the binding token must never reach it.
    # After ``update`` so overrides can't re-admit it.
    result = strip_runner_auth_secrets(result)
    # Force a UTF-8 locale into the pane env when the inherited env
    # carries no UTF-8 signal in the vars the native TUI CLIs actually
    # read (LC_ALL/LANG). Without it, CLIs that read LC_ALL/LANG directly
    # (opencode/pi/hermes) instead of calling setlocale fall back to an
    # ASCII/Latin-1 codeset and re-encode their UTF-8 output byte-by-byte,
    # rendering multibyte characters as mojibake in the pane (issue #2427).
    _apply_utf8_locale_default(result)
    return result


def _apply_utf8_locale_default(env: dict[str, str]) -> None:
    """Force ``LANG=LC_ALL=C.UTF-8`` when the env lacks a UTF-8 locale signal.

    Mutates ``env`` in place. No-op on Windows (tmux terminals are POSIX-only)
    and when the operator already supplied a UTF-8 ``LC_ALL``/``LANG`` (that
    value is preserved). A pinned non-UTF-8 ``LC_ALL`` (e.g. ``C``) is
    corrected. ``C.UTF-8`` is chosen because it needs no locale archive and so
    is present on minimal container images where ``en_US.UTF-8`` is not.

    :param env: The terminal spawn environment to normalize.
    """
    if IS_WINDOWS:
        return
    if _has_utf8_locale(env):
        return
    env["LANG"] = "C.UTF-8"
    env["LC_ALL"] = "C.UTF-8"


def _tmux_available() -> bool:
    """Check if tmux is installed."""
    return shutil.which("tmux") is not None


class TmuxUnavailableError(OmnigentError, RuntimeError):
    """The host has no tmux that managed terminals can use.

    Coded ``HARNESS_NOT_CONFIGURED``: only the person can fix the host's tmux,
    and the message says how, so a terminal start failure shows it verbatim.
    Subclasses :class:`RuntimeError` so callers that already catch that keep
    working.
    """

    def __init__(self, message: str) -> None:
        """
        :param message: Client-safe remedy, e.g. ``"tmux 3.2 is too old; ..."``.
        """
        super().__init__(message, code=ErrorCode.HARNESS_NOT_CONFIGURED)


@functools.lru_cache(maxsize=8)
def _tmux_executable_for_path(path_env: str) -> str:
    """Resolve tmux against one ``PATH`` value, cached so repeated idle polls
    don't re-walk every ``PATH`` entry on each fork+exec.

    A changed ``PATH`` re-resolves, but a tmux moved within an unchanged
    ``PATH`` keeps the cached path for the process lifetime. An empty value
    falls back to the default search path. ``_require_supported_tmux`` still
    does a live ``shutil.which`` at setup.
    """
    return shutil.which("tmux", path=path_env or None) or "tmux"


def _tmux_executable() -> str:
    """Resolve the tmux binary once per ``PATH`` instead of per invocation."""
    return _tmux_executable_for_path(os.environ.get("PATH", ""))


def _require_supported_tmux() -> None:
    """Fail before terminal setup when tmux is missing, unknown, or too old."""
    reason = tmux_unavailable_reason()
    if reason is not None:
        raise TmuxUnavailableError(reason)


def _process_alive(pid: int) -> bool:
    """
    Return whether a process with *pid* currently exists.

    Used by the orphan sweep as the owner-death check. The check is
    conservative in the dangerous direction: ``ProcessLookupError`` is a
    definitive "gone", while a reused pid (or one owned by another user,
    which raises ``PermissionError``) reads as alive and merely defers
    the reap to a later sweep — it can never kill a live owner's
    terminal.

    :param pid: Process id recorded at instance creation,
        e.g. ``48213``.
    :returns: ``True`` when a process with that pid exists.
    """
    # POSIX uses ``os.kill(pid, 0)`` so a killed-but-not-yet-reaped zombie
    # still counts as present (matches ``process_manager._pid_alive``). The
    # ``_proc.process_alive`` psutil probe treats a zombie as gone and can
    # transiently miss a live process, which raced the orphan sweep against a
    # just-exited owner. ``os.kill(pid, 0)`` can't be used on Windows (maps to
    # TerminateProcess and would kill the target), so fall back to psutil there.
    if IS_WINDOWS:
        return _proc.process_alive(pid)
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminals_tmp_root() -> Path:
    """
    Return the directory scanned for terminal instance dirs.

    Indirection point so tests can retarget the orphan sweep at a
    scratch directory without monkeypatching the process-wide
    ``tempfile`` module (see omnigent-testing rule 14).

    :returns: The system temp directory, e.g. ``Path("/tmp")``.
    """
    return Path(tempfile.gettempdir())


def reap_orphaned_terminals() -> int:
    """
    Kill terminal tmux servers whose owning process is gone.

    Terminal tmux servers are deliberately detached so they survive
    transient client disconnects; graceful shutdown closes them
    (``TerminalRegistry.shutdown``), but a SIGKILL'd runner — or one
    whose whole process group is torn down by a test harness — leaks
    them forever, one per session now that runner-bound SDK sessions
    auto-create the embedded REPL terminal. Each instance dir records
    its owner's PID, namespace and boot at creation. A global maintenance
    sweep kills only servers with a proven dead owner in the same process
    domain. Legacy,
    unreadable and foreign ownership records are preserved.

    :returns: The number of orphaned instance dirs reaped.
    """
    if not _tmux_available():
        return 0
    reaped = 0
    for entry in _terminals_tmp_root().glob(f"{_TERMINAL_DIR_PREFIX}*"):
        claim = owner_claim.read_owner_claim(entry)
        if claim is None or not owner_claim.owner_is_gone(claim, process_alive=_process_alive):
            continue
        socket_path = entry / "tmux.sock"
        had_socket = socket_path.exists()
        if had_socket:
            try:
                result = subprocess.run(
                    ["tmux", "-S", str(socket_path), "kill-server"],
                    check=False,
                    capture_output=True,
                    timeout=_REAP_KILL_TIMEOUT_S,
                )
            except (OSError, subprocess.TimeoutExpired):
                logger.warning(
                    "Could not reap terminal %s; preserving its socket for retry", entry
                )
                continue
            if result.returncode != 0 and socket_path.exists():
                detail = result.stderr.decode(errors="replace").strip()
                if not _tmux_reports_target_gone(detail):
                    # Keep the control socket until cleanup is confirmed.
                    logger.warning(
                        "tmux orphan cleanup failed (rc=%s) for %s; preserving its "
                        "socket for retry",
                        result.returncode,
                        entry,
                    )
                    continue
        shutil.rmtree(entry, ignore_errors=True)
        # Record what the sweep destroyed. The socket path is the join key
        # against the owning session's "no server running on <socket>" exit,
        # so a killed terminal ties to that session, not a mystery loss. A
        # missing socket is called out explicitly so the line never implies
        # a tmux server was killed when none existed.
        logger.warning(
            "orphan sweep reaped terminal instance dir %s "
            "(tmux server socket %s%s, owner pid %s no longer running)",
            entry.name,
            socket_path,
            "" if had_socket else " was already gone",
            claim.pid,
        )
        reaped += 1
    return reaped


class CwdOverrideRefused(ValueError):
    """A terminal cwd override was refused; the message is safe to show the caller."""


def resolve_cwd_override_path(base_cwd: str, cwd_override: str) -> tuple[str, str]:
    """
    Resolve *base_cwd* and a caller-supplied cwd override, each exactly once.

    A result that still contains a symlink (resolution gave up at a loop) is
    refused, because a later open or bind would follow that link. Callers that
    need containment pass the returned pair to :func:`require_cwd_within`, which
    compares these same strings without resolving again, so the path that is
    checked is the path that is used.

    :param base_cwd: The terminal's cwd before any override, e.g. ``"/work/repo"``.
    :param cwd_override: The requested cwd, absolute or relative to *base_cwd*.
    :returns: ``(root, resolved)``: the canonical root and the canonical override.
    :raises CwdOverrideRefused: When either path cannot be resolved.
    """
    root = os.path.realpath(os.path.expanduser(base_cwd))
    if has_unresolved_symlink(root):
        raise CwdOverrideRefused(f"terminal cwd root {root} could not be resolved")
    expanded = os.path.expanduser(cwd_override)
    candidate = expanded if os.path.isabs(expanded) else os.path.join(root, expanded)
    resolved = os.path.realpath(candidate)
    if has_unresolved_symlink(resolved):
        raise CwdOverrideRefused(
            f"cwd override {cwd_override!r} could not be resolved: "
            "its path goes through a symlink loop."
        )
    return root, resolved


def require_cwd_within(
    root: str, resolved: str, cwd_override: str, *, sandboxed: bool = False
) -> None:
    """
    Refuse *resolved* unless it is *root* or under it.

    A pure string comparison on the canonical paths from
    :func:`resolve_cwd_override_path`; nothing is resolved again here.

    :param root: Canonical root, e.g. ``"/work/repo"``.
    :param resolved: Canonical override, e.g. ``"/work/repo/sub"``.
    :param cwd_override: The override as the caller gave it, for the message.
    :param sandboxed: The terminal runs sandboxed, so the refusal says why the
        root matters. Set it only when the launch decision says so.
    :raises CwdOverrideRefused: When *resolved* is outside *root*.
    """
    probe = resolved if resolved.endswith(os.sep) else resolved + os.sep
    if probe.startswith(containment_prefix(root)):
        return
    if sandboxed:
        reason = (
            "This terminal runs sandboxed, so an escaping path would become the "
            "sandbox's workspace root; the override must stay under the root."
        )
    else:
        # The builder check's original wording, kept verbatim.
        reason = (
            "A terminal cwd override must point at the spec's cwd or a subdirectory "
            "of it; pointing elsewhere would escape the sandbox's filesystem and "
            "dotfile-masking anchors."
        )
    raise CwdOverrideRefused(
        f"cwd override {cwd_override!r} resolves to {resolved} which is outside the "
        f"allowed root {root}. {reason}"
    )


def resolve_cwd_override(
    base_cwd: str,
    cwd_override: str,
    *,
    contain: bool = True,
    sandboxed: bool = False,
) -> str:
    """
    Resolve a caller-supplied cwd override against *base_cwd*.

    The override is resolved once (see :func:`resolve_cwd_override_path`). With
    *contain*, that same resolved path must be *base_cwd* or under it. Callers
    pass ``contain`` when the terminal will run sandboxed, since then an
    escaping path could become the sandbox's workspace root.

    :param base_cwd: The terminal's cwd before any override, e.g. ``"/work/repo"``.
    :param cwd_override: The requested cwd, absolute or relative to *base_cwd*.
    :param contain: Refuse a result outside *base_cwd*.
    :param sandboxed: Passed to :func:`require_cwd_within` for the message.
    :returns: The resolved absolute path to start the terminal in.
    :raises CwdOverrideRefused: When the override cannot be resolved, or escapes
        *base_cwd* while *contain* is set.
    """
    root, resolved = resolve_cwd_override_path(base_cwd, cwd_override)
    if contain:
        require_cwd_within(root, resolved, cwd_override, sandboxed=sandboxed)
    return resolved


def sdk_default_sandbox_applies(environment_spec: OSEnvSpec, *, sdk_model_access: bool) -> bool:
    """
    Whether a terminal with no ``sandbox:`` block gets the platform default sandbox.

    Only SDK-owned terminals (launched with Claude model access) inherit implicit
    containment. Every other pane starts unwrapped. The registry's launch and the
    cwd-override containment decision both call this, so the two cannot drift.

    :param environment_spec: The effective :class:`OSEnvSpec` of the launch.
    :param sdk_model_access: Whether the launch has Claude model access.
    :returns: ``True`` when the platform default sandbox should be used.
    """
    return environment_spec.sandbox is None and sdk_model_access


def launch_sandbox_active(
    environment_spec: OSEnvSpec,
    *,
    sdk_model_access: bool,
    cwd: Path,
) -> bool:
    """
    Whether a terminal built from *environment_spec* runs inside an active sandbox.

    Mirrors the launch: ``type: none`` is unsandboxed, an omitted block is sandboxed
    only when :func:`sdk_default_sandbox_applies`, and any other block is decided by
    :func:`resolve_sandbox`. Errors from that decision propagate to the caller.

    :param environment_spec: The effective :class:`OSEnvSpec` of the launch.
    :param sdk_model_access: Whether the launch has Claude model access.
    :param cwd: The directory the sandbox would be resolved against.
    :returns: ``True`` when the launch runs sandboxed.
    """
    sandbox = environment_spec.sandbox
    if sandbox is None:
        if not sdk_default_sandbox_applies(environment_spec, sdk_model_access=sdk_model_access):
            return False
    elif sandbox.type == "none":
        return False
    return resolve_sandbox(environment_spec, cwd).active


# Runner-host kill switch for the SEC-38820 check in :func:`build_terminal_os_env_spec`: ``1``
# allows a terminal cwd override inside ``.git`` again. Read from the runner's own environment,
# which neither the agent nor a session collaborator sets.
_ALLOW_GIT_DIR_CWD_ENV = "OMNIGENT_TERMINAL_ALLOW_GIT_DIR_CWD"


def _allow_git_dir_cwd() -> bool:
    return os.environ.get(_ALLOW_GIT_DIR_CWD_ENV) == "1"


def _passes_through_git_dir(
    cwd: str, trusted_root: str | None = None, *, allowed_root: str | None = None
) -> bool:
    """
    Whether a terminal cwd passes through a ``.git`` directory (SEC-38820).

    Only the part of the resolved *cwd* below the session's trusted root is checked, so a
    workspace that itself lives under a ``.git``-named directory (a linked worktree in
    ``repo/.git/wt``) keeps working; outside the trusted root the whole path is checked.
    Folded, because a case-insensitive filesystem resolves ``.GIT`` to the same directory.
    """
    resolved = Path(cwd).expanduser().resolve(strict=False)
    root = (
        Path(trusted_root).expanduser().resolve(strict=False)
        if trusted_root is not None
        else (
            Path(allowed_root).expanduser().resolve(strict=False)
            if allowed_root is not None
            else None
        )
    )
    try:
        checked_parts = resolved.relative_to(root).parts if root is not None else resolved.parts
    except ValueError:
        checked_parts = resolved.parts
    return any(part.casefold() == ".git" for part in checked_parts)


def refuse_git_dir_cwd(
    cwd: str | None, trusted_root: str | None = None, *, allowed_root: str | None = None
) -> None:
    """
    Refuse a named-sandbox terminal cwd inside the repository's ``.git`` directory (SEC-38820).

    The sandbox masks the hidden entries of its cwd and anchors its grants there, so a cwd
    inside the git metadata would expose ``.git`` (config, hooks) to the terminal and to
    anything reading through its environment, and the runner runs host-side git against it.

    Call this only for a named sandbox. A ``sandbox: none`` terminal masks nothing, and an
    unset sandbox leaves its shell unsandboxed; its file environment is anchored at the
    trusted root instead (see :func:`_file_environment_spec`).

    :param cwd: The terminal's effective cwd.
    :param trusted_root: The session root the override was vetted against, when the caller
        materialized it; ``allowed_root`` is used otherwise.
    :param allowed_root: The cwd the override must stay inside, when no trusted root is given.
    :raises ValueError: When the checked path passes through a ``.git`` directory and the
        runner-host kill switch is off.
    """
    if cwd is None or not _passes_through_git_dir(cwd, trusted_root, allowed_root=allowed_root):
        return
    if not _allow_git_dir_cwd():
        resolved = Path(cwd).expanduser().resolve(strict=False)
        raise CwdOverrideRefused(
            f"cwd {cwd!r} resolves to {resolved}, inside the repository's .git directory. "
            "A named sandbox refuses git metadata as a cwd. Point the terminal at the working "
            "tree, or use a sandbox: none terminal or override to browse it."
        )


def _linked_worktree_git_dirs(git_file: Path) -> list[Path]:
    """
    Return the git directories a linked worktree's ``.git`` file points to (SEC-38820).

    Host git reads ``config`` and ``hooks`` from the common directory named by the worktree's
    ``commondir``, so both are returned. A file git would not read yields nothing.
    """
    try:
        first_line = git_file.read_text(encoding="utf-8", errors="replace").strip().splitlines()[0]
    except (OSError, IndexError):
        return []
    prefix = "gitdir:"
    if not first_line.startswith(prefix):
        return []
    git_dir = (git_file.parent / first_line[len(prefix) :].strip()).resolve(strict=False)
    try:
        commondir = (git_dir / "commondir").read_text(encoding="utf-8").strip()
    except OSError:
        return [git_dir]
    return [git_dir, (git_dir / commondir).resolve(strict=False)]


def _trusted_root_git_paths(trusted_root: Path) -> list[Path]:
    """
    Return the git metadata host git reads for a session root (SEC-38820).

    Git's own discovery stops at the first ``.git`` at or above the root, so only that one counts.
    """
    for directory in (trusted_root, *trusted_root.parents):
        entry = directory / ".git"
        if entry.is_dir():
            return [entry]
        if entry.is_file():
            return [entry, *_linked_worktree_git_dirs(entry)]
    return []


def trusted_root_git_masks(cwd: str, trusted_root: str) -> list[str]:
    """
    Return the mask paths that hide the trusted root's git metadata under *cwd* (SEC-38820).

    A named sandbox masks hidden entries only at the top level of its cwd. With a cwd above the
    workspace, ``<workspace>/.git`` sits one level down, unmasked and writable under ``.``, and the
    runner runs host git against it. Only metadata inside *cwd* is returned, since the sandbox
    grants nothing else. An entry nested under another returned path is dropped, because the
    outer mask already hides it.

    :param cwd: The sandbox's effective cwd.
    :param trusted_root: The session root the override was vetted against.
    :returns: Absolute paths to mask, possibly empty.
    """
    cwd_path = Path(cwd).expanduser().resolve(strict=False)
    root = Path(trusted_root).expanduser().resolve(strict=False)
    if cwd_path not in root.parents:
        # At the root, the sandbox already masks the top-level ``.git`` entry by default.
        return []
    inside = [
        path
        for path in _trusted_root_git_paths(root)
        if path == cwd_path or cwd_path in path.parents
    ]
    kept: list[Path] = []
    for path in sorted(inside, key=lambda p: len(p.parts)):
        if not any(path == other or other in path.parents for other in kept):
            kept.append(path)
    return [str(path) for path in kept]


def mask_trusted_root_git(os_env_spec: OSEnvSpec, trusted_root: str | None) -> None:
    """
    Add the trusted root's git metadata to a named sandbox's ``mask_paths`` (SEC-38820).

    Call it only for a cwd override. A ``none`` or unset sandbox is left alone: ``none`` masks
    nothing, and an unset sandbox's file environment is anchored at the root instead (see
    :func:`_file_environment_spec`). A ``.git`` or ``*`` entry in ``cwd_allow_hidden`` exposes the
    root's ``.git`` on purpose, so nothing is added. The runner-host kill switch turns this off.

    :param os_env_spec: The effective spec, mutated in place; its sandbox must be a private copy.
    :param trusted_root: The session root the override was vetted against, if any.
    """
    sandbox = os_env_spec.sandbox
    if (
        trusted_root is None
        or os_env_spec.cwd is None
        or sandbox is None
        or sandbox.type in (None, "none")
        or _allow_git_dir_cwd()
    ):
        return
    allowed_hidden = sandbox.cwd_allow_hidden or []
    if ".git" in allowed_hidden or "*" in allowed_hidden:
        return
    masks = trusted_root_git_masks(os_env_spec.cwd, trusted_root)
    existing = list(sandbox.mask_paths or [])
    added = [mask for mask in masks if mask not in existing]
    if not added:
        return
    sandbox.mask_paths = existing + added
    logger.info(
        "SEC-38820: masking the trusted root's git metadata %s under cwd %s",
        added,
        os_env_spec.cwd,
    )


def build_terminal_os_env_spec(
    spec: TerminalEnvSpec,
    *,
    parent_os_env_spec: OSEnvSpec | None = None,
    cwd_override: str | None = None,
    sandbox_override: str | None = None,
    cwd_trusted_root: str | None = None,
) -> OSEnvSpec:
    effective_os_env_spec: OSEnvSpec | None = None
    if spec.os_env == "inherit" or spec.os_env is None:
        effective_os_env_spec = (
            _clone_os_env_spec(parent_os_env_spec) if parent_os_env_spec is not None else None
        )
    elif isinstance(spec.os_env, OSEnvSpec):
        effective_os_env_spec = _clone_os_env_spec(spec.os_env)

    if effective_os_env_spec is None:
        effective_os_env_spec = OSEnvSpec(
            type="caller_process",
            cwd=os.getcwd(),
            sandbox=OSEnvSandboxSpec(type="none"),
        )

    mask_root: str | None = None
    if cwd_override is not None:
        if not spec.allow_cwd_override:
            raise CwdOverrideRefused("This terminal does not allow cwd overrides")
        # Containment check, for every launch through this builder (REST
        # included): the cwd override must resolve to the spec's cwd or a
        # subdirectory of it. Without this guard, an override with
        # ``allow_cwd_override: true`` could repoint the terminal anchor
        # anywhere (``/``, ``~/.ssh``, ``/etc``), which would move the
        # sandbox's bind root or the dotfile-masking anchor, and grant
        # writes via ``write_paths: ["."]``.
        #
        # Relative overrides are interpreted against the spec's cwd
        # (not the supervisor's ``os.getcwd()``) so the LLM can say
        # ``cd .worktrees/foo`` without depending on where the
        # supervisor was launched from. Both forms are fully resolved
        # (symlinks included) before the check, and a result that
        # still contains a link is refused.
        named_root = effective_os_env_spec.cwd or os.getcwd()
        resolved_cwd = resolve_cwd_override(named_root, cwd_override, contain=True)
        # SEC-38820: a named sandbox masks the hidden entries of its cwd and anchors its grants
        # there, so a cwd inside the git metadata would expose .git (config, hooks) through the
        # terminal's sandbox, and the runner runs host-side git against it. A caller that
        # materialized a placeholder spec cwd as the override passes ``cwd_trusted_root``, since
        # the allowed root then is the override itself. Unset and ``none`` sandboxes are exempt:
        # their shell is unsandboxed, and an unset one's file environment is anchored at the
        # trusted root by :func:`_file_environment_spec`.
        sandbox_type = (
            sandbox_override
            if sandbox_override is not None
            else (
                effective_os_env_spec.sandbox.type
                if effective_os_env_spec.sandbox is not None
                else None
            )
        )
        if sandbox_type not in (None, "none"):
            refuse_git_dir_cwd(resolved_cwd, cwd_trusted_root, allowed_root=named_root)
        # SEC-38820: an override above the root takes the root's git metadata out of the
        # sandbox's reach instead of being refused; see mask_trusted_root_git.
        mask_root = cwd_trusted_root or named_root
        effective_os_env_spec.cwd = resolved_cwd

    if sandbox_override is not None:
        if not spec.allow_sandbox_override:
            raise ValueError("This terminal does not allow sandbox overrides")
        sandbox = effective_os_env_spec.sandbox or OSEnvSandboxSpec(type="none")
        # Programmatic specs can bypass the loader's network policy guard.
        if sandbox.requires_network_enforcement:
            raise ValueError(
                "sandbox_override is not allowed on a terminal whose "
                "effective sandbox declares egress_rules, git_ssh, or tcp_egress: overriding "
                "to 'none' would drop hard network "
                "enforcement while network policy remains as inert "
                "decoration on the policy."
            )
        if any(p.copy_on_write for p in sandbox.write_path_specs):
            raise ValueError("sandbox_override is not allowed with copy_on_write paths")
        sandbox.type = sandbox_override
        effective_os_env_spec.sandbox = sandbox

    mask_trusted_root_git(effective_os_env_spec, mask_root)
    return effective_os_env_spec


def _file_environment_spec(
    spec: TerminalEnvSpec,
    effective_os_env_spec: OSEnvSpec,
    *,
    parent_os_env_spec: OSEnvSpec | None,
    cwd_override: str | None,
    cwd_trusted_root: str | None,
) -> OSEnvSpec:
    """
    Return the spec the terminal's file environment is built from (SEC-38820).

    The shell keeps the cwd it was launched in, but an unset sandbox leaves the shell
    unsandboxed and its file environment gets the platform default sandbox. Anchored at a
    ``.git`` cwd, that would let the file routes read ``.git/config``, so the file environment
    is anchored at the trusted root instead, where the default sandbox masks the ``.git`` entry.
    A cwd above the root is anchored the same way, since the default sandbox masks only its own
    top level and would leave ``<root>/.git`` writable.
    """
    if (
        cwd_override is None
        or effective_os_env_spec.sandbox is not None
        or effective_os_env_spec.cwd is None
        or _allow_git_dir_cwd()
    ):
        return effective_os_env_spec
    root = cwd_trusted_root
    if root is None:
        root = (
            build_terminal_os_env_spec(spec, parent_os_env_spec=parent_os_env_spec).cwd
            or os.getcwd()
        )
    root_path = Path(root).expanduser().resolve(strict=False)
    cwd_path = Path(effective_os_env_spec.cwd).expanduser().resolve(strict=False)
    if not (
        _passes_through_git_dir(effective_os_env_spec.cwd, root) or cwd_path in root_path.parents
    ):
        return effective_os_env_spec
    return replace(effective_os_env_spec, cwd=str(root_path))


@dataclass
class TerminalInstance:
    """
    One running tmux session for a terminal environment.

    :param name: Terminal name from the agent spec, e.g. ``"bash"``.
    :param session_key: Per-launch session key, e.g. ``"s1"``.
    :param socket_path: Private tmux socket path for this instance.
    :param private_dir: Private directory holding the tmux socket and
        any forked workspace state.
    :param os_env: Optional OS environment backing this terminal.
    :param command: Executable to run inside tmux, e.g. ``"bash"``.
    :param args: Command arguments.
    :param env: Extra environment variables for the terminal process.
    :param env_unset: Environment variables to strip from the
        terminal's environment before launching, e.g.
        ``["DATABRICKS_CONFIG_PROFILE"]``. Applied AFTER ``env``
        is merged, so a listed key is removed unconditionally —
        if the same key also appears in ``env``, the strip wins.
        Intentional: ``env_unset`` is a leak-prevention boundary,
        not a soft default.
    :param inherit_env: Whether to start from ``os.environ`` before applying
        ``env`` / ``env_unset``.
    :param sandbox_policy: Optional sandbox wrapper policy.
    :param conversation_link: Optional web UI link for the owning
        conversation, e.g. ``"/c/conv_abc123"``.
    :param scrollback: Tmux scrollback history limit.
    :param tmux_allow_passthrough: Whether pane applications may use
        tmux passthrough escapes to query/control the attached terminal.
    :param tmux_start_on_attach: Whether to delay command startup until
        the first tmux client attaches to the session.
    :param running: Whether the tmux server is currently expected to
        be alive.
    :param agent_accessible: Whether the model-facing ``sys_terminal_*``
        tools may reach this terminal. Only terminals the agent launched or
        that a client created from the agent spec's declarations are; runner
        panes such as the REPL are not.
    """

    name: str
    session_key: str
    socket_path: Path
    private_dir: Path
    os_env: OSEnvironment | None = None
    command: str = "bash"
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    env_unset: list[str] = field(default_factory=list)
    inherit_env: bool = True
    sandbox_policy: SandboxPolicy | None = None
    conversation_link: str | None = None
    # Egress allow-list to enforce for this terminal. Populated
    # from the effective ``OSEnvSandboxSpec.egress_rules`` at
    # create-instance time. When non-empty AND the sandbox uses
    # a spawn-time backend (``linux_bwrap`` / ``darwin_seatbelt``),
    # :meth:`launch` starts a parent-side L7 MITM proxy and threads
    # ``HTTP_PROXY`` / ``HTTPS_PROXY`` / CA env vars through to the
    # tmux-spawned shell so its outbound HTTP(S) traffic is
    # allow-listed by the same engine that gates the helper. The
    # ``SandboxPolicy.egress_relay_port`` / ``egress_socket_path``
    # fields are populated from the proxy handle before encoding
    # the policy into the launcher script.
    egress_rules: list[EgressRuleEntry] | None = None
    egress_allow_private_destinations: bool = False
    model_access: ClaudeModelAccess | None = field(default=None, repr=False)
    scrollback: int = 10000
    tmux_allow_passthrough: bool = False
    agent_accessible: bool = False
    tmux_start_on_attach: bool = False
    # Keep the private tmux server alive after the pane's inner process exits
    # (``remain-on-exit`` / ``exit-empty off``). Opt-in per terminal because it
    # changes the ``has-session``-means-alive contract: with it on, liveness is
    # decided by ``#{pane_dead}`` (see :meth:`is_alive`), not session existence.
    # Enabled for the claude-native agent terminal so a single inner-CLI exit no
    # longer reaps the server and cascades into ``no server running`` (#540).
    keep_alive_after_exit: bool = False
    running: bool = False
    launch_cwd: str | None = None
    # Runtime-owned observation; never part of the portable terminal spec.
    program_status_app: str | None = None
    program_status: ProgramStatusReader | None = field(default=None, init=False, repr=False)
    # Owned per-launch egress proxy. ``None`` when the sandbox
    # carries no ``egress_rules`` or the backend doesn't need a
    # spawn-time wrap (the ``none`` backend does nothing here). Cleaned
    # up in :meth:`close` so the asyncio thread and the bound
    # Unix socket don't outlive the terminal.
    _egress_handle: EgressProxyHandle | None = field(default=None, repr=False)
    _egress_tmpdir: Path | None = field(default=None, repr=False)
    _git_ssh_broker: GitSshBroker | None = field(default=None, repr=False)
    _git_ssh_tmpdir: Path | None = field(default=None, repr=False)
    _tcp_egress_broker: TcpEgressBroker | None = field(default=None, repr=False)
    _tcp_egress_tmpdir: Path | None = field(default=None, repr=False)
    _exec_launcher_path: Path | None = field(default=None, init=False, repr=False)
    _launch_command_tmpdir: Path | None = field(default=None, init=False, repr=False)
    # Wall time of the last launch's tmux subprocess, for launch stage timings.
    tmux_exec_ms: int | None = field(default=None, init=False, repr=False)
    _launch_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _resource_cleanup_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _clipboard_bridge: TerminalClipboardBridge | None = field(default=None, init=False, repr=False)
    _idle_task: asyncio.Task[None] | None = field(default=None, repr=False)
    # Threaded idle-watcher state. Mirrors :attr:`_idle_task` but for
    # callers that don't have a long-lived event loop (the Omnigent path:
    # ``SysTerminalLaunchTool`` runs ``asyncio.run`` per call, so an
    # asyncio task started inside it dies the moment ``launch``
    # returns). The thread polls tmux capture-pane synchronously
    # under ``_idle_stop_event``.
    _idle_thread: threading.Thread | None = field(default=None, repr=False)
    _idle_stop_event: threading.Event | None = field(default=None, repr=False)
    # Pulls a backed-off watcher back to base cadence on turn/client/close events.
    _idle_wake_signal: _WakeSignal | None = field(default=None, repr=False)
    # Copy-on-write so the watcher thread can iterate without a lock.
    _idle_listeners: tuple[Callable[[], None], ...] = field(default=(), repr=False)
    # Monotonic timestamp of the last client interaction observed on this
    # terminal's web attach (keystroke / focus / mouse / resize / connect /
    # disconnect — see :meth:`note_client_interaction`). The idle watcher
    # discounts pane changes that land within a short window of this stamp,
    # so a client attaching, detaching, focusing, clicking, or typing does
    # not read as agent activity. ``-inf`` until the first interaction.
    _last_client_interaction_at: float = field(default=float("-inf"), repr=False)
    _last_pane_snapshot: str | None = field(default=None, repr=False)
    _last_exit_snapshot: str | None = field(default=None, repr=False)
    _last_capture_at: float | None = field(default=None, repr=False)
    # Monotonic stamps from the threaded idle watcher: when it started, its
    # latest capture, and the latest capture that agent output changed.
    _screen_watch_started_at: float | None = field(default=None, repr=False)
    _screen_watched_at: float | None = field(default=None, repr=False)
    _screen_changed_at: float | None = field(default=None, repr=False)
    _backoff_predicate_failure_logged: bool = field(default=False, init=False, repr=False)
    _probe_failures: deque[dict[str, object]] = field(
        default_factory=lambda: deque(maxlen=2 * _IDLE_EXIT_FAILURE_THRESHOLD),
        init=False,
        repr=False,
    )
    diagnostic_id: str = field(default_factory=lambda: uuid.uuid4().hex, init=False, repr=False)
    lifecycle_trace: TerminalLifecycleTrace = field(
        default_factory=TerminalLifecycleTrace, init=False, repr=False
    )
    # Launched-command status (possibly a wrapper), captured from tmux
    # ``#{pane_dead_status}``; see ``last_exit_status`` for ``None`` semantics.
    _last_exit_status: int | None = field(default=None, repr=False)
    _last_exit_signal: str | None = field(default=None, repr=False)
    # Diagnostics for the "tmux unavailable" exit path: the stderr of the last
    # failed capture-pane probe, and of the has-session probe that then
    # confirmed the session gone. The has-session stderr is what separates a
    # whole-server death ("no server running on <socket>" — machine slept, tmux
    # killed, socket dir reaped) from a single-session kill ("can't find
    # session"). ``None`` until such a probe fails.
    _last_capture_probe_error: str | None = field(default=None, repr=False)
    _last_session_probe_error: str | None = field(default=None, repr=False)

    @property
    def tmux_target(self) -> str:
        """The tmux target for send-keys/capture-pane (always 'main')."""
        return "main"

    def note_client_interaction(self) -> None:
        """Record that a web client just interacted with this terminal.

        Called from the WebSocket attach bridge on every client event —
        connect, disconnect, a forwarded keystroke/focus/mouse byte, or a
        resize message. The idle watcher reads
        :attr:`_last_client_interaction_at` and discounts pane changes
        within a short window of it, so client-driven repaints (attach /
        detach reflow, focus in/out, clicks, typing) don't register as
        agent activity.

        Thread-safety: this is written on the event loop (the attach
        bridge) and read on the watcher's daemon thread. It's a single
        ``float`` assignment, atomic under the GIL, so no lock is needed —
        a stale read is at worst a timestamp a few milliseconds old, which
        the window tolerates.

        :returns: None.
        """
        self._last_client_interaction_at = time.monotonic()
        # A client interaction is a one-off repaint, not sustained agent work,
        # so pull a quiesced watcher to base cadence for a single look.
        self.wake_idle_watcher()

    def wake_idle_watcher(self, *, expect_output: bool = False) -> None:
        """Pull a backed-off idle watcher back to its base poll interval.

        Called when external activity means the pane is about to change (a turn
        start, a client interaction, or a ``send``) so a quiesced watcher need
        not wait out its grown interval to notice. ``expect_output`` holds the
        base cadence through a turn's setup lull (see
        :data:`_IDLE_POLL_WAKE_GRACE_SECONDS`). A no-op when no threaded watcher
        is running.
        """
        wake_signal = self._idle_wake_signal
        if wake_signal is not None:
            wake_signal.wake(expect_output=expect_output)

    def add_idle_listener(self, callback: Callable[[], None]) -> Callable[[], None]:
        """
        Call *callback* on the watcher thread each time the pane goes quiet.

        Fires whether or not an ``on_idle`` callback was registered, so a caller
        can react to a finished screen draw without a poll of its own. Unlike
        ``on_idle``, it also fires once a repaint discounted for client
        interaction settles. Keep it cheap and non-blocking; a raising callback
        is logged and skipped.

        :param callback: Zero-argument callable, e.g. one that schedules an
            ``asyncio.Event.set`` on the caller's loop.
        :returns: A function that removes this listener again.
        """
        self._idle_listeners = (*self._idle_listeners, callback)

        def _remove() -> None:
            self._idle_listeners = tuple(
                listener for listener in self._idle_listeners if listener is not callback
            )

        return _remove

    def client_interaction_within(self, window_s: float) -> bool:
        """
        Whether a web client interacted with this terminal in the last *window_s* seconds.

        Read by the native pane reaper as its "a human is here" signal for
        browser viewers: tmux cannot see control-mode input, so the bridge's
        own stamp (:meth:`note_client_interaction`) stands in for it.

        :param window_s: Recency window in seconds, e.g. ``120.0``.
        :returns: ``True`` when the last interaction is younger than *window_s*;
            ``False`` when none was ever observed.
        """
        return time.monotonic() - self._last_client_interaction_at < window_s

    def screen_changed_within(self, window_s: float) -> bool | None:
        """
        Whether agent output changed the screen in the last *window_s* seconds.

        tmux's ``window_activity`` advances on any output, including title
        updates and repaints that leave the screen as it was, so an idle TUI
        with a title spinner reads as busy forever. The native pane reaper
        reads the idle watcher's own screen diff instead when it can.

        :param window_s: Recency window in seconds, e.g. ``120.0``.
        :returns: ``None`` when the watcher has not watched for the whole window
            or its last capture is stale, so the caller must fall back to tmux's
            clock; otherwise whether the screen changed within the window.
        """
        now = time.monotonic()
        started_at = self._screen_watch_started_at
        watched_at = self._screen_watched_at
        if (
            started_at is None
            or watched_at is None
            or now - started_at < window_s
            or now - watched_at > _SCREEN_WATCH_STALE_SECONDS
        ):
            return None
        changed_at = self._screen_changed_at
        return changed_at is not None and now - changed_at < window_s

    def last_pane_text(self) -> str | None:
        """Return the last visible pane text captured for diagnostics.

        The value is updated opportunistically by reads and watcher polls.
        It is intentionally a snapshot, not a live tmux query, so callers can
        still retrieve useful context after tmux has already disappeared.
        """
        snapshot = self._last_pane_snapshot
        if snapshot is None:
            return None
        text = _strip_ansi(snapshot).strip()
        return text or None

    def _remember_pane_snapshot(self, snapshot: str) -> None:
        """Store a pane capture for later exit diagnostics."""
        self._last_pane_snapshot = snapshot
        self._last_capture_at = time.monotonic()

    def last_exit_text(self) -> str | None:
        """Return bounded recent exit history without changing the visible-screen cache."""
        if self._last_exit_snapshot is None:
            return None
        text = _strip_ansi(self._last_exit_snapshot).strip()
        lines = text.splitlines()
        if lines and lines[-1].startswith("Pane is dead ("):
            # Tmux draws its footer below blank padding at the bottom of the pane.
            footer = lines.pop()
            while lines and not lines[-1].strip():
                lines.pop()
            lines.append(footer)
            text = "\n".join(lines)
        return text or None

    def _exit_capture_args(self) -> tuple[str, ...]:
        """Read stable exit-history bounds and capture joined recent records."""
        return (
            "display-message",
            "-p",
            "-t",
            self.tmux_target,
            "#{history_size} #{history_limit}",
            ";",
            "capture-pane",
            "-t",
            self.tmux_target,
            "-p",
            "-e",
            "-J",
            "-S",
            f"-{_EXIT_DIAGNOSTIC_SCROLLBACK_LINES}",
        )

    def _remember_exit_snapshot(self, captured: str) -> None:
        """Omit a leading record that may have lost its credential prefix."""
        bounds, separator, snapshot = captured.partition("\n")
        if not separator:
            return
        try:
            history_size, history_limit = (int(value) for value in bounds.split())
        except ValueError:
            return
        if history_size < 0 or history_limit < 0:
            return
        # Tmux evicts history in 10% batches; small buffers can already have
        # lost the first record's prefix even when our capture includes all rows.
        retained_capacity = history_limit - max(1, history_limit // 10)
        if (
            history_size > _EXIT_DIAGNOSTIC_SCROLLBACK_LINES
            or retained_capacity <= _EXIT_DIAGNOSTIC_SCROLLBACK_LINES
        ):
            snapshot = snapshot.partition("\n")[2]
        # A competing failed or empty capture must not erase an earlier exit cause.
        if _strip_ansi(snapshot).strip():
            self._last_exit_snapshot = snapshot

    async def _capture_exit_snapshot(self) -> None:
        """Retain recent output after confirmed exit, before cleanup removes tmux."""
        await self._refresh_exit_status()
        with contextlib.suppress(RuntimeError, OSError):
            self._remember_exit_snapshot(await self._tmux_output(*self._exit_capture_args()))

    def _capture_exit_snapshot_sync(self) -> None:
        """Synchronous exit capture for the threaded lifecycle watcher."""
        self._refresh_exit_status_sync()
        with contextlib.suppress(RuntimeError, OSError):
            self._remember_exit_snapshot(self._tmux_output_sync(*self._exit_capture_args()))

    def _probe_log_extra(
        self,
        event_name: str,
        consecutive_failures: int | None = None,
        **attributes: object,
    ) -> dict[str, object]:
        """Correlate probe failures with lifecycle events without recording pane contents."""
        extra = debug_event(
            event_name,
            session_id=self.lifecycle_trace.session_id,
            terminal_instance_id=self.diagnostic_id,
            terminal_launch_id=self.lifecycle_trace.launch_id,
            terminal_name=self.name,
            terminal_key=self.session_key,
            consecutive_probe_failures=consecutive_failures,
            keep_alive_after_exit=self.keep_alive_after_exit,
            last_capture_age_ms=(
                round((time.monotonic() - self._last_capture_at) * 1000)
                if self._last_capture_at is not None
                else None
            ),
            pane_output_seen=bool(self._last_pane_snapshot),
            terminal_exit_status=self._last_exit_status,
            shutdown_requested=(
                not self.running
                or (self._idle_stop_event is not None and self._idle_stop_event.is_set())
            ),
        )
        cast(dict[str, object], extra["attributes"]).update(attributes)
        return extra

    def _remember_probe_failure(self, command: str, exc: RuntimeError, started_at: float) -> None:
        """Keep only the current failure streak, excluding pane output and argv."""
        os_error = exc.__cause__ if isinstance(exc.__cause__, OSError) else None
        error = exc.detail if isinstance(exc, _TmuxCommandError) else str(os_error or exc)
        error = error.replace(str(self.socket_path), "<tmux-socket>")
        error = error.replace(str(self.private_dir), "<terminal-dir>")
        error = redact_log_text(error)
        self._probe_failures.append(
            {
                "command": command,
                "failed_at_unix_ms": round(time.time() * 1000),
                "elapsed_ms": round((time.monotonic() - started_at) * 1000),
                "returncode": exc.returncode if isinstance(exc, _TmuxCommandError) else None,
                "errno": os_error.errno if os_error is not None else None,
                "error": error[:_PROBE_ERROR_MAX_CHARS],
                "error_truncated": len(error) > _PROBE_ERROR_MAX_CHARS,
            }
        )

    def _log_tmux_unavailable(
        self, consecutive_failures: int, *, exit_callback_present: bool
    ) -> None:
        """Persist the failed probes before exit callbacks remove the private socket.

        This is reached only once ``has-session`` has confirmed the session
        gone, and a managed terminal is one pane on its own private server: the
        inner CLI exiting takes the server with it unless ``remain-on-exit`` is
        set. So "tmux is gone" is ordinary end-of-life as often as it is a
        fault, and this probe cannot tell them apart — the pane's exit status
        died with the server.

        The exit callback can: it reports the exit with that status and whether
        the session was idle, which is the verdict on whether the exit was
        clean. So log at WARNING when a callback is wired to draw that verdict,
        and keep ERROR when there is none and this line is the only report.

        The flag says a callback exists, not that it will publish: the registry
        drops the event for a superseded or already-reaped terminal, and a
        callback that raises is swallowed. Those are teardown edges where the
        exit was expected anyway, so WARNING stays the honest level there.

        :param consecutive_failures: Failed probe streak that declared tmux
            gone, e.g. ``3``.
        :param exit_callback_present: Whether an ``on_exit`` callback is wired
            to classify and publish this exit.
        """
        socket_attributes: dict[str, object] = {}
        for name, path in (("socket", self.socket_path), ("private_dir", self.private_dir)):
            try:
                info = path.stat()
            except OSError as exc:
                socket_attributes[f"{name}_state"] = (
                    "missing" if isinstance(exc, FileNotFoundError) else "stat_failed"
                )
                socket_attributes[f"{name}_stat_errno"] = exc.errno
            else:
                socket_attributes[f"{name}_state"] = (
                    "socket"
                    if stat.S_ISSOCK(info.st_mode)
                    else "directory"
                    if stat.S_ISDIR(info.st_mode)
                    else "other"
                )
                socket_attributes[f"{name}_uid"] = info.st_uid
                socket_attributes[f"{name}_mode"] = oct(stat.S_IMODE(info.st_mode))
        extra = self._probe_log_extra(
            "terminal_unavailable",
            consecutive_failures,
            probe_failures_json=json.dumps(list(self._probe_failures)),
            process_id=os.getpid(),
            effective_uid=os.geteuid() if not IS_WINDOWS else None,
            exit_callback_present=exit_callback_present,
            **socket_attributes,
        )
        # File formatters omit structured extras; keep the same evidence locally.
        log = logger.warning if exit_callback_present else logger.error
        log(
            "tmux unavailable after %d consecutive probes for terminal %s:%s (%s); diagnostics=%s",
            consecutive_failures,
            self.name,
            self.session_key,
            self._tmux_gone_diagnostics(),
            json.dumps(extra["attributes"]),
            extra=extra,
        )

    def _tmux_gone_diagnostics(self) -> str:
        """Summarize why tmux vanished, for the "tmux unavailable" exit log.

        The bare exit message can't tell an expected teardown (user quit, the
        web client just detached, the pane already exited cleanly) from a real
        fault (a crash frame left in the pane, a whole-server death). This
        gathers the signals that do: the last capture-pane and has-session
        stderr, how long since a web client last touched the terminal, any
        recorded pane exit status, and the tail of the last captured pane.

        :returns: A single-line, ``; ``-joined diagnostic summary.
        """
        parts: list[str] = []
        if self._last_capture_probe_error:
            parts.append(f"last capture error: {self._last_capture_probe_error}")
        if self._last_session_probe_error:
            parts.append(f"has-session said: {self._last_session_probe_error}")
        if self._last_exit_status is not None:
            parts.append(f"pane exit status: {self._last_exit_status}")
        last_interaction = self._last_client_interaction_at
        if last_interaction == float("-inf"):
            parts.append("no web client interaction observed")
        else:
            idle_s = time.monotonic() - last_interaction
            parts.append(f"{idle_s:.0f}s since web client interaction")
        # The bottom of the pane is the most telling: a shell prompt or
        # "[Process exited]" reads as clean teardown; a traceback as a fault.
        tail = self.last_pane_text()
        parts.append(f"last pane tail: {tail[-240:]!r}" if tail else "last pane: <none captured>")
        return "; ".join(parts)

    def last_exit_status(self) -> int | None:
        """Return the launched command's exit code, if the pane has died.

        Captured from tmux ``#{pane_dead_status}`` when a dead pane is first
        observed (see :meth:`_capture_pane_state_or_none` /
        :meth:`_pane_is_dead_async`).
        Only meaningful for terminals launched with ``keep_alive_after_exit``
        (``remain-on-exit``); ``None`` otherwise or before exit.
        A configured wrapper's status does not necessarily describe its child.
        """
        return self._last_exit_status

    def last_exit_signal(self) -> str | None:
        """Return tmux's observed signal, without attributing who sent it."""
        return self._last_exit_signal

    def session_killed_by_tmux(self) -> bool:
        """Whether tmux reported this terminal's session, or its whole server, gone.

        With ``keep_alive_after_exit`` an inner-CLI exit leaves a dead pane, so a
        missing session or server means a tmux kill command (or a killed tmux) ended it.
        """
        error = (self._last_session_probe_error or "").lower()
        return self.keep_alive_after_exit and any(
            marker in error for marker in _TMUX_SESSION_KILLED_MARKERS
        )

    def _remember_exit_status(self, fields: str) -> None:
        """Record the exit code from a ``#{pane_dead} #{pane_dead_status}`` row.

        A managed terminal is single-pane by construction (:attr:`tmux_target`
        is always ``"main"``), so ``list-panes`` returns exactly one row and its
        two fields describe that pane: ``pane_dead`` (``1`` once the inner
        process exits) and ``pane_dead_status`` (the wait-status, empty while
        alive). Reading only the first two whitespace tokens is therefore
        unambiguous. Parsed best-effort — a missing or non-numeric status just
        leaves the code unset.
        """
        parts = fields.split()
        if len(parts) >= 2 and parts[0] == "1":
            with contextlib.suppress(ValueError):
                self._last_exit_status = int(parts[1])

    def _exit_status_is_pending(self, fields: str) -> bool:
        """Refresh the code and distinguish unreaped children from signal-only exits."""
        parts = fields.strip().split("|")
        if len(parts) != 3:
            return False
        dead, status, raw_signal = parts
        self._remember_exit_status(f"{dead} {status}")
        if dead == "1" and raw_signal:
            self._last_exit_signal = raw_signal[:64]
            with contextlib.suppress(ValueError, KeyError):
                self._last_exit_signal = (
                    signal.Signals(int(raw_signal)).name
                    if raw_signal.isdigit()
                    else signal.Signals[
                        raw_signal if raw_signal.startswith("SIG") else "SIG" + raw_signal
                    ].name
                )
        return dead == "1" and not status and not raw_signal

    async def _refresh_exit_status(self) -> None:
        """Allow a short grace period for tmux to reap a confirmed-dead pane."""
        if self._last_exit_status is not None:
            return
        # PTY EOF can mark a pane dead before SIGCHLD supplies its wait status.
        deadline = time.monotonic() + _EXIT_STATUS_REFRESH_SECONDS
        reap_requested = False
        while True:
            try:
                fields = await self._tmux_output(
                    "list-panes", "-t", self.tmux_target, "-F", _PANE_EXIT_STATUS_FORMAT
                )
            except (RuntimeError, OSError):
                return
            if not self._exit_status_is_pending(fields):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if not reap_requested:
                reap_requested = True
                # Older tmux builds can lose SIGCHLD while updating utmp.
                # A no-op child asks this private server to reap again.
                with contextlib.suppress(RuntimeError, OSError):
                    await self._tmux_output("run-shell", "-b", ":")
            await asyncio.sleep(min(_EXIT_STATUS_POLL_SECONDS, remaining))

    def _refresh_exit_status_sync(self) -> None:
        """Synchronous wait-status refresh for the threaded exit watcher."""
        if self._last_exit_status is not None:
            return
        deadline = time.monotonic() + _EXIT_STATUS_REFRESH_SECONDS
        reap_requested = False
        while True:
            try:
                fields = self._tmux_output_sync(
                    "list-panes", "-t", self.tmux_target, "-F", _PANE_EXIT_STATUS_FORMAT
                )
            except (RuntimeError, OSError):
                return
            if not self._exit_status_is_pending(fields):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if not reap_requested:
                reap_requested = True
                with contextlib.suppress(RuntimeError, OSError):
                    self._tmux_output_sync("run-shell", "-b", ":")
            time.sleep(min(_EXIT_STATUS_POLL_SECONDS, remaining))

    def _tmux_base_cmd(self, path_env: str | None = None) -> list[str]:
        """
        Build the tmux argv prefix for this instance's private server.

        Managed terminal sessions must not inherit the user's
        ``~/.tmux.conf``. The terminal integration owns the server
        lifecycle and applies the supported options explicitly during
        launch, so user config would make identical agent specs behave
        differently across machines.

        :param path_env: ``PATH`` the tmux binary must resolve against. ``None``
            means the runner's own ``PATH``, which the cached resolver tracks.
            Launch passes the terminal's effective ``PATH`` because its
            subprocess runs with that environment; empty means bare ``tmux``.
        :returns: Base argv for subprocess calls, e.g.
            ``["tmux", "-S", "/tmp/.../tmux.sock", "-f", "/dev/null"]``.
        """
        if path_env is None:
            executable = _tmux_executable()
        else:
            # An empty launch PATH must stay bare so the spawn fails like it
            # would without the cache, instead of finding the runner's tmux.
            executable = _tmux_executable_for_path(path_env) if path_env else "tmux"
        return [executable, "-S", str(self.socket_path), "-f", _TMUX_CONFIG_PATH]

    async def set_conversation_link(self, conversation_link: str | None) -> None:
        """
        Update the link shown in this terminal's tmux status bar.

        :param conversation_link: Conversation URL to show, e.g.
            ``"/c/conv_abc123"``, or ``None`` to clear the status
            value.
        :returns: None.
        :raises RuntimeError: If the running tmux server rejects the
            option update.
        """
        self.conversation_link = conversation_link
        if not self.running:
            return
        await self._tmux(
            "set-option",
            "-g",
            _TMUX_CONVERSATION_LINK_OPTION,
            conversation_link or "",
        )

    async def launch(self, *, cwd: Path | None = None) -> None:
        """Start the tmux session."""
        if not self._launch_lock.acquire(blocking=False):
            raise RuntimeError("terminal launch is already in progress")
        try:
            try:
                await self._launch_impl(cwd=cwd)
            except BaseException:
                cleanup_task = asyncio.create_task(asyncio.to_thread(self._stop_network_brokers))
                try:
                    with contextlib.suppress(BaseException):
                        await await_cleanup_task(cleanup_task)
                finally:
                    with contextlib.suppress(OSError):
                        self._release_exec_launcher()
                raise
        finally:
            self._launch_lock.release()

    async def _create_exec_launcher(
        self, cli_path: str, policy: SandboxPolicy, *, cwd: str | None = None
    ) -> str:
        if cwd is None:
            build_task = asyncio.create_task(
                asyncio.to_thread(create_exec_launcher, cli_path, policy)
            )
        else:
            build_task = asyncio.create_task(
                asyncio.to_thread(create_exec_launcher, cli_path, policy, cwd=cwd)
            )
        try:
            launcher_path = await asyncio.shield(build_task)
        except BaseException:
            with contextlib.suppress(BaseException):
                await await_cleanup_task(build_task)
            if build_task.done() and not build_task.cancelled() and build_task.exception() is None:
                self._exec_launcher_path = Path(build_task.result())
                with contextlib.suppress(OSError):
                    self._release_exec_launcher()
            raise
        self._exec_launcher_path = Path(launcher_path)
        return launcher_path

    def _release_exec_launcher(self) -> None:
        """Remove this launch's startup files: the exec launcher and any launch script."""
        launcher_path = self._exec_launcher_path
        if launcher_path is not None:
            launcher_path.unlink(missing_ok=True)
            self._exec_launcher_path = None
        cleanup_private_tmpdir(self._launch_command_tmpdir)
        self._launch_command_tmpdir = None

    def _bootstrap_optional_brokers(
        self, sandbox: SandboxPolicy, env: dict[str, str]
    ) -> SandboxPolicy:
        if sandbox.git_ssh:
            sandbox = self._bootstrap_git_ssh(sandbox, env)
        if sandbox.tcp_egress:
            sandbox = self._bootstrap_tcp_egress(sandbox, env)
        return sandbox

    async def _launch_impl(self, *, cwd: Path | None = None) -> None:
        from omnigent.terminals import program_status

        if self.running:
            return
        self._release_exec_launcher()
        self._last_exit_snapshot = None
        self._last_exit_status = None
        self._last_exit_signal = None
        effective_cwd = str(cwd or self.private_dir)
        self.launch_cwd = effective_cwd

        try:
            launch_environment = self.lifecycle_trace.launch_environment(self.diagnostic_id)
        except Exception as exc:  # noqa: BLE001 - diagnostics cannot prevent launch.
            logger.debug("Terminal lifecycle correlation unavailable (%s)", type(exc).__name__)
            launch_environment = {}
        env = terminal_pane_environment(
            inherit_env=self.inherit_env,
            env=self.env,
            env_unset=self.env_unset,
            launch_environment=launch_environment,
            sandbox_policy=self.sandbox_policy,
        )
        if self._clipboard_bridge is not None:
            self._clipboard_bridge.prepare_environment(env)

        # Build the command to run inside tmux. If a sandbox policy
        # is configured, wrap the command in the sandbox launcher so
        # the process tree runs under bwrap / seatbelt —
        # the launcher's ``run_launcher`` re-execs itself under the
        # spawn-time wrap for ``linux_bwrap`` / ``darwin_seatbelt``
        # before activating the in-process pieces (relay daemon,
        # seccomp filter).
        #
        # When the sandbox carries ``egress_rules``, we also start
        # a parent-side MITM proxy here and bake its socket path /
        # relay port / CA bundle into the policy + env BEFORE
        # encoding the launcher. The launcher (post-wrap) reads
        # them off the encoded policy and starts the in-namespace
        # relay daemon during ``activate_sandbox``; the shell
        # spawned beyond the launcher inherits HTTP_PROXY / CA
        # env vars so its outbound traffic is filtered.
        host_cwd = effective_cwd
        sandbox_for_launcher: SandboxPolicy | None = self.sandbox_policy
        if sandbox_for_launcher is not None and sandbox_for_launcher.active:
            env = strip_desktop_session_env(env)
            if self.egress_rules or self.model_access is not None:
                bootstrap_task = asyncio.create_task(
                    asyncio.to_thread(self._bootstrap_egress_proxy, sandbox_for_launcher, env)
                )
                try:
                    sandbox_for_launcher = await asyncio.shield(bootstrap_task)
                except BaseException:
                    # Launch cleanup must wait until the proxy has finished starting.
                    with contextlib.suppress(BaseException):
                        await await_cleanup_task(bootstrap_task)
                    raise
            if sandbox_for_launcher.git_ssh or sandbox_for_launcher.tcp_egress:
                broker_task = asyncio.create_task(
                    asyncio.to_thread(self._bootstrap_optional_brokers, sandbox_for_launcher, env)
                )
                try:
                    sandbox_for_launcher = await asyncio.shield(broker_task)
                except BaseException:
                    with contextlib.suppress(BaseException):
                        await await_cleanup_task(broker_task)
                    raise
            cli_path = shutil.which(self.command) or self.command
            if sandbox_for_launcher.copy_on_write_namespace:
                host_cwd = "/"
            launcher_path = await self._create_exec_launcher(
                cli_path, sandbox_for_launcher, cwd=effective_cwd
            )
            inner_cmd = [launcher_path, *self.args]
        else:
            inner_cmd = [self.command, *self.args]
        if self.program_status_app is not None:
            status_path = self.private_dir / "program-status.json"
            status_path.unlink(missing_ok=True)
            self.program_status = program_status.ProgramStatusReader(status_path)
            inner_cmd = [
                sys.executable,
                str(Path(program_status.__file__)),
                "--state-file",
                str(status_path),
                "--app",
                self.program_status_app,
                "--",
                *inner_cmd,
            ]
        inner_str = shlex.join(inner_cmd)
        # Encoded as subprocess arguments are, so undecodable filename bytes
        # (surrogate escapes) survive both the size check and the script.
        if len(os.fsencode(inner_str)) > _TMUX_INLINE_COMMAND_BYTES:
            # Not under private_dir, which sandboxed pane processes can write, so
            # nothing in the sandbox can alter the script before tmux runs it.
            self._launch_command_tmpdir = create_private_tmpdir()
            descriptor, script_path = tempfile.mkstemp(
                prefix="launch-", suffix=".sh", dir=self._launch_command_tmpdir
            )
            with os.fdopen(descriptor, "wb") as script:
                script.write(os.fsencode(f"exec {inner_str}\n"))
            inner_str = shlex.join(["/bin/sh", script_path])
        if self.tmux_start_on_attach:
            inner_str = f"tmux wait-for {_TMUX_START_ON_ATTACH_CHANNEL}; exec {inner_str}"

        option_commands = [
            *_tmux_managed_option_commands(
                self.scrollback,
                allow_passthrough=self.tmux_allow_passthrough,
                keep_alive_after_exit=self.keep_alive_after_exit,
            ),
            [
                "set-option",
                "-g",
                _TMUX_CONVERSATION_LINK_OPTION,
                self.conversation_link or _TMUX_EMPTY_OPTION_VALUE,
            ],
            # A trailing ``;`` would end the tmux command, so it is escaped.
            [
                "set-option",
                "-g",
                _TMUX_START_DIR_OPTION,
                f"{host_cwd[:-1]}\\;" if host_cwd.endswith(";") else host_cwd,
            ],
        ]
        if self.tmux_start_on_attach:
            option_commands.append(
                [
                    "set-hook",
                    "-g",
                    "client-attached",
                    f"wait-for -S {_TMUX_START_ON_ATTACH_CHANNEL}",
                ]
            )
        # ``pane-died`` is a window-scope hook that fires when remain-on-exit
        # keeps the pane alive after the inner process exits. We need to set
        # it AFTER new-session (not before) because window scope requires an
        # existing window, and global scope (-g) does not fire for pane-died.
        pane_died_hook: list[list[str]] = (
            [["set-hook", "-w", "pane-died", "detach-client -a"]]
            if self.keep_alive_after_exit
            else []
        )
        cmd = [
            *self._tmux_base_cmd(path_env=env.get("PATH", "")),
            *_tmux_command_sequence(
                [
                    *option_commands,
                    [
                        "new-session",
                        "-d",
                        "-s",
                        self.tmux_target,
                        # Deliberately small: first attach GROWS (lossless).
                        # The old 200x50 meant first attach SHRANK, and ink's
                        # cursor-up repaint (counted in unwrapped rows)
                        # stitched frames into rewrapped debris — garbled text.
                        "-x",
                        "80",
                        "-y",
                        "24",
                        "-c",
                        f"#{{{_TMUX_START_DIR_OPTION}}}",
                        inner_str,
                    ],
                    *pane_died_hook,
                ]
            ),
        ]

        try:
            if self._clipboard_bridge is not None:
                try:
                    self._clipboard_bridge.start()
                except RuntimeError as exc:
                    if str(exc) != "can't start new thread":
                        raise
                    logger.warning(
                        "Continuing terminal launch without clipboard copying: "
                        "worker thread creation was refused.",
                        extra=debug_event(
                            "terminal_clipboard_unavailable",
                            session_id=self.lifecycle_trace.session_id,
                            terminal_instance_id=self.diagnostic_id,
                            terminal_launch_id=self.lifecycle_trace.launch_id,
                            terminal_name=self.name,
                            terminal_key=self.session_key,
                            clipboard_available=False,
                            reason="thread_start_refused",
                            exception_type=type(exc).__name__,
                        ),
                    )
            tmux_started_at = time.monotonic()
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout, stderr = await proc.communicate()
            self.tmux_exec_ms = round((time.monotonic() - tmux_started_at) * 1000)
            if proc.returncode != 0:
                # tmux can report launch failures on either stream.
                reason = "; ".join(
                    stream.decode(errors="replace").strip()
                    for stream in (stderr, stdout)
                    if stream.strip()
                )
                raise RuntimeError(
                    f"tmux launch failed (rc={proc.returncode}): "
                    f"{reason or '<tmux produced no output>'}"
                )
        except BaseException:
            if self._clipboard_bridge is not None:
                await asyncio.to_thread(self._clipboard_bridge.close)
            raise

        self.running = True
        self.launch_cwd = effective_cwd

    async def send(
        self,
        text: str | None = None,
        *,
        keys: str = "Enter",
    ) -> TerminalResult:
        """Send keystrokes to the terminal.

        An error may follow partial delivery. Inspect the terminal before
        retrying; replaying the request can duplicate text or key presses.

        Args:
            text: Literal text to type.  Sent via ``tmux send-keys -l`` so
                special characters are not interpreted.  Long text is split
                across multiple invocations of
                :data:`_SEND_KEYS_LITERAL_CHARS_PER_CALL` characters each —
                a single invocation over ~16KB exceeds tmux's per-command
                cap and fails with "command too long".
            keys: Tmux key names to press after the text, space-separated.
                Defaults to ``"Enter"``.  Set to ``""`` to type text without
                pressing any key after.  Examples: ``"Enter"``, ``"Tab"``,
                ``"C-c"``, ``"Escape"``, ``"C-d"``, ``"Up"``.
        """
        if not self.running:
            return {"error": "Terminal is not running"}

        # The pane is about to repaint, so pull a quiesced watcher back to its
        # base interval before the output arrives rather than after.
        self.wake_idle_watcher()
        try:
            if text:
                for start in range(0, len(text), _SEND_KEYS_LITERAL_CHARS_PER_CALL):
                    await self._tmux(
                        "send-keys",
                        "-l",
                        "-t",
                        self.tmux_target,
                        "--",
                        _tmux_literal_arg(text[start : start + _SEND_KEYS_LITERAL_CHARS_PER_CALL]),
                    )

            if keys:
                if text:
                    await asyncio.sleep(0.05)
                for key in keys.split():
                    await self._tmux(
                        "send-keys", "-t", self.tmux_target, "--", _tmux_literal_arg(key)
                    )
        except (_TmuxProcessStartError, _TmuxCommandFailedError) as exc:
            return {"error": str(exc)}
        except RuntimeError:
            self.running = False
            return {
                "error": (
                    f"Terminal {self.name}:{self.session_key} is no longer "
                    "running (tmux server exited)"
                )
            }

        return {"status": "sent"}

    async def read(self, scrollback: int = 0, *, join_wrapped: bool = False) -> TerminalResult:
        """Capture the terminal screen.

        :param scrollback: Scrollback lines to include above the visible pane.
        :param join_wrapped: Join lines the pane wrapped at its width back into
            one line (``capture-pane -J``), so a long token such as a sign-in
            address printed into an 80-column pane reads back whole.
        """
        if not self.running:
            return {"error": "Terminal is not running"}

        args = ["capture-pane", "-t", self.tmux_target, "-p"]
        if join_wrapped:
            args.append("-J")
        if scrollback > 0:
            args.extend(["-S", f"-{scrollback}"])

        try:
            result = await self._tmux_output(*args)
        except (_TmuxProcessStartError, _TmuxCommandFailedError) as exc:
            return {"error": str(exc)}
        except RuntimeError:
            self.running = False
            return {
                "error": (
                    f"Terminal {self.name}:{self.session_key} is no longer "
                    "running (tmux server exited)"
                )
            }

        self._remember_pane_snapshot(result)
        return {
            "terminal": f"{self.name}:{self.session_key}",
            "screen": _strip_ansi(result),
            "scrollback_lines": scrollback,
        }

    def _bootstrap_egress_proxy(
        self,
        sandbox: SandboxPolicy,
        env: dict[str, str],
    ) -> SandboxPolicy:
        """Start the parent-side L7 egress proxy for this terminal.

        Wires the proxy lifecycle into the terminal so close()
        tears it down. Mutates ``env`` to inject ``HTTP_PROXY`` /
        ``HTTPS_PROXY`` / CA env vars and returns an updated
        :class:`SandboxPolicy` whose ``egress_relay_port`` /
        ``egress_socket_path`` are populated for the launcher.
        The caller must use the returned policy for
        ``create_exec_launcher`` (and ideally ``wrap_launcher_argv``
        too); the old policy lacks the relay handshake info.

        Idempotent against repeated calls: every call creates a
        new proxy and replaces ``self._egress_handle`` /
        ``self._egress_tmpdir``. ``close()`` is the only sanctioned
        teardown.

        :param sandbox: Active sandbox policy (caller has verified
            ``sandbox.active``).
        :param env: Mutable env dict that will be passed to the
            tmux subprocess.
        :returns: Updated policy with relay info baked in and the
            scratch tmpdir added to ``write_roots`` so bwrap
            bind-mounts it inside the namespace.
        """
        assert self.egress_rules or self.model_access is not None
        self._egress_tmpdir = create_private_tmpdir()
        launch_cwd = Path(self.launch_cwd or os.getcwd())
        if self.model_access is not None:
            sandbox = self.model_access.protect_sources(sandbox, launch_cwd)
            home = self._egress_tmpdir / "home"
            (home / ".claude").mkdir(parents=True)
            self.model_access.worker_environment(env, home)
        credential_runtime = None
        if sandbox.credential_proxy is not None:
            credential_parent_env = _build_credential_proxy_parent_env(
                helper_env=env,
                parent_env=os.environ,
                spec=sandbox.credential_proxy,
            )
            credential_runtime = prepare_credential_proxy_runtime(
                sandbox.credential_proxy,
                parent_env=credential_parent_env,
                sandbox=sandbox,
                cwd=launch_cwd,
            )
            env.update(credential_runtime.helper_env_updates)
            source_env_names = {
                entry.source.env
                for entry in sandbox.credential_proxy.entries
                if entry.source.kind == "env" and entry.source.env
            } - credential_runtime.helper_env_updates.keys()
            for name in source_env_names:
                env.pop(name, None)
            _write_credential_proxy_files(
                env, credential_runtime.sandbox_files, self._egress_tmpdir
            )
        # Add the scratch tmpdir to write_roots BEFORE encoding the
        # policy into the launcher. Without this, bwrap won't bind
        # the tmpdir into the namespace and the CA bundle /
        # egress socket the launcher needs at activate time would
        # be invisible.
        sandbox = with_additional_write_roots(sandbox, [self._egress_tmpdir])
        rewrites = credential_runtime.rewrites if credential_runtime is not None else None
        mtls_identities = (
            credential_runtime.mtls_identities if credential_runtime is not None else None
        )
        require_auth = bool(rewrites or mtls_identities)
        self._egress_handle = start_egress_proxy(
            rules=self.egress_rules or [],
            tmpdir=self._egress_tmpdir,
            allow_private_destinations=self.egress_allow_private_destinations,
            # Credential rewrites and mTLS identities require proxy auth. Because tmux
            # closes inherited FDs before exec, the token is placed in the pane spawn
            # env (visible to same-UID ps -E); credential-free terminals stay tokenless.
            require_auth=require_auth,
            credential_rewrites=rewrites,
            mtls_identities=mtls_identities,
            model_access=self.model_access,
            request_body_transform=gateway_body_transform(self.model_access.base_url)
            if self.model_access is not None
            else None,
        )
        apply_egress_env(
            env,
            relay_port=self._egress_handle.relay_port,
            ca_bundle_path=self._egress_handle.ca_bundle_path,
            auth_token=self._egress_handle.auth_token if require_auth else None,
        )
        return replace(
            sandbox,
            allow_network=False,
            egress_relay_port=self._egress_handle.relay_port,
            egress_socket_path=str(self._egress_handle.socket_path),
        )

    def _bootstrap_git_ssh(self, sandbox: SandboxPolicy, env: dict[str, str]) -> SandboxPolicy:
        """Expose a per-terminal Git broker socket inside the sandbox."""
        bindings = sandbox.git_ssh
        assert bindings is not None
        self._git_ssh_tmpdir = create_private_tmpdir()
        try:
            sandbox = with_additional_write_roots(sandbox, [self._git_ssh_tmpdir])
            self._git_ssh_broker = start_git_ssh_broker(bindings, self._git_ssh_tmpdir)
        except Exception:
            self._stop_git_ssh()
            raise
        apply_git_ssh_env(env, self._git_ssh_broker)
        return replace(sandbox, git_ssh_socket_path=str(self._git_ssh_broker.socket_path))

    def _stop_git_ssh(self) -> None:
        if self._git_ssh_broker is not None:
            try:
                self._git_ssh_broker.stop()
            except Exception:
                logger.exception(
                    "Git SSH broker stop failed for terminal %s:%s", self.name, self.session_key
                )
            self._git_ssh_broker = None
        if self._git_ssh_tmpdir is not None:
            cleanup_private_tmpdir(self._git_ssh_tmpdir)
            self._git_ssh_tmpdir = None

    def _bootstrap_tcp_egress(self, sandbox: SandboxPolicy, env: dict[str, str]) -> SandboxPolicy:
        routes = sandbox.tcp_egress
        assert routes is not None
        self._tcp_egress_tmpdir = create_private_tmpdir()
        sandbox = with_additional_write_roots(sandbox, [self._tcp_egress_tmpdir])
        self._tcp_egress_broker = start_tcp_egress_broker(routes, self._tcp_egress_tmpdir)
        apply_tcp_egress_env(env, self._tcp_egress_broker)
        return attach_tcp_egress_to_policy(sandbox, self._tcp_egress_broker)

    def _stop_tcp_egress(self) -> None:
        if self._tcp_egress_broker is not None:
            try:
                self._tcp_egress_broker.stop()
            except Exception:
                logger.exception(
                    "TCP egress broker stop failed for terminal %s:%s", self.name, self.session_key
                )
            self._tcp_egress_broker = None
        if self._tcp_egress_tmpdir is not None:
            cleanup_private_tmpdir(self._tcp_egress_tmpdir)
            self._tcp_egress_tmpdir = None

    def _stop_network_brokers(self) -> None:
        if self._egress_handle is not None:
            try:
                self._egress_handle.stop()
            except Exception:
                logger.exception(
                    "egress proxy stop failed for terminal %s:%s", self.name, self.session_key
                )
            self._egress_handle = None
        if self._egress_tmpdir is not None:
            cleanup_private_tmpdir(self._egress_tmpdir)
            self._egress_tmpdir = None
        self._stop_git_ssh()
        self._stop_tcp_egress()

    async def close(self) -> None:
        """Kill the tmux session and clean up."""
        try:
            if self.lifecycle_trace.note_cleanup():
                logger.info(
                    "Terminal cleanup started",
                    extra=debug_event(
                        "terminal_cleanup_started",
                        session_id=self.lifecycle_trace.session_id,
                        terminal_instance_id=self.diagnostic_id,
                        terminal_name=self.name,
                        terminal_key=self.session_key,
                        **self.lifecycle_trace.log_attributes(),
                    ),
                )
        except Exception as exc:  # noqa: BLE001 - diagnostics cannot prevent cleanup.
            logger.debug("Terminal cleanup telemetry failed (%s)", type(exc).__name__)
        try:
            # Cancel both idle-watcher variants first so they don't race
            # the socket teardown. Order doesn't matter — they're
            # independent.
            await self._stop_idle_watcher()
            self._stop_idle_watcher_thread()

            # The watcher and is_alive() both set ``running=False`` when they
            # observe a failure. A private socket can still belong to a live tmux
            # server (or a remain-on-exit pane), so cleanup must not trust that
            # advisory flag before issuing kill-server.
            if self.running or self.socket_path.exists():
                with contextlib.suppress(RuntimeError):
                    await self._tmux("kill-server")
            self.running = False

            if self._clipboard_bridge is not None:
                await asyncio.to_thread(self._clipboard_bridge.close)

        finally:
            if self._resource_cleanup_task is None or self._resource_cleanup_task.done():
                self._resource_cleanup_task = asyncio.create_task(
                    asyncio.to_thread(self._close_resources)
                )
            await asyncio.shield(self._resource_cleanup_task)

    def staging_area(self) -> StagingArea:
        """Where files sent to this terminal are staged; see :func:`staging_area_for`.

        :raises StagingRefused: When this terminal can't take staged files.
        """
        from omnigent.process_logging import data_dir
        from omnigent.terminals.file_staging import staging_area_for

        policy = self.sandbox_policy
        sandboxed = policy is not None and policy.active
        return staging_area_for(
            key=self.private_dir.name,
            sandboxed=sandboxed,
            write_roots=list(policy.write_roots) if policy is not None and sandboxed else [],
            copy_on_write_roots=policy.copy_on_write_roots if policy is not None else None,
            workspace=Path(self.launch_cwd) if self.launch_cwd else None,
            private_dir=self.private_dir,
            data_dir=data_dir(),
        )

    def _remove_staged_files(self) -> None:
        """Remove files staged for this terminal, wherever they were staged; never raises."""
        try:
            from omnigent.process_logging import data_dir
            from omnigent.terminals.file_staging import (
                StagingArea,
                staging_supported,
                terminal_file_staging,
            )

            if not staging_supported():
                return
            staging = terminal_file_staging()
            areas = {StagingArea(anchor=data_dir(), key=self.private_dir.name)}
            with contextlib.suppress(Exception):
                areas.add(self.staging_area())
            for area in areas:
                staging.remove(area)
        except Exception as exc:  # noqa: BLE001 - cleanup must not fail the close
            # The error's type only: its text may name a staged file.
            logger.warning("Could not remove a terminal's staged files: %s", type(exc).__name__)

    def _close_resources(self) -> None:
        """Finish revocation and file cleanup even if the async owner times out."""
        try:
            self._stop_network_brokers()
        finally:
            try:
                try:
                    self._release_exec_launcher()
                finally:
                    if self.os_env is not None:
                        self.os_env.close()
            finally:
                self._remove_staged_files()
                if self.private_dir.exists():
                    shutil.rmtree(self.private_dir, ignore_errors=True)

    def start_idle_watcher(
        self,
        on_idle: Callable[[], Awaitable[None] | None],
        *,
        on_exit: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        """Start a background task that fires ``on_idle`` each time the pane
        becomes quiet (no change for ``_IDLE_THRESHOLD_SECONDS``).

        Edge-triggered: the callback fires once per idle transition.  It will
        fire again only after new output changes the pane and then stops again.
        The watcher is cancelled by ``close()``.
        """
        if not self.running:
            raise RuntimeError("Cannot start idle watcher before launch")
        if self._idle_task is not None and not self._idle_task.done():
            return
        self._idle_task = asyncio.create_task(self._idle_watch_loop(on_idle, on_exit=on_exit))

    async def _stop_idle_watcher(self) -> None:
        task = self._idle_task
        if task is None:
            return
        self._idle_task = None
        if task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _idle_watch_loop(
        self,
        on_idle: Callable[[], Awaitable[None] | None],
        *,
        on_exit: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        """
        Asyncio polling loop driving an :class:`_IdleDetector`.

        :param on_idle: Edge-triggered callback. May be sync or
            async; awaited if it returns a coroutine. Exceptions
            inside the callback log + stop the watcher.
        """
        detector = _IdleDetector()

        async def _fire(callback: Callable[[], Awaitable[None] | None], kind: str) -> bool:
            """Invoke a callback. Returns False if it raised and the watcher should exit."""
            try:
                result = callback()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:
                logger.exception(
                    "%s-notification callback failed for terminal %s:%s",
                    kind,
                    self.name,
                    self.session_key,
                )
                return False
            return True

        consecutive_capture_failures = 0
        self._probe_failures.clear()
        while True:
            await asyncio.sleep(_IDLE_POLL_INTERVAL_SECONDS)
            if not self.running:
                if on_exit is not None:
                    await _fire(on_exit, "exit")
                return
            started_at = time.monotonic()
            try:
                snapshot = await self._tmux_output(
                    "capture-pane",
                    "-t",
                    self.tmux_target,
                    "-p",
                    "-e",
                )
            except _TmuxProcessStartError as exc:
                logger.warning(
                    "tmux capture-pane probe could not start for terminal %s:%s; "
                    "liveness remains unknown: %s",
                    self.name,
                    self.session_key,
                    exc,
                )
                consecutive_capture_failures = 0
                self._probe_failures.clear()
                await asyncio.sleep(_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS)
                continue
            except RuntimeError as exc:
                self._remember_probe_failure("capture-pane", exc, started_at)
                self._last_capture_probe_error = str(exc)
                logger.warning(
                    "tmux capture-pane probe failed for terminal %s:%s: %s",
                    self.name,
                    self.session_key,
                    exc,
                    extra=self._probe_log_extra("terminal_probe_failed"),
                )
                session_exists = await self._tmux_session_exists_async()
                if session_exists is not False:
                    consecutive_capture_failures = 0
                    self._probe_failures.clear()
                    if session_exists is None:
                        await asyncio.sleep(_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS)
                    continue
                consecutive_capture_failures += 1
                if consecutive_capture_failures < _IDLE_EXIT_FAILURE_THRESHOLD:
                    continue
                self._log_tmux_unavailable(
                    consecutive_capture_failures, exit_callback_present=on_exit is not None
                )
                self.running = False
                if on_exit is not None:
                    await _fire(on_exit, "exit")
                return

            consecutive_capture_failures = 0
            self._probe_failures.clear()
            self._remember_pane_snapshot(snapshot)
            pane_dead = await self._pane_is_dead_async()
            if pane_dead is None:
                await asyncio.sleep(_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS)
                continue
            if pane_dead:
                await self._capture_exit_snapshot()
                # Retained dead panes must release attached clients and report
                # exit rather than appearing to be idle agents.
                if self.keep_alive_after_exit:
                    with contextlib.suppress(Exception):
                        await self._tmux_output("detach-client", "-s", self.tmux_target)
                self.running = False
                if on_exit is not None:
                    await _fire(on_exit, "exit")
                return
            if detector.tick(snapshot) and not await _fire(on_idle, "idle"):
                return

    def start_idle_watcher_thread(
        self,
        on_idle: Callable[[], None] | None = None,
        *,
        on_activity: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
        on_tick: Callable[[], None] | None = None,
        idle_poll_backoff_allowed: Callable[[], bool] | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
        replace: bool = False,
    ) -> None:
        """
        Start a daemon thread driving idle/activity edges from the pane.

        Thread-based sibling of :meth:`start_idle_watcher` for callers
        without a long-lived event loop. The Omnigent ``sys_terminal_launch``
        path runs ``SysTerminalLaunchTool.invoke`` on a worker thread
        and drives :meth:`launch` via ``asyncio.run`` per call — that
        loop exits the moment ``launch`` returns, so an asyncio task
        started inside it dies. A daemon thread polling tmux via
        ``subprocess.run`` survives across launch / send / read tool
        calls and stops on :meth:`close` (or when the host process
        exits, since it's a daemon).

        Edge-triggered: ``on_idle`` fires once per idle transition (re-
        arms only after new output mutates the pane); ``on_activity``
        fires on every poll tick where the pane content changed — so at
        most once per *poll_interval_s*, which for the fast claude-native
        watcher (200ms) is up to ~5/sec while a pane redraws continuously.
        ``on_exit`` fires once when the tmux session disappears unexpectedly.
        Any further rate-limiting of activity (e.g. the runner's
        one-pulse-per-second ``session.terminal.activity`` throttle) is
        the caller's responsibility, not this watcher's. At least one
        callback should be provided; passing several is fine.

        :param on_idle: Optional sync callback invoked once per idle
            edge, or ``None`` to skip idle detection. Must not block the
            polling thread for long — invoked synchronously between
            snapshots.
        :param on_activity: Optional sync callback invoked on each tick
            the pane changed (the runner-determined "PTY had output"
            signal). Same non-blocking contract as *on_idle*.
        :param on_exit: Optional sync callback invoked when the watcher
            observes that tmux has disappeared. Same non-blocking contract
            as *on_idle*.
        :param on_tick: Optional sync callback invoked once per poll tick
            (after the exit check, before the pane diff), regardless of
            whether the pane changed. Lets a caller drive an out-of-band
            status source — e.g. the claude-native watcher reading Claude's
            ``sessions/<pid>.json`` — on the same cadence without a second
            thread. Same non-blocking contract as *on_idle*.
        :param idle_poll_backoff_allowed: Optional predicate consulted before
            growing the poll interval while the pane is quiet; returning
            ``False`` pins the base cadence (e.g. the claude-native status file
            still reports a non-idle status). ``None`` always allows backoff.
        :param idle_threshold_s: Per-watcher diff-track idle threshold in
            seconds passed to :class:`_IdleDetector`, e.g. ``1.0`` for the
            claude-native status watcher. ``None`` uses the module
            default :data:`_IDLE_THRESHOLD_SECONDS`.
        :param poll_interval_s: Per-watcher poll interval in seconds, e.g.
            ``0.2`` for the claude-native status watcher (snappier
            running/idle transitions). ``None`` uses the module default
            :data:`_IDLE_POLL_INTERVAL_SECONDS`.
        :param replace: When ``True``, replace any existing threaded watcher
            so callbacks can be rebound after terminal ownership transfer.
        :raises RuntimeError: When the instance is not currently
            running (caller forgot to ``await launch`` first).
        """
        if not self.running:
            raise RuntimeError("Cannot start idle watcher before launch")
        if on_idle is None and on_activity is None and on_exit is None and on_tick is None:
            raise ValueError(
                "start_idle_watcher_thread requires at least one of "
                "on_idle / on_activity / on_exit / on_tick — a watcher with none "
                "would poll tmux forever with no effect."
            )
        if self._idle_thread is not None and self._idle_thread.is_alive():
            if not replace:
                return
            self._stop_idle_watcher_thread()
        stop_event = threading.Event()
        # A fresh signal per watcher, so a wake raised while none was running
        # cannot hand this one a grace window it never asked for.
        wake_signal = _WakeSignal()
        self._idle_stop_event = stop_event
        self._idle_wake_signal = wake_signal
        self._idle_thread = threading.Thread(
            target=self._idle_watch_loop_threaded,
            args=(stop_event, wake_signal),
            kwargs={
                "on_idle": on_idle,
                "on_activity": on_activity,
                "on_exit": on_exit,
                "on_tick": on_tick,
                "idle_poll_backoff_allowed": idle_poll_backoff_allowed,
                "idle_threshold_s": idle_threshold_s,
                "poll_interval_s": poll_interval_s,
            },
            name=f"terminal-idle-{self.name}-{self.session_key}",
            daemon=True,
        )
        self._idle_thread.start()

    def _idle_watch_loop_threaded(
        self,
        stop_event: threading.Event,
        wake_signal: _WakeSignal | None = None,
        *,
        on_idle: Callable[[], None] | None = None,
        on_activity: Callable[[], None] | None = None,
        on_exit: Callable[[], None] | None = None,
        on_tick: Callable[[], None] | None = None,
        idle_poll_backoff_allowed: Callable[[], bool] | None = None,
        idle_threshold_s: float | None = None,
        poll_interval_s: float | None = None,
    ) -> None:
        """
        Sync polling loop driving an :class:`_IdleDetector`.

        Runs on the daemon thread spawned by
        :meth:`start_idle_watcher_thread`. Stops cleanly when
        ``stop_event`` is set. A liveness probe may mark the pane stopped
        before this watcher polls; it must still report that exit.
        A failed pane probe is confirmed with ``has-session`` and must
        repeat before the watcher reports exit.

        Each tick folds the dead-pane check and the pane capture into one
        tmux invocation (:meth:`_capture_pane_state_or_none`). Once a pane
        has been quiet for :data:`_IDLE_POLL_BACKOFF_AFTER_SECONDS` the poll
        interval grows geometrically toward
        :data:`_IDLE_POLL_MAX_INTERVAL_SECONDS`, so an idle terminal stops
        fork+exec'ing tmux every tick; a pane change or a *wake_signal*
        resets it to the base cadence.

        :param stop_event: Event the close path sets to signal
            shutdown. Its wait doubles as the base poll-interval sleep so
            the join window is bounded by the base interval, not the full
            backed-off sleep.
        :param wake_signal: Cross-thread wake that returns a backed-off
            watcher to its base interval; ``None`` disables waking.
        :param on_idle: Optional idle-edge callback (see
            :meth:`start_idle_watcher_thread`); skipped when ``None``.
        :param on_activity: Optional pane-changed callback; fired each
            tick the pane content changed. Skipped when ``None``.
        :param on_exit: Optional callback fired when tmux disappears.
            Skipped when ``None``.
        :param on_tick: Optional per-tick callback fired every poll after
            the exit check (see :meth:`start_idle_watcher_thread`); skipped
            when ``None``.
        :param idle_poll_backoff_allowed: Optional predicate consulted
            before growing the interval while the pane is quiet; ``False``
            pins the base cadence. ``None`` always allows backoff.
        :param idle_threshold_s: Per-watcher diff-track idle threshold in
            seconds forwarded to :class:`_IdleDetector`, e.g. ``1.0``.
            ``None`` uses the module default.
        :param poll_interval_s: Base seconds between polls, e.g. ``0.2`` for
            the claude-native status watcher. ``None`` uses the module default
            :data:`_IDLE_POLL_INTERVAL_SECONDS`.
        """
        detector = _IdleDetector(idle_threshold_s=idle_threshold_s)
        base_interval = (
            poll_interval_s if poll_interval_s is not None else _IDLE_POLL_INTERVAL_SECONDS
        )
        backoff_enabled = _idle_poll_backoff_enabled()
        interval = base_interval
        consecutive_capture_failures = 0
        # An output-expecting wake holds the base cadence until output lands or
        # this monotonic deadline passes, so a turn's setup lull does not
        # immediately re-grow the interval.
        hold_base_until = 0.0
        self._probe_failures.clear()
        self._screen_watch_started_at = time.monotonic()
        while True:
            should_stop, woken, expects_output = self._wait_next_idle_tick(
                stop_event, wake_signal, interval, base_interval
            )
            if should_stop:
                return
            if woken and expects_output:
                hold_base_until = time.monotonic() + _IDLE_POLL_WAKE_GRACE_SECONDS
            if not self.running:
                if on_exit is not None:
                    self._fire_watch_callback(on_exit, "exit")
                return
            try:
                capture = self._capture_pane_state_or_none()
            except _TmuxProcessStartError as exc:
                logger.warning(
                    "tmux pane probe could not start for terminal %s:%s; "
                    "liveness remains unknown: %s",
                    self.name,
                    self.session_key,
                    exc,
                )
                interval = base_interval
                consecutive_capture_failures = 0
                self._probe_failures.clear()
                if stop_event.wait(_TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS):
                    return
                continue
            if capture is None:
                # A failed capture can mean the pane is dying; confirm at the
                # base cadence so a backed-off watcher reports exit promptly.
                interval = base_interval
                session_exists = self._tmux_session_exists_sync()
                if session_exists is not False:
                    consecutive_capture_failures = 0
                    self._probe_failures.clear()
                    if session_exists is None and stop_event.wait(
                        _TMUX_PROBE_START_FAILURE_BACKOFF_SECONDS
                    ):
                        return
                    continue
                consecutive_capture_failures += 1
                if consecutive_capture_failures < _IDLE_EXIT_FAILURE_THRESHOLD:
                    continue
                self._log_tmux_unavailable(
                    consecutive_capture_failures, exit_callback_present=on_exit is not None
                )
                self.running = False
                if on_exit is not None:
                    self._fire_watch_callback(on_exit, "exit")
                return
            consecutive_capture_failures = 0
            pane_dead, snapshot = capture
            self._probe_failures.clear()
            self._remember_pane_snapshot(snapshot)
            if pane_dead:
                self._capture_exit_snapshot_sync()
                # Retained dead panes must release attached clients and report
                # exit rather than appearing to be idle agents.
                if self.keep_alive_after_exit:
                    with contextlib.suppress(Exception):
                        self._tmux_output_sync("detach-client", "-s", self.tmux_target)
                self.running = False
                if on_exit is not None:
                    self._fire_watch_callback(on_exit, "exit")
                return
            # Per-tick out-of-band status hook (e.g. claude-native reading
            # Claude's sessions/<pid>.json). Fired after the exit checks so
            # it never runs for a dead pane, and before the pane diff so an
            # authoritative file status can preempt the PTY-derived edge.
            if on_tick is not None and not self._fire_watch_callback(on_tick, "tick"):
                return
            # A pane change that lands within the recent-interaction window
            # is a client-driven repaint (attach/detach reflow, focus,
            # mouse, keystroke — stamped via note_client_interaction), not
            # agent output, so the detector discounts it.
            now = time.monotonic()
            suppress = (
                now - self._last_client_interaction_at
            ) < _CLIENT_INTERACTION_WINDOW_SECONDS
            idle_fired = detector.tick(snapshot, suppress_activity=suppress)
            # The change stamp lands first, so a reader never pairs a fresh capture
            # with the previous change time.
            watched_at = time.monotonic()
            if detector.changed_this_tick:
                self._screen_changed_at = watched_at
            self._screen_watched_at = watched_at
            # Grow the poll interval only while the pane stays quiet; output or
            # a wake pins the base cadence.
            interval = self._next_watch_interval(
                interval,
                base_interval,
                detector=detector,
                woken=woken,
                backoff_enabled=backoff_enabled,
                backoff_allowed=idle_poll_backoff_allowed,
                hold_base_until=hold_base_until,
                now=now,
            )
            if detector.changed_this_tick:
                # Output ends any setup grace; later quiescence governs growth.
                hold_base_until = 0.0
            # Activity edge first: a tick can both change the pane and
            # (much later) cross the idle threshold, but never both in
            # the same tick — a change resets the idle timer.
            if (
                on_activity is not None
                and detector.changed_this_tick
                and not self._fire_watch_callback(on_activity, "activity")
            ):
                return
            if (
                idle_fired
                and on_idle is not None
                and not self._fire_watch_callback(on_idle, "idle")
            ):
                return
            if idle_fired or detector.quiet_edge_this_tick:
                for listener in self._idle_listeners:
                    self._fire_watch_callback(listener, "idle")

    def _wait_next_idle_tick(
        self,
        stop_event: threading.Event,
        wake_signal: _WakeSignal | None,
        interval: float,
        base_interval: float,
    ) -> tuple[bool, bool, bool]:
        """Sleep until the next watcher tick, honouring stop and wake signals.

        The base interval is always slept and is interruptible only by
        *stop_event*, so a stop returns within one base interval. Any extra
        backed-off time is also interruptible by *wake_signal*, so a turn or
        client wake pulls a quiesced watcher back promptly.

        :returns: ``(should_stop, woken, expects_output)``.
        """
        if stop_event.wait(min(interval, base_interval)):
            return True, False, False
        remaining = interval - base_interval
        if wake_signal is None:
            if remaining > 0 and stop_event.wait(remaining):
                return True, False, False
            return stop_event.is_set(), False, False
        woken, expects_output = wake_signal.consume(remaining)
        return stop_event.is_set(), woken, expects_output

    def _next_watch_interval(
        self,
        interval: float,
        base_interval: float,
        *,
        detector: _IdleDetector,
        woken: bool,
        backoff_enabled: bool,
        backoff_allowed: Callable[[], bool] | None,
        hold_base_until: float,
        now: float,
    ) -> float:
        """Pick the next poll interval, growing only while the pane stays quiet.

        A change this tick, a wake (which gets a single base-rate look before
        quiescence resumes growth), a disabled or disallowed backoff, an active
        setup grace, or a pane not yet quiet all hold the base cadence.
        """
        hold_base = (
            detector.changed_this_tick
            or woken
            or not backoff_enabled
            or now < hold_base_until
            or not detector.quiescent_for(_IDLE_POLL_BACKOFF_AFTER_SECONDS)
            or (backoff_allowed is not None and not self._backoff_allowed(backoff_allowed))
        )
        if hold_base:
            return base_interval
        return _next_idle_poll_interval(interval, base_interval)

    def _backoff_allowed(self, predicate: Callable[[], bool]) -> bool:
        """Run the caller's backoff predicate; a failure holds the base cadence
        rather than ending the watcher."""
        try:
            return predicate()
        except Exception:
            if not self._backoff_predicate_failure_logged:
                self._backoff_predicate_failure_logged = True
                logger.exception(
                    "idle-poll backoff predicate failed for terminal %s:%s",
                    self.name,
                    self.session_key,
                )
            return False

    def _capture_pane_state_or_none(self) -> tuple[bool, str] | None:
        """
        Capture the pane and its dead/alive state in one tmux invocation.

        A single ``tmux list-panes ; capture-pane`` reports liveness and
        contents together, so an idle watcher forks tmux once per tick rather
        than twice. The first line is ``#{pane_dead} #{pane_dead_status}``
        (recorded for :meth:`last_exit_status`); the remainder is the pane
        capture.

        With ``remain-on-exit on`` the private server survives the inner CLI's
        exit, so a dead pane — not a vanished server — is how a normal or early
        exit now presents; the threaded watcher reports it deterministically
        while ``capture-pane`` still succeeds against the surviving server.

        :returns: ``(pane_dead, snapshot)`` where *snapshot* is the pane bytes
            from ``capture-pane -p -e``, or ``None`` when tmux ran and rejected
            the command (the threaded loop confirms and counts that failure
            before treating it as exit).
        :raises _TmuxProcessStartError: When the probe process could not start
            and terminal liveness is therefore unknown.
        """
        started_at = time.monotonic()
        try:
            out = self._tmux_output_sync(
                "list-panes",
                "-t",
                self.tmux_target,
                "-F",
                "#{pane_dead} #{pane_dead_status}",
                ";",
                "capture-pane",
                "-t",
                self.tmux_target,
                "-p",
                "-e",
            )
        except _TmuxProcessStartError:
            raise
        except RuntimeError as exc:
            self._remember_probe_failure("capture-pane", exc, started_at)
            self._last_capture_probe_error = str(exc)
            logger.warning(
                "tmux pane probe failed for terminal %s:%s: %s",
                self.name,
                self.session_key,
                exc,
                extra=self._probe_log_extra("terminal_probe_failed"),
            )
            return None
        dead_fields, _, snapshot = out.partition("\n")
        self._remember_exit_status(dead_fields)
        return dead_fields.split()[:1] == ["1"], snapshot

    def _tmux_session_exists_sync(self) -> bool | None:
        """Confirm tmux exists, or return ``None`` when the probe is inconclusive."""
        started_at = time.monotonic()
        try:
            self._tmux_output_sync("has-session", "-t", self.tmux_target)
        except _TmuxProcessStartError as exc:
            logger.warning(
                "tmux has-session probe could not start for terminal %s:%s; "
                "liveness remains unknown: %s",
                self.name,
                self.session_key,
                exc,
            )
            return None
        except _TmuxCommandFailedError as exc:
            self._remember_probe_failure("has-session", exc, started_at)
            self._last_session_probe_error = str(exc)
            logger.warning(
                "tmux has-session probe failed without confirming the session "
                "is gone for terminal %s:%s; liveness remains unknown: %s",
                self.name,
                self.session_key,
                exc,
            )
            return None
        except RuntimeError as exc:
            self._remember_probe_failure("has-session", exc, started_at)
            self._last_session_probe_error = str(exc)
            return False
        return True

    def pane_pid_sync(self) -> int | None:
        """Return the pid of the pane's foreground process, or ``None``.

        This is the pid tmux ``exec``'d into the pane — for a native agent
        terminal that's the agent CLI itself (e.g. ``claude``). Used by the
        claude-native status watcher to key Claude's ``sessions/<pid>.json``
        metadata file. Synchronous sibling of the other ``*_sync`` probes so
        the threaded watcher can call it without an event loop.

        :returns: The pane pid, or ``None`` when tmux fails or reports no
            usable value (server gone, pane dead).
        """
        try:
            out = self._tmux_output_sync("list-panes", "-t", self.tmux_target, "-F", "#{pane_pid}")
        except RuntimeError:
            return None
        first = out.split()
        if not first:
            return None
        try:
            return int(first[0])
        except ValueError:
            return None

    async def inspect_shell(self) -> ShellInspection:
        """Whether this terminal's shell is idle, busy with a named job, or unknown.

        Reads only this instance's own pane through its own tmux socket; see
        :func:`omnigent.terminals.shell_inspection.read_pane_shell`.

        :returns: The inspection, never a pid or another process's row.
        """
        from omnigent.terminals.shell_inspection import read_pane_shell, sandbox_launchers

        policy = self.sandbox_policy
        backend = policy.backend_type if policy is not None and policy.active else None
        return await read_pane_shell(
            self._tmux_base_cmd(), self.tmux_target, self.command, sandbox_launchers(backend)
        )

    def _fire_watch_callback(self, callback: Callable[[], None], kind: str) -> bool:
        """
        Invoke a watcher edge callback, swallow + log on failure.

        :param callback: The user-supplied edge callback (idle or
            activity).
        :param kind: Label for logging, e.g. ``"idle"`` or
            ``"activity"``.
        :returns: ``True`` when the callback returned cleanly so
            the watcher continues; ``False`` when the callback
            raised (logged) so the watcher exits per the
            threaded-loop contract.
        """
        try:
            callback()
        except Exception:
            logger.exception(
                "%s-notification callback failed for terminal %s:%s",
                kind,
                self.name,
                self.session_key,
            )
            return False
        return True

    def _stop_idle_watcher_thread(self) -> None:
        """
        Signal the threaded watcher to stop and join with a timeout.

        Symmetrical to :meth:`_stop_idle_watcher` for the asyncio
        variant. Bounded by :data:`_IDLE_WATCHER_JOIN_TIMEOUT_S` so
        a wedged ``subprocess.run`` (rare — the only one in the loop
        body) doesn't block the close path indefinitely. After the
        timeout the thread keeps running, but it's a daemon — it
        will exit when the process does, and the next iteration's
        ``self.running`` check will short-circuit it anyway.
        """
        thread = self._idle_thread
        stop_event = self._idle_stop_event
        wake_signal = self._idle_wake_signal
        if thread is None:
            return
        self._idle_thread = None
        self._idle_stop_event = None
        self._idle_wake_signal = None
        if stop_event is not None:
            stop_event.set()
        if wake_signal is not None:
            # Unblock a watcher asleep in its backed-off wait so the join below
            # does not have to wait out the full grown interval.
            wake_signal.wake(expect_output=False)
        if thread.is_alive():
            thread.join(timeout=_IDLE_WATCHER_JOIN_TIMEOUT_S)

    async def is_alive(self) -> bool:
        """Check the pane process, preserving running state on inconclusive probes.

        A session can outlive its process with ``remain-on-exit``, so check
        ``pane_dead`` too. Permanent probe launch/communication failures
        mark the terminal stopped.
        """
        if not self.running:
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._tmux_base_cmd(),
                "list-panes",
                "-t",
                self.tmux_target,
                "-F",
                "#{pane_dead} #{pane_dead_status}",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            note_process_start_refusal(exc)
            if _is_transient_tmux_process_start_error(exc):
                logger.warning(
                    "tmux liveness probe could not start for terminal %s:%s; "
                    "preserving optimistic running state: %s",
                    self.name,
                    self.session_key,
                    exc,
                )
                return self.running
            self.running = False
            return False

        try:
            stdout, stderr = await _communicate_or_kill(proc)
            if proc.returncode != 0:
                detail = stderr.decode(errors="replace").strip() or "<no stderr>"
                if not _tmux_reports_target_gone(detail):
                    logger.warning(
                        "tmux liveness probe failed without confirming death "
                        "for terminal %s:%s; preserving optimistic running "
                        "state: %s",
                        self.name,
                        self.session_key,
                        detail,
                    )
                    return self.running
                self.running = False
                return False
            # remain-on-exit can keep the session alive after its process exits.
            panes = stdout.decode().strip()
            self._remember_exit_status(panes)
            if not panes or panes.split()[:1] == ["1"]:
                # A client liveness probe can beat the exit watcher. Preserve
                # the final frame before running=False lets cleanup proceed.
                if panes:
                    with contextlib.suppress(RuntimeError, OSError):
                        self._remember_pane_snapshot(
                            await self._tmux_output(
                                "capture-pane", "-t", self.tmux_target, "-p", "-e"
                            )
                        )
                    await self._capture_exit_snapshot()
                self.running = False
                return False
            return True
        except OSError:
            self.running = False
            return False

    async def _pane_is_dead_async(self) -> bool | None:
        """
        Dead-pane probe for the asyncio idle watcher (the threaded loop folds
        the equivalent check into :meth:`_capture_pane_state_or_none`).

        :returns: ``True`` when tmux reports ``#{pane_dead}`` as ``1``;
            ``False`` when the pane is live or tmux rejects the probe (the
            caller's capture step handles a vanished server); ``None`` when
            the probe process cannot start and liveness is unknown.
        """
        try:
            out = await self._tmux_output(
                "list-panes", "-t", self.tmux_target, "-F", "#{pane_dead} #{pane_dead_status}"
            )
        except _TmuxProcessStartError as exc:
            logger.warning(
                "tmux pane-death probe could not start for terminal %s:%s; "
                "liveness remains unknown: %s",
                self.name,
                self.session_key,
                exc,
            )
            return None
        except RuntimeError:
            return False
        self._remember_exit_status(out)
        return out.split()[:1] == ["1"]

    async def _tmux_session_exists_async(self) -> bool | None:
        """Confirm tmux exists, or return ``None`` when the probe is inconclusive."""
        started_at = time.monotonic()
        try:
            await self._tmux_output("has-session", "-t", self.tmux_target)
        except _TmuxProcessStartError as exc:
            logger.warning(
                "tmux has-session probe could not start for terminal %s:%s; "
                "liveness remains unknown: %s",
                self.name,
                self.session_key,
                exc,
            )
            return None
        except _TmuxCommandFailedError as exc:
            self._remember_probe_failure("has-session", exc, started_at)
            self._last_session_probe_error = str(exc)
            logger.warning(
                "tmux has-session probe failed without confirming the session "
                "is gone for terminal %s:%s; liveness remains unknown: %s",
                self.name,
                self.session_key,
                exc,
            )
            return None
        except RuntimeError as exc:
            self._remember_probe_failure("has-session", exc, started_at)
            self._last_session_probe_error = str(exc)
            return False
        return True

    async def _tmux(self, *args: str) -> None:
        """Run a tmux command against this instance's server."""
        cmd = [*self._tmux_base_cmd(), *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise _tmux_process_start_error(cmd, exc) from exc
        _, stderr = await _communicate_or_kill(proc)
        if proc.returncode != 0:
            raise _tmux_command_failed_error(cmd, proc.returncode, stderr)

    async def _tmux_output(self, *args: str) -> str:
        """Run a tmux command and return stdout."""
        cmd = [*self._tmux_base_cmd(), *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise _tmux_process_start_error(cmd, exc) from exc
        stdout, stderr = await _communicate_or_kill(proc)
        if proc.returncode != 0:
            raise _tmux_command_failed_error(cmd, proc.returncode, stderr)
        return stdout.decode()

    def _tmux_output_sync(self, *args: str) -> str:
        """
        Synchronous sibling of :meth:`_tmux_output`.

        Used by :meth:`_idle_watch_loop_threaded` because that
        watcher runs on a daemon thread without an event loop.
        Same error semantics as the async version: non-zero exit
        codes raise :class:`RuntimeError` carrying the stderr.

        :param args: Args to pass after ``tmux -S <socket>``,
            e.g. ``("capture-pane", "-t", "main", "-p", "-e")``.
        :returns: The captured stdout, decoded as UTF-8.
        :raises _TmuxProcessStartError: When the tmux subprocess transiently
            cannot start because of host resource pressure.
        :raises _TmuxTargetGoneError: When tmux ran and reported the server or
            target session gone.
        :raises _TmuxCommandFailedError: When tmux ran and failed without
            confirming the target gone.
        :raises RuntimeError: When the subprocess permanently cannot start.
        """
        cmd = [*self._tmux_base_cmd(), *args]
        try:
            proc = subprocess.run(cmd, capture_output=True, check=False)
        except OSError as exc:
            raise _tmux_process_start_error(cmd, exc) from exc
        if proc.returncode != 0:
            raise _tmux_command_failed_error(cmd, proc.returncode, proc.stderr)
        return proc.stdout.decode()


@dataclass(frozen=True)
class TerminalCreateResult:
    """
    Result of :func:`create_terminal_instance`.

    :param instance: The freshly-constructed :class:`TerminalInstance`.
        Not yet launched — the caller is responsible for calling
        :meth:`TerminalInstance.launch` with the ``cwd`` below.
    :param cwd: The resolved working directory the caller should pass to
        :meth:`TerminalInstance.launch`. This is either the forked copy
        of the source tree (when ``spec.os_env.fork`` is true) or the
        original cwd resolved to an absolute path.
    """

    instance: TerminalInstance
    cwd: Path


def create_terminal_instance(
    name: str,
    session_key: str,
    spec: TerminalEnvSpec,
    *,
    parent_os_env_spec: OSEnvSpec | None = None,
    parent_environment: OSEnvironment | None = None,
    cwd_override: str | None = None,
    sandbox_override: str | None = None,
    cwd_trusted_root: str | None = None,
    conversation_link: str | None = None,
    model_access: ClaudeModelAccess | None = None,
) -> TerminalCreateResult:
    """Create a terminal instance from a spec.

    Creates a private directory for the instance, optionally forks the
    filesystem, and prepares the tmux socket path.

    If the terminal spec has no ``os_env``, the parent's ``os_env`` is
    inherited (same cwd, same sandbox, no fork).  Terminals always have
    an ``os_env`` so their filesystems can be mounted.

    :param name: Logical terminal name from the agent spec (e.g. ``"bash"``).
    :param session_key: Per-session identifier used to scope tmux
        sockets and private directories, e.g. ``"s1"``.
    :param spec: The :class:`TerminalEnvSpec` describing the command,
        args, env, scrollback, and optional os_env for this terminal.
    :param parent_os_env_spec: The parent session's os_env spec, used
        when the terminal spec itself has no ``os_env`` and should
        inherit from the parent.
    :param cwd_override: Optional override for the terminal's starting
        working directory. When provided, takes precedence over the
        spec's cwd.
    :param sandbox_override: Optional override for the sandbox type,
        one of ``"none"`` or ``"linux_bwrap"``.
    :param cwd_trusted_root: The session root the ``.git`` cwd check measures
        *cwd_override* against, when the caller materialized the spec cwd as the override.
    :param conversation_link: Optional web UI link for the owning
        conversation, e.g. ``"/c/conv_abc123"``.
    :param model_access: Parent-owned model authority used to validate the
        original fork source before copying any files.
    :returns: A :class:`TerminalCreateResult` carrying the new instance
        and the resolved cwd to pass to ``launch()``.
    """
    if IS_WINDOWS:
        raise RuntimeError(
            "Native terminal harnesses (tmux/PTY) are not supported on Windows. "
            f"Run an SDK-based harness via `{cli_invocation()} run <agent.yaml>` (e.g. the "
            "claude-sdk, cursor, copilot, or codex harness) or use the web UI."
        )
    _require_supported_tmux()

    # Resolve os_env spec.  If none specified, inherit from parent.
    effective_os_env_spec = build_terminal_os_env_spec(
        spec,
        parent_os_env_spec=parent_os_env_spec,
        cwd_override=cwd_override,
        sandbox_override=sandbox_override,
        cwd_trusted_root=cwd_trusted_root,
    )
    source_cwd = Path(effective_os_env_spec.cwd or os.getcwd()).resolve()
    if (
        effective_os_env_spec.fork
        and model_access is not None
        and effective_os_env_spec.sandbox is not None
        and effective_os_env_spec.sandbox.type != "none"
    ):
        source_policy = resolve_sandbox(effective_os_env_spec, source_cwd)
        if source_policy.active:
            try:
                model_access.protect_sources(source_policy, source_cwd)
            except ValueError as exc:
                raise RuntimeError(f"terminal model access rejected: {exc}") from exc

    # Validate the fork source before allocating or populating its private tree.
    private_dir = Path(tempfile.mkdtemp(prefix=_TERMINAL_DIR_PREFIX))
    socket_path = private_dir / "tmux.sock"

    os_env: OSEnvironment | None = None
    cwd: Path

    try:
        # The owner claim lets startup reap a tmux server after an abrupt parent exit.
        owner_claim.write_owner_claim(private_dir)
        if effective_os_env_spec.fork:
            # Copy the directory tree for fork isolation.
            fork_root = private_dir / "root"
            _copy_tree(source_cwd, fork_root)
            cwd = fork_root

            # Create an os_env pointing at the fork for mount support.
            # Use ``replace`` so any future OSEnvSpec field (e.g.
            # ``start_in_scratch``) is preserved without a code change here.
            forked_spec = replace(
                effective_os_env_spec,
                cwd=str(fork_root),
                fork=False,  # already forked
            )
            os_env = create_os_environment(forked_spec)
        else:
            cwd = source_cwd
            inherited_policy = None
            if parent_environment is not None and (
                spec.os_env is None or spec.os_env == "inherit"
            ):
                inherited_policy = getattr(parent_environment, "sandbox", None)
                parent_cwd = getattr(parent_environment, "cwd", None)
                if inherited_policy is not None and parent_cwd is not None:
                    inherited_policy = with_additional_read_roots(inherited_policy, [parent_cwd])
            os_env = create_os_environment(
                _file_environment_spec(
                    spec,
                    effective_os_env_spec,
                    parent_os_env_spec=parent_os_env_spec,
                    cwd_override=cwd_override,
                    cwd_trusted_root=cwd_trusted_root,
                ),
                sandbox_policy=inherited_policy,
                copy_on_write_environment=(
                    parent_environment.copy_on_write_environment if parent_environment else None
                ),
            )

        # Resolve sandbox policy for the terminal process.
        sandbox: SandboxPolicy | None = None
        egress_rules: list[EgressRuleEntry] | None = None
        egress_allow_private: bool = False
        if effective_os_env_spec.sandbox is not None:
            sandbox_spec = effective_os_env_spec.sandbox
            if sandbox_spec.type != "none":
                sandbox = getattr(os_env, "sandbox", None) or resolve_sandbox(
                    effective_os_env_spec, cwd
                )
                if sandbox.active:
                    if os_env is not None:
                        os_env.prepare_sandbox(sandbox)
                    # Add the private dir to write roots so a forked working
                    # tree (``private_dir/root``) and the instance dir stay
                    # writable inside the pane.
                    sandbox = with_additional_write_roots(sandbox, [private_dir])
                    # The tmux control socket lives inside that
                    # now-writable ``private_dir``. Deny the sandboxed pane
                    # from reaching it so it cannot ``tmux -S <sock> run-shell``
                    # against the unsandboxed server. bwrap overlays /dev/null
                    # onto the socket path; seatbelt emits a network-outbound
                    # unix-socket deny (its default allow_network=true would
                    # otherwise permit the connect).
                    sandbox = with_denied_unix_sockets(sandbox, [socket_path])
            # Plumb the egress allow-list from the OSEnvSandboxSpec
            # onto the instance so :meth:`launch` can start a
            # parent-side MITM proxy. SandboxPolicy itself only carries
            # the *resolved* relay handshake fields, not the rule list
            # — see the policy docstring for the rationale (rules live
            # on the spec; resolved state on the policy).
            if sandbox_spec.egress_rules:
                egress_rules = list(sandbox_spec.egress_rules)
            egress_allow_private = bool(sandbox_spec.egress_allow_private_destinations)

        instance = TerminalInstance(
            name=name,
            session_key=session_key,
            socket_path=socket_path,
            private_dir=private_dir,
            os_env=os_env,
            command=spec.command or "bash",
            args=list(spec.args),
            env=dict(spec.env),
            env_unset=list(spec.env_unset),
            inherit_env=spec.inherit_env,
            sandbox_policy=sandbox,
            conversation_link=conversation_link,
            egress_rules=egress_rules,
            egress_allow_private_destinations=egress_allow_private,
            scrollback=spec.scrollback,
            tmux_allow_passthrough=spec.tmux_allow_passthrough,
            tmux_start_on_attach=spec.tmux_start_on_attach,
            keep_alive_after_exit=spec.keep_alive_after_exit,
        )
        instance._clipboard_bridge = TerminalClipboardBridge(private_dir, socket_path)

        return TerminalCreateResult(instance=instance, cwd=cwd)
    except BaseException:
        with contextlib.suppress(Exception):
            if os_env is not None:
                os_env.close()
        shutil.rmtree(private_dir, ignore_errors=True)
        raise
