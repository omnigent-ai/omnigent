"""Claude terminal utilities and the shared native-harness MCP relay.

The ``serve-mcp`` entrypoint and tool relay also serve Codex, Antigravity,
OpenCode, Cursor, Hermes, Kiro, Qwen and ACP clients. The historical module
path remains stable; shared result conversion lives in
``omnigent.runtime.mcp_tool_result``.

The native wrapper has two live processes that need to rendezvous:

- Claude Code, running in the user's terminal resource.
- The Omnigent harness turn, running when the web UI submits a
  message to the session agent.

This module owns the small filesystem rendezvous directory plus two
helper surfaces:

- An MCP stdio server (``serve-mcp`` subcommand) that Claude Code
  launches as a child process. It advertises the Omnigent tools the
  runner's tool relay serves; Claude's own Bash, Read, Write and Edit
  cover workspace file and shell access.
- A tmux send-keys path. Web UI messages are delivered to Claude by
  typing them into the same tmux pane the user is attached to;
  Claude treats them as ordinary user input. The runner advertises
  the pane's socket + target in ``tmux.json`` after launching the
  ``claude/main`` terminal.

Claude's experimental Channels MCP capability was the original input
path but is blocked at the org policy layer, so this bridge does not
use it.
"""

from __future__ import annotations

import argparse
import asyncio
import concurrent.futures
import contextlib
import errno
import functools
import hashlib
import ipaddress
import json
import logging
import math
import os
import queue
import re
import secrets
import selectors
import shlex
import socket
import socketserver
import stat
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
from collections.abc import Awaitable, Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import datetime
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePath, PureWindowsPath
from threading import Thread as _McpRequestThread
from typing import TYPE_CHECKING, Any, BinaryIO, Literal, NamedTuple, TypeVar, cast
from urllib import request

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from omnigent._platform import IS_WINDOWS, is_wsl, stable_user_id
from omnigent.claude_paths import claude_account_home_dir as _account_home_dir
from omnigent.claude_paths import claude_joined_path as _claude_joined_path
from omnigent.cli_invocation import cli_invocation
from omnigent.harnesses.claude_native import (
    PEER_MESSAGE_WAKE_KIND,
    PEER_MESSAGE_WAKE_TEXT,
    delivery_diagnostics,
)
from omnigent.harnesses.claude_native.failure_telemetry import claude_failure_context
from omnigent.harnesses.claude_native.message_display_hook import MESSAGE_DELTAS_FILE
from omnigent.harnesses.claude_native.status import CONTEXT_RAW_FILE
from omnigent.harnesses.claude_native.submit_verification import (
    SubmitBoundary,
    capture_submit_boundary,
    has_matching_hook_refusal,
    hook_blocked_prompt,
)
from omnigent.harnesses.diagnostics import (
    SIGN_IN_RESEND_STEP,
    detect_sign_in_prompt,
    launcher_install_prompt,
    launcher_password_prompt,
    sign_in_next_step,
    sign_in_running_elsewhere,
)
from omnigent.harnesses.kiro_native import bridge as kiro_bridge
from omnigent.host.identity_env import in_managed_sandbox
from omnigent.inner._cwd_scan import is_hidden_entry
from omnigent.memory_availability import MEMORY_READ_TOOL_NAMES
from omnigent.models.claude_model_vocabulary import MODEL_VOCABULARY_ENV_VARS
from omnigent.models.model_metadata import concrete_reported_model
from omnigent.native.failure_telemetry import FailureContext
from omnigent.native.mcp_startup_trace import trace as _startup_trace
from omnigent.native.unprompted_tools import UNPROMPTED_MEMORY_TOOLS, UNPROMPTED_OMNIGENT_TOOLS
from omnigent.runtime.ask_only_mcp import ask_only_mcp_calls
from omnigent.runtime.tool_call_deadline import ToolCallDeadline, bind_tool_call_deadline
from omnigent.util.json_serialization import (
    json_value_is_unencodable,
    json_value_transport_safe,
)
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    import httpx

    from omnigent.inner.terminal import TerminalInstance
    from omnigent.llms.context_window import ModelPricing

from omnigent.inner.hook_scripts.subagent_router import (
    AGENT_TOOL_MATCHER as CLAUDE_SUBAGENT_TOOL_MATCHER,
)
from omnigent.inner.terminal_lifecycle import (
    TERMINAL_INSTANCE_ID_ENV,
    TERMINAL_LAUNCH_ID_ENV,
    TERMINAL_LAUNCH_SESSION_ID_ENV,
)
from omnigent.native import bridge_labels, native_bridge_common, policy_allow_cache
from omnigent.util.reasoning_effort import CLAUDE_EFFORTS

CLAUDE_FRAMEWORK_CONTEXT_FILE = "pending_framework_context.txt"
# The prompt that context belongs to, so a prompt Claude queued earlier can't take it.
CLAUDE_FRAMEWORK_CONTEXT_PROMPT_FILE = "pending_framework_context.prompt"
CLAUDE_STARTUP_CONTEXT_FILE = "startup_context.txt"
CLAUDE_STARTUP_PROMPT_FILE = "startup_prompt.txt"
CLAUDE_INSTRUCTIONS_UPDATE_FILE = "instructions_update.txt"
CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE = "startup_instructions_update.txt"


def write_instructions_update(bridge_dir: Path, text: str) -> None:
    """Transport composed project guidance to the next prompt hook."""
    _write_private_file(bridge_dir / CLAUDE_INSTRUCTIONS_UPDATE_FILE, text)


def write_startup_instructions_update(bridge_dir: Path, text: str) -> None:
    """Replace the persistent project update without changing other startup context."""
    _write_private_file(bridge_dir / CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE, text)


_logger = logging.getLogger(__name__)
_INJECTION_CANCEL_EVENT: ContextVar[threading.Event | None] = ContextVar(
    "claude_native_injection_cancel_event", default=None
)
_INJECTION_LOCKS_GUARD = threading.Lock()
_INJECTION_LOCKS: dict[str, threading.Lock] = {}
_INJECTION_LOCK_POLL_INTERVAL_S = 0.1
# Each write of a bridge's permission-hook file starts a new generation, so a refresh
# that began earlier cannot replace a newer launch's or refresh's credentials.
_PERMISSION_HOOK_PUBLISH_LOCK = threading.Lock()
_PERMISSION_HOOK_GENERATIONS: dict[str, int] = {}
_InjectionFunction = TypeVar("_InjectionFunction", bound=Callable[..., Any])

BRIDGE_DIR_ENV_VAR = "HARNESS_CLAUDE_NATIVE_BRIDGE_DIR"
REQUEST_SESSION_ID_ENV_VAR = "HARNESS_CLAUDE_NATIVE_REQUEST_SESSION_ID"
BRIDGE_ID_LABEL_KEY = bridge_labels.CLAUDE_NATIVE_BRIDGE_ID_LABEL_KEY
RESUME_COPY_MARKER_SUFFIX = ".omnigent-resume-copy"


def _bridge_key(bridge_dir: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(bridge_dir)))


def _bridge_injection_lock(bridge_dir: Path) -> threading.Lock:
    key = _bridge_key(bridge_dir)
    with _INJECTION_LOCKS_GUARD:
        return _INJECTION_LOCKS.setdefault(key, threading.Lock())


def _bridge_injection_file_lock(bridge_dir: Path) -> FileLock:
    """Coordinate pane writes between the runner and harness processes."""
    lock_dir = bridge_dir.parent / ".locks"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return FileLock(str(lock_dir / f"{bridge_dir.name}.injection.lock"), mode=0o600)


@contextlib.contextmanager
def _cancellable_injection_lock(lock: threading.Lock | FileLock) -> Iterator[None]:
    """Let cancelled queued writers exit while the active writer keeps its lock."""
    while True:
        _check_injection_cancelled()
        try:
            if lock.acquire(timeout=_INJECTION_LOCK_POLL_INTERVAL_S):
                break
        except FileLockTimeout:
            # Another process still owns the pane; retry after checking cancellation.
            continue
    try:
        _check_injection_cancelled()
        yield
    finally:
        lock.release()


def _serialize_bridge_injection(function: _InjectionFunction) -> _InjectionFunction:
    """Serialize complete tmux injection operations across threads and processes."""

    @functools.wraps(function)
    def wrapped(bridge_dir: Path, *args: Any, **kwargs: Any) -> Any:
        with (
            _cancellable_injection_lock(_bridge_injection_lock(bridge_dir)),
            _cancellable_injection_lock(_bridge_injection_file_lock(bridge_dir)),
        ):
            try:
                return function(bridge_dir, *args, **kwargs)
            except ClaudeComposerNotCleared:
                # The refused paste sent nothing. Give a clipped composer room,
                # then recheck readiness and pending prompts before retrying.
                info = _wait_for_tmux_info(bridge_dir, timeout_s=_TMUX_READY_TIMEOUT_S)
                with _usable_composer_height(info["socket_path"], info["tmux_target"]) as resized:
                    if not resized:
                        raise
                    time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
                    return function(bridge_dir, *args, **kwargs)

    return cast(_InjectionFunction, wrapped)


# Bind/advertise coordinates for the bridge's HTTP servers (the tool relay and
# the MCP control ingress). These default to loopback (127.0.0.1) so an
# ordinary host keeps them off every other interface. Sandbox backends with
# SSRF hardening (e.g. OpenShell) deny loopback destinations unconditionally,
# making a loopback-advertised relay unreachable from hook subprocesses there;
# such an integrator opts into an all-interfaces bind by setting
# BRIDGE_BIND_HOST_ENV_VAR to "0.0.0.0" (the servers then advertise the host's
# routable address so those hooks can reach them). Ports come from a small
# stable pool a sandbox network policy can allowlist by exact host+port —
# OS-assigned ephemeral ports cannot be.
BRIDGE_BIND_HOST_ENV_VAR = "OMNIGENT_BRIDGE_BIND_HOST"
BRIDGE_PORT_POOL_ENV_VAR = "OMNIGENT_BRIDGE_PORT_POOL"
# Kept below Linux's default ephemeral range (32768+) so OS-assigned ports
# never collide with the pool. Several servers coexist per host (the MCP
# ingress plus one tool relay per session), hence a pool rather than one port.
DEFAULT_BRIDGE_PORT_POOL: tuple[int, ...] = tuple(range(28700, 28716))


def _pinned_temp_parent() -> Path | None:
    """A pinned ``TMPDIR`` this process may only read, to validate bridges under it.

    Helpers launched for the runner get its ``TMPDIR`` pinned (see
    :func:`build_mcp_config`), but Python skips a ``TMPDIR`` it can't write, as in a
    sandboxed relay. New bridges are still allocated under ``tempfile``'s choice; this
    root only lets the helper recognise the bridge the runner prepared under it.
    """
    pinned = os.environ.get("TMPDIR")
    if not (pinned and os.path.isabs(pinned) and os.path.isdir(pinned)):
        return None
    root = _absolute_syntactic_path(Path(pinned))
    return None if root == _absolute_syntactic_path(_TRUSTED_PARENT) else root


# Root for the per-process Claude bridge tree. Namespaced by uid so
# other Unix users on the same host cannot read the bearer token or
# pre-create the parent as a symlink to redirect the bridge tree. The
# trusted parent (`/tmp`) is shared; everything under
# `_BRIDGE_ROOT_PARENT` must be owned by the current uid and not be a
# symlink — see :func:`_ensure_secure_dir`.
# Windows ``tempfile.gettempdir()`` can return an 8.3 short path (e.g.
# ``ADMINI~1`` or ``RUNNER~1``) while callers pass the resolved long path.
_TRUSTED_PARENT = (
    Path(tempfile.gettempdir()).resolve() if IS_WINDOWS else Path(tempfile.gettempdir())
)
_BRIDGE_ROOT_PARENT = _TRUSTED_PARENT / f"omnigent-{stable_user_id()}"
_BRIDGE_ROOT = _BRIDGE_ROOT_PARENT / "claude-native"
# Markers for permission hooks parked on a verdict, keyed by SESSION id: the
# idle pane reaper's busy check holds a pane's conversation id, and resolving
# that to a bridge id needs a session-label fetch no per-scan check can afford.
# Inside the bridge root so it inherits the same owner-only validation; it
# carries no ``owner.pid``, which is exactly what makes the orphan pruner skip
# it (see ``native_bridge_common.prune_orphaned_dirs``).
_APPROVAL_WAIT_DIR_NAME = "approval-waits"
_APPROVAL_WAIT_ROOT = _BRIDGE_ROOT / _APPROVAL_WAIT_DIR_NAME
# A parked hook re-touches its marker this often for as long as its POST is
# held, so the marker stays fresh whether or not a gateway ever severs the poll
# (a direct server holds one POST for the whole wait).
APPROVAL_WAIT_MARKER_REFRESH_S = 60.0
# A marker touched more recently than this means a hook is still waiting.
# Several refresh intervals of slack, so a hook that is slow to wake never
# reads stale; a hook killed mid-wait leaves a marker that expires on its own.
APPROVAL_WAIT_MARKER_TTL_S = 420.0
_CONFIG_FILE = "bridge.json"
_SERVER_FILE = "server.json"
# Control socket of one ``serve-mcp`` process under the harness socket root,
# named by owner pid so a socket left behind by a dead process can be reaped.
_MCP_SOCKET_PREFIX = "mcp-"
_MCP_SOCKET_SUFFIX = ".sock"
_STATE_FILE = "state.json"
_HOOKS_FILE = "hooks.jsonl"
OBSERVER_HOOK_STDERR_FILE = "observer_hook.stderr"
_RECENT_LOCAL_COMMAND_LINE_LIMIT = 200
# Bytes before a JSONL read's end offset kept to detect a rewrite on resume.
_JSONL_RESUME_CHECK_BYTES = 256
_RECENT_LOCAL_COMMAND_WINDOW_S = 10.0
_FORKED_FROM_LINE_LIMIT = 200
_TOOL_RELAY_FILE = "tool_relay.json"
# Pi's ask mode posts the tools its hook skips here. Only a relay whose calls can take
# the server's ask-only path serves it; any other relay, an older one included, 404s.
_PI_ASK_TOOL_PATH = "/tool/pi-ask"
_LOST_CONNECTION_MESSAGE = (
    "Omnigent tools aren't available: this session's connection files are missing. "
    "If this doesn't clear within a few seconds, restart the session."
)
_connection_warning_lock = threading.Lock()
_connection_warning_folders: dict[Path, None] = {}
# Shell-sourceable sibling of tool_relay.json so the curl-based hook
# commands can discover the live relay without a JSON parser. Re-written
# on every relay start, so hooks survive runner restarts (new port).
_TOOL_RELAY_ENV_FILE = "tool_relay.env"
# The terminal's launch ids, which hooks that post to the relay send as headers
# because the runner records lifecycle evidence outside the terminal's environment.
_TERMINAL_ENV_HEADERS = (
    (TERMINAL_INSTANCE_ID_ENV, "X-Omnigent-Terminal-Instance-Id"),
    (TERMINAL_LAUNCH_ID_ENV, "X-Omnigent-Terminal-Launch-Id"),
    (TERMINAL_LAUNCH_SESSION_ID_ENV, "X-Omnigent-Terminal-Launch-Session-Id"),
)
_TMUX_FILE = "tmux.json"
# Written into the pane's private dir just before Omnigent kills the pane, so the
# runner reads the exit as Omnigent's own close rather than the terminal dying.
_EXPECTED_CLOSE_FILE = "expected_close"
# Written there before every Omnigent kill (stop, reap), so an exit without it
# that tmux reports as a killed session came from outside Omnigent.
_OMNIGENT_KILL_FILE = "omnigent_kill"
_PERMISSION_HOOK_FILE = "permission_hook.json"
_CONTEXT_FILE = "context.json"
# The cost a cold resume seeded into the next Claude process; see ResumeCostBaseline.
_RESUME_COST_BASELINE_FILE = "resume_cost_baseline.json"
_USER_CLAUDE_SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
_MCP_SERVER_NAME = "omnigent"
# Read by the static relay entry in an enterprise managed-mcp.json; see
# docs/CLAUDE_MANAGED_MCP.md.
MANAGED_MCP_RELAY_PYTHON_ENV = "OMNIGENT_MCP_RELAY_PYTHON"
MANAGED_MCP_RELAY_BRIDGE_DIR_ENV = "OMNIGENT_MCP_RELAY_BRIDGE_DIR"
MANAGED_MCP_RELAY_TMPDIR_ENV = "OMNIGENT_MCP_RELAY_TMPDIR"
# A private directory for serve-mcp's control socket; empty keeps the shared default.
MANAGED_MCP_RELAY_SOCKET_DIR_ENV = "OMNIGENT_MCP_RELAY_SOCKET_DIR"
MANAGED_MCP_RELAY_ENV_NAMES = (
    MANAGED_MCP_RELAY_PYTHON_ENV,
    MANAGED_MCP_RELAY_BRIDGE_DIR_ENV,
    MANAGED_MCP_RELAY_TMPDIR_ENV,
    MANAGED_MCP_RELAY_SOCKET_DIR_ENV,
)
MANAGED_MCP_RELAY_MISSING_WARNING = (
    "Claude Code has an enterprise managed-mcp.json without Omnigent's relay entry; "
    "starting without Omnigent's MCP tools (see docs/CLAUDE_MANAGED_MCP.md)."
)
_MCP_PROTOCOL_VERSION = "2024-11-05"
# Tools-changed: harness POSTs to the bridge MCP server's localhost
# control endpoint, which emits ``notifications/tools/list_changed``
# on its MCP stdout. Standard MCP notification — unrelated to the
# experimental Claude Channels feature that this module no longer
# uses.
# Match Claude's default until an explicit evaluate-policy timeout is configured.
# If that timeout changes, use this same constant for it and the deadline.
_CLAUDE_POLICY_HOOK_TIMEOUT_S = 600.0
TOOLS_CHANGED_READY_TIMEOUT_S = 30.0
# A new session's relay is advertised only after its MCP tools are listed, which the
# runner bounds by TOOLS_CHANGED_READY_TIMEOUT_S; callers stop waiting at that bound.
_RELAY_SESSION_SETTLE_TIMEOUT_S = TOOLS_CHANGED_READY_TIMEOUT_S
_RELAY_SESSION_SETTLE_POLL_S = 0.1
_TOOLS_CHANGED_POST_TIMEOUT_S = 10.0
# The control POST carries an empty JSON object; anything larger is not ours.
_TOOLS_CHANGED_BODY_MAX_BYTES = 4096
# Active dispatch budget; each call excludes its own bounded approval waits.
_TOOL_CALL_TIMEOUT_S = 300.0
# A tool's own longer timeout raises its budget, plus time for the result to
# return, up to the runner's 7200 s execution ceiling.
_TOOL_CALL_TIMEOUT_MARGIN_S = 15.0
_TOOL_CALL_MAX_TIMEOUT_S = 7200.0 + _TOOL_CALL_TIMEOUT_MARGIN_S
_TOOL_RELAY_HEARTBEAT_S = 1.0
_MCP_CALL_CANCEL_EVENT: ContextVar[threading.Event | None] = ContextVar(
    "mcp_call_cancel_event", default=None
)
# Codex thread that made the relayed call, from the MCP request's ``_meta.threadId``.
_RELAY_CALLER_THREAD_ID: ContextVar[str | None] = ContextVar(
    "relay_caller_thread_id", default=None
)
# Socket inactivity budget. Whitespace heartbeats keep approval waits alive;
# the relay separately enforces active execution time and cancels disconnected calls.
_TOOL_RELAY_POST_TIMEOUT_S = _TOOL_CALL_TIMEOUT_S + 30.0
# Backstop per-request threads above any expected client tool-call fan-out.
_MAX_CONCURRENT_MCP_REQUESTS = 64
# Web-UI → Claude input now flows through tmux send-keys, not
# Claude's experimental Channels MCP capability. The runner writes
# ``tmux.json`` after the Claude terminal launches; the harness
# tails it and shells out to tmux.
_TMUX_READY_TIMEOUT_S = 30.0
# Hard cap on waiting for a slow-booting terminal whose process is still
# alive.
_TMUX_READY_SLOW_BOOT_TIMEOUT_S = 180.0
# Per-command tmux budget. 10s matches every other native bridge: a tmux
# server starved by parallel worker boots on a large worktree can stall
# past 5s while still healthy, and a shorter budget kills the delivery.
_TMUX_SEND_TIMEOUT_S = 10.0
# Claude Code renders this prompt glyph in its input box once the TUI
# is interactive. We poll ``capture-pane`` for it before injecting the
# first message so keystrokes typed during Claude's boot aren't dropped.
# The glyph persists while Claude is busy responding, so its presence
# means "input box mounted" (not "idle"), which is what injection needs.
_CLAUDE_PROMPT_GLYPH = "❯"
# The composer glyph shell mode renders instead of ``❯``. A person enters
# shell mode by typing ``!`` at an empty composer and leaves it with
# Escape; everything typed there runs as a bash command, so an injected
# web-UI message would be EXECUTED rather than sent.
_SHELL_MODE_GLYPH = "!"
# Every glyph the composer row can lead with — the input modes the box
# has. A row starting with one of these is a candidate input box; which
# glyph it is says whether a chat message may be typed there.
_COMPOSER_MODE_GLYPHS = (_CLAUDE_PROMPT_GLYPH, _SHELL_MODE_GLYPH)
# Box-drawing glyphs a TUI horizontal rule is made of. A rule directly
# above a composer glyph is what marks the live input box rather than a
# prompt echoed into scrollback (see :func:`_composer_row`), and the last
# rule on screen is where the footer begins (see
# :func:`_permission_mode_from_pane`). Corner glyphs are included because
# Claude Code has framed the input box both ways across versions.
_BOX_RULE_GLYPHS = "─━╭╮╰╯│┃╌╍"
_BOX_RULE_CHARS = frozenset(_BOX_RULE_GLYPHS)
# Glyphs that may frame a *labelled* rule. Verticals are excluded because they
# bound table cells and ``tree`` rows, which are otherwise the same shape as a
# labelled rule (see :func:`_is_box_rule`).
_VERTICAL_RULE_GLYPHS = "│┃"
_TITLED_RULE_EDGE_GLYPHS = "".join(
    glyph for glyph in _BOX_RULE_GLYPHS if glyph not in _VERTICAL_RULE_GLYPHS
)
# Narrowest a labelled rule may be: the composer's rule spans the pane, so a
# short run of glyphs around a word is decoration, not the box.
_MIN_TITLED_RULE_WIDTH = 20
# Glyphs Claude Code pads a row-filling label with: it keeps a label that is
# within two columns of the row and fills only the remainder.
_OVERFLOWED_LABEL_MAX_TRAIL = 2
# Footer rows the permission-mode reader falls back to scanning while the
# input box has not mounted yet and no rule is on screen to anchor on.
_PROMPT_SCAN_TAIL_LINES = 5
# Footer under a Claude Code dialog that waits for a keypress: the consent
# and selection prompts (MCP approval, API-key approval, folder trust, rewind,
# ``/model``) all end in an "Enter to … · Esc to …" variant.
_DIALOG_FOOTER_RE = re.compile(
    r"enter to (confirm|continue)|press enter to continue|esc to (cancel|exit|reject)",
    re.IGNORECASE,
)
# Lines scanned for a dialog when no box rule anchors the region.
_DIALOG_SCAN_TAIL_LINES = 15
_CLAUDE_READY_POLL_INTERVAL_S = 0.15
_CLAUDE_LIVENESS_POLL_INTERVAL_S = 1.0
# A pane whose prompt has not rendered for this long is asked to repaint
# (see :func:`_request_claude_repaint`), then again at the interval.
_CLAUDE_REPAINT_AFTER_S = 5.0
_CLAUDE_REPAINT_INTERVAL_S = 20.0
_PASTE_SETTLE_S = 0.1  # let the TUI commit a paste before the separate submit Enter
# Ctrl+K and Ctrl+U as CSI-u sequences, so Claude Code reads them as keys
# rather than as text when they arrive in one burst.
_COMPOSER_KILL_TO_LINE_END = "\x1b[107;5u"
_COMPOSER_KILL_TO_LINE_START = "\x1b[117;5u"
# Retry rounds when the capture cannot show the whole box.
_COMPOSER_CLEAR_MAX_ROUNDS = 3
# Footer rows Claude Code draws under the input box (mode hints, status line).
_SCROLLED_DRAFT_MAX_FOOTER_ROWS = 4
# Label Claude Code 2.1.332 puts on the opening rule of a height-capped input box
# whose draft has scrolled past its top, e.g. "─── ↑ 6 more ───", with a titled
# session's title kept on the same rule: "─── ↑ 6 more ──── my session ─".
_SCROLLED_BOX_LABEL_RE = re.compile(
    rf"↑ \d+ more(?: [{_TITLED_RULE_EDGE_GLYPHS}]+ [^{_BOX_RULE_GLYPHS}]*[^\s{_BOX_RULE_GLYPHS}])?"
)
# How long to wait for the pasted draft to visibly land in Claude's
# input box before sending the submit Enter. Claude Code coalesces
# rapid stdin bursts into a paste, so an Enter sent while the TUI is
# still consuming the paste gets folded in as a newline instead of
# submitting — the draft then sits unsent. Polling for the draft makes
# the handoff deterministic where the old fixed sleep raced it.
_PASTE_COMMIT_TIMEOUT_S = 5.0
# After the submit Enter, how long to keep checking that the draft
# actually left the input box (re-sending Enter while it hasn't)
# before failing loud. Sized to out-wait a transiently unresponsive
# TUI (e.g. CPU-starved at submit time): giving up after the old short
# window failed the whole turn while the committed draft would have
# delivered moments later. This doubles the old 10s ceiling as a
# conservative interim value — the true recovery-time tail was never
# measurable while that ceiling censored it (a submit that would land
# at 20s was recorded as a 10s failure). The slow-accept log below now
# records real recovery times, so tune this from that distribution.
_SUBMIT_VERIFY_TIMEOUT_S = 20.0
# How long the draft may verifiably sit unaccepted before a warning is
# logged that the TUI is slow (delivery keeps retrying). Also the point
# past which a recovery is logged with its elapsed time — the signal
# used to tune _SUBMIT_VERIFY_TIMEOUT_S once the tail is observed.
_SUBMIT_SLOW_ACCEPT_WARN_S = 10.0
# Minimum spacing between repeated submit Enters during verification.
# Long enough for the TUI to clear the box after a successful submit
# (so a slow-but-successful first Enter isn't double-tapped), short
# enough that a swallowed Enter is retried promptly.
_SUBMIT_RETRY_INTERVAL_S = 1.0
# Cap for the exponential backoff between repeated submit Enters. An
# Enter sent into a stalled TUI queues in the pty and replays when it
# recovers, so retries slow down instead of piling up there.
_SUBMIT_RETRY_MAX_INTERVAL_S = 8.0
# How long to watch for Claude Code's "Unknown command" rejection after a
# message leading with an unrecognized slash command was submitted
# unescaped. The rejection prints within ~1s of the swallowed submit and
# stays in scrollback; a recognized skill just starts its turn and the
# watch lapses.
_UNKNOWN_COMMAND_WATCH_TIMEOUT_S = 3.0
# The line Claude Code prints when it drops input whose leading ``/name``
# it does not recognize as a built-in, plugin command, or skill. The
# command name is appended at the call site so a rejection of an older
# message cannot match a different name.
_UNKNOWN_COMMAND_REJECTION_PREFIX = "Unknown command: "
# Claude Code collapses large pastes into this placeholder in the
# input box instead of rendering the text itself.
_PASTED_PLACEHOLDER_PREFIX = "[Pasted text"
# Hint Claude Code shows in the empty input box while a submitted message is queued.
_QUEUED_MESSAGE_HINT = "Press up to edit queued messages"
# How many characters of the draft's first line to use when checking
# whether the draft is rendered in the input box. Short enough to fit
# on the prompt row of a default 80-column detached pane.
_DRAFT_NEEDLE_MAX_CHARS = 24
# A shorter end-of-draft marker could match unrelated words left in the box.
_MIN_TAIL_NEEDLE_CHARS = 8
# Mode footer Claude Code renders below its input box, keyed by
# ``--permission-mode`` value. There is no non-interactive mode command, so
# a live switch cycles with shift+tab and reads this footer to know where it
# landed. The prompting mode is ``default`` on the CLI, "manual" on screen.
_PERMISSION_MODE_FOOTERS: dict[str, str] = {
    "default": "manual mode on",
    "acceptEdits": "accept edits on",
    "plan": "plan mode on",
    "auto": "auto mode on",
    # Launch-only, but readable: a pane launched into bypass or don't-ask
    # must report its own mode so the cycler has a starting point to leave
    # it from.
    "bypassPermissions": "bypass permissions on",
    "dontAsk": "don't ask on",
}
_PERMISSION_MODE_BY_FOOTER = {footer: mode for mode, footer in _PERMISSION_MODE_FOOTERS.items()}
# A whole footer row: small margin, optional mode glyph, the footer text, then
# only the suffixes the footer renders (cycle hint, ``·`` tail, or a right-hand
# column after two or more spaces). Rows quoting a footer inside other text fail.
_PERMISSION_MODE_ROW_RE = re.compile(
    r"^ {0,3}(?:(?:⏵⏵|⏵|⏸) ?)?(?P<footer>"
    + "|".join(re.escape(footer) for footer in _PERMISSION_MODE_FOOTERS.values())
    + r")(?: \(shift\+tab to cycle\))?(?: · .*)?(?: {2,}\S.*)?[ \t]*$"
)
# Modes shift+tab can reach from any session. ``dontAsk`` is never in the
# cycle and ``bypassPermissions`` only joins it when launched into, so
# neither is a switch target.
CYCLEABLE_PERMISSION_MODES = frozenset(_PERMISSION_MODE_FOOTERS) - {
    "bypassPermissions",
    "dontAsk",
}
# Cap on shift+tab presses. The cycle is 3-5 modes wide depending on which
# optional modes are enabled, so a full lap plus slack proves the target is
# unreachable rather than slow.
_MODE_CYCLE_MAX_PRESSES = 8
# Wait for the footer to repaint after a shift+tab before reading it.
_MODE_FOOTER_SETTLE_TIMEOUT_S = 2.0
_MODE_FOOTER_POLL_INTERVAL_S = 0.1
# Claude Code replaces the mode row for eight seconds after a large paste.
_PASTE_EXPAND_HINT = "paste again to expand"
_PASTE_EXPAND_HINT_DURATION_S = 8.0
# Footer Claude Code's interactive ``/model`` picker renders while it is open.
# Omnigent never drives that picker — it switches with ``/model <id>`` — but a
# picker the person opened by hand covers the input box, so an injection would
# be lost; the readiness gate treats it as "not ready".
_MODEL_PICKER_OPEN_HINT = "use this session only"
# How long to keep dismissing an occupying surface that verifiably stays on
# screen, and the spacing between repeated Escapes — a busy repaint can
# swallow one (same reasoning as ``_SUBMIT_RETRY_INTERVAL_S``). The spacing
# also bounds a residual hazard: were a successful Escape's repaint to
# outlast it, the stale frame would draw a retry onto the bare composer
# (interrupting a turn). The spacing must also exceed Claude Code's
# double-Escape window: two Escapes 0.77s apart on the composer open the rewind
# dialog (whose Enter restores a checkpoint), while 1.0s apart do not.
_OCCUPIED_INPUT_DISMISS_TIMEOUT_S = 3.0
_OCCUPIED_INPUT_DISMISS_RETRY_INTERVAL_S = 1.5
# What :func:`_occupying_surface` reports when no input box is drawn.
_OVERLAY_SURFACE = "an overlay"
_DETAILED_TRANSCRIPT_SURFACE = "the detailed transcript view"
# Whitespace-free footers of the view; newer Claude Code versions also list its
# scroll and open-in-editor keys. Only a whole footer matches, so text that
# merely quotes one, or a draft below it, is not taken for the view.
_DETAILED_TRANSCRIPT_FOOTERS = frozenset(
    footer + verbose
    for footer in (
        "showingdetailedtranscript·ctrl+ototoggle·?forshortcuts",
        "showingdetailedtranscript·ctrl+ototoggle·↑↓scroll·vtoopenincode·?forshortcuts",
    )
    for verbose in ("", "verbose")
)
# What :func:`_occupying_surface` reports when the box is in ``!`` shell mode.
_SHELL_MODE_SURFACE = "shell mode"
# What :func:`_occupying_surface` reports when a draft taller than the pane or
# the box's height cap has scrolled the box's glyph row out of view.
_SCROLLED_DRAFT_SURFACE = "a draft taller than the terminal"
# Surfaces drawn over the input box advertise their dismissal in the footer
# ("Esc to cancel", "Esc/Enter/Space to close"), possibly wrapped between words.
# Escape cannot clear a screen with neither this nor a composer, e.g. a launch wrapper's output.
_ESCAPE_DISMISS_HINT = re.compile(r"\b(?:\w+/)*Esc(?:/\w+)*\s+to\s+\w", re.IGNORECASE)
# Headline of Claude Code's question whether to add a directory to the session.
_ADDED_DIRECTORY_HEADLINE = "Adding a new directory"
# Headlines of startup dialogs whose "Esc to cancel" quits Claude Code rather
# than closing the dialog (2.1.299: the settings error exits 1, the folder-trust
# question exits 0; 2.1.326: the --add-dir trust question exits 1). Only the
# person may answer them.
_ESCAPE_QUITS_DIALOG_HEADLINES = (
    "Settings Error",
    "Accessing workspace",
    "Do you trust the files in this folder",
    "Trust this folder?",
    "Trust this repository?",
    _ADDED_DIRECTORY_HEADLINE,
)
# Titles of the confirmation dialog Claude Code pops when a switch invalidates
# the prompt cache — one component, titled for what is being switched. It only
# appears on a session with history, and it took ~1.9s to render on a warm
# session, so it is polled for rather than slept past. Public because the
# injection sites live in other modules and pass one as their ``confirm_hint``.
SWITCH_MODEL_DIALOG_HINT = "Switch model?"
EFFORT_DIALOG_HINT = "Change effort level?"
_CONFIRM_DIALOG_HINTS = (SWITCH_MODEL_DIALOG_HINT, EFFORT_DIALOG_HINT)
# Only this informational notice is acknowledged automatically. The gateway
# varies; all decision text and the continuation footer must match exactly.
_AUTO_MODE_BILLING_BODY_PATTERN = (
    re.escape(
        (
            "We're changing auto mode to no longer charge for classifier requests "
            "in Claude Code. However, this session isn't eligible because your "
            "requests go through "
        ).replace(" ", "")
    )
    + r"[A-Za-z0-9._:/\[\]…-]+"
    + re.escape(
        (
            ", which isn't compatible with this update. "
            "Nothing breaks: auto mode keeps working, and its classifier requests "
            "are billed as before. To fix it and access the new version of auto mode, "
            "ask your gateway to implement: "
            "https://code.claude.com/docs/en/auto-mode-classifier-billing "
        ).replace(" ", "")
    )
)
_AUTO_MODE_BILLING_NOTICE = re.compile(
    _AUTO_MODE_BILLING_BODY_PATTERN + re.escape("Entertocontinue·Esctocancel")
)
_AUTO_MODE_BILLING_CONSENT = re.compile(
    _AUTO_MODE_BILLING_BODY_PATTERN + re.escape("ytocontinue·ntocancel")
)
# Footer rows the ctrl+r prompt-history search renders directly under the
# input box's closing rule since Claude Code 2.1.212, where the search rides
# the framed composer as its filter field instead of drawing its own overlay.
# The frame and ``❯`` glyph then read exactly like a free composer; this
# footer is the only tell. Compared case-insensitively — the search chrome's
# casing has already drifted across releases ("Search prompts" →
# "search prompts:").
_HISTORY_SEARCH_FOOTER_PREFIXES = ("search prompts:", "no matching prompt:")
# Title row of the history search once it draws its own surface (2.1.295).
_HISTORY_SEARCH_OVERLAY_TITLE = "search prompts"
# Key hint in that surface's closing footer row, which no dialog carries.
_HISTORY_SEARCH_OVERLAY_FOOTER_HINT = "enter to use"
# Surfaces a confirm Enter must never land on: they are never a slash command's
# own confirmation, and their default answer commits something the person did
# not ask for — the ``/model`` picker writes a new global default into
# ``~/.claude/settings.json``, and a tool permission prompt approves the tool.
# Every Claude Code permission prompt is titled "Do you want to …"; the second
# signature catches the remembered-approval row of the wider ones.
_FOREIGN_DIALOG_HINTS = (
    _MODEL_PICKER_OPEN_HINT,
    "Do you want to ",
    "Yes, and don't ask again",
)
# Seconds to wait for a confirmation dialog before concluding none appears.
# Bounds the common no-dialog case (a fresh session never pops one) while
# still covering the slow warm-session render.
_CONFIRM_DIALOG_TIMEOUT_S = 4.0
# Once a matched dialog got its Enter, how long to keep re-pressing while it
# verifiably remains on screen before leaving it there.
_CONFIRM_DIALOG_ACCEPT_TIMEOUT_S = 3.0
# Minimum spacing between those repeated accept Enters — long enough for the
# TUI to dismiss the dialog after a successful press, short enough that a
# swallowed one is retried promptly (same reasoning as
# ``_SUBMIT_RETRY_INTERVAL_S``).
_CONFIRM_DIALOG_RETRY_INTERVAL_S = 0.75
# When Claude Code's input prompt never renders (it failed to boot), the
# readiness gate attaches the tail of the captured pane to its error so
# the real cause — often Claude Code's own startup crash, e.g. a
# ``JSON Parse error`` from an HTML page served to its API client —
# surfaces in the web UI error banner instead of only in the terminal.
_TERMINAL_FAILURE_TAIL_LINES = 12
_TERMINAL_FAILURE_TAIL_CHARS = 800
_TERMINAL_FAILURE_TAIL_PREFIX = " Last terminal output:\n"
_INVOCATION_SETTINGS_FILE = "claude-settings.json"
# The project MCP servers the last decline-mode launch declined, read by the SessionStart hook to
# tell the owner.
_DECLINED_PROJECT_MCP_FILE = "project-mcp-declined.json"

ToolExecutor = Callable[[str, _JsonObject], Awaitable[object]]


class ClaudeNativeHookInterpreterMismatchError(RuntimeError):
    """Raised when a Windows Claude CLI cannot execute WSL hook commands."""


#: Bytes read from a candidate executable to tell a genuine POSIX binary
#: (ELF) or interpreter script (shebang) apart from a Windows PE executable
#: that merely lacks a recognized extension. 4 bytes covers both signatures.
_EXECUTABLE_MAGIC_READ_LEN = 4


def _read_executable_head(path: str) -> bytes:
    """Read the first few bytes of *path*, or ``b""`` if it can't be read.

    :param path: Filesystem path to peek at.
    :returns: Up to :data:`_EXECUTABLE_MAGIC_READ_LEN` bytes, or ``b""`` on
        any I/O failure (missing file, permission, not a regular file).
    """
    try:
        with open(path, "rb") as fh:
            return fh.read(_EXECUTABLE_MAGIC_READ_LEN)
    except OSError:
        return b""


def _windows_native_claude_error(claude_path: str) -> ClaudeNativeHookInterpreterMismatchError:
    """Build the actionable error for a Windows-native Claude CLI under WSL.

    :param claude_path: The rejected executable path, as given by the caller.
    :returns: The error to raise, not yet raised.
    """
    return ClaudeNativeHookInterpreterMismatchError(
        "Claude Code executable "
        f"{claude_path!r} is Windows-native, but Omnigent is running under WSL. "
        "Claude Code cannot run Omnigent's WSL Python hook command from its Windows shell. "
        "Install @anthropic-ai/claude-code from WSL (for example, `npm install -g "
        "@anthropic-ai/claude-code`) so a WSL-native `claude` binary wins PATH resolution, "
        "then retry."
    )


def validate_claude_hook_interpreter_compatibility(
    claude_path: str,
    *,
    wsl: bool | None = None,
    read_head: Callable[[str], bytes] | None = None,
) -> None:
    """Reject the known WSL runner / Windows-native Claude CLI mismatch.

    Claude Code runs hooks through its own shell. A Windows-native CLI launched
    from WSL cannot resolve Omnigent's WSL Python path embedded in those hooks,
    so allowing this combination only produces an opaque readiness timeout.

    A ``.exe``/``.cmd``/``.bat``/``.ps1`` extension is always Windows-native,
    regardless of where it lives. An extensionless binary under ``/mnt/<drive>/``
    is ambiguous on its own -- that mount is also where a perfectly runnable
    Linux ELF binary or shebang script lives when a project is checked out on
    a Windows-mounted drive (e.g. a repo-local ``node_modules/.bin/claude``) --
    so that case is rejected only when the file's own magic bytes fail to
    confirm it as a POSIX executable (no ``#!`` shebang, no ELF header), which
    is what an extensionless Windows PE binary looks like.

    :param claude_path: Resolved executable path that will launch Claude Code.
    :param wsl: Test seam; ``None`` detects the current runtime.
    :param read_head: Test seam for reading *claude_path*'s leading bytes;
        ``None`` reads the real file.
    :raises ClaudeNativeHookInterpreterMismatchError: If a WSL runner would
        launch a Windows-native Claude executable.
    """
    if not (is_wsl() if wsl is None else wsl):
        return
    normalized_path = claude_path.replace("\\", "/")
    path_lower = normalized_path.lower()
    if Path(path_lower).suffix in {".exe", ".cmd", ".bat", ".ps1"}:
        raise _windows_native_claude_error(claude_path)
    if not re.match(r"^/mnt/[a-z](?:/|$)", path_lower):
        return
    head = (read_head or _read_executable_head)(claude_path)
    if head.startswith((b"#!", b"\x7fELF")):
        return
    raise _windows_native_claude_error(claude_path)


class ClaudePromptTimeout(RuntimeError):
    """Claude Code's input box did not render before delivery timed out."""

    code = "claude_terminal_not_ready"


class ClaudeTerminalExited(ClaudePromptTimeout):
    """
    Claude Code's pane process had already exited when delivery was attempted.

    Subclasses :class:`ClaudePromptTimeout` so existing delivery handlers
    keep catching it, while callers that care about severity can tell a
    clean quit (``exit_status`` ``"0"`` — the person closed Claude Code)
    from a crash.
    """

    code = "claude_terminal_exited"

    def __init__(self, message: str, *, exit_status: str | None = None) -> None:
        super().__init__(message)
        self.exit_status = exit_status


class ClaudeTerminalDialog(RuntimeError):
    """
    Claude Code's terminal is parked on a dialog only a person can answer.

    Deliberately not a :class:`ClaudePromptTimeout`: the pane is healthy and
    the dialog is answerable from the embedded terminal, so delivery handlers
    must report it without reaping the pane.

    :param message: Human-readable refusal.
    :param awaits_answer: Whether the refusal names a dialog waiting for the
        person's answer and nothing was typed, so the same delivery can run
        again once :func:`terminal_dialog_pending` reports it closed.
    """

    code = "claude_terminal_dialog_open"
    # Card headline and next step, when the refusal knows better than its code's default.
    title: str | None = None
    remediation: str | None = None

    def __init__(self, message: str, *, awaits_answer: bool = False) -> None:
        super().__init__(message)
        self.awaits_answer = awaits_answer


class ClaudeAddDirectoryPrompt(ClaudeTerminalDialog):
    """
    Claude Code asks whether to add a directory to the session, and only the person may answer.

    Omnigent never answers or dismisses it: either choice decides what Claude Code may
    read and run, and in some versions Escape or "No, exit" quits Claude Code. Nothing
    was typed, so the message is held until the dialog closes.

    :param message: Human-readable refusal, ending with the pane tail.
    :param directory: The directory the prompt names, e.g. ``"/tmp"``, or ``None``
        when the pane does not show it.
    :param options: The prompt's choices as drawn, e.g.
        ``("No, start without it", "Yes, add it")``; empty when none were read.
    """

    def __init__(self, message: str, *, directory: str | None, options: tuple[str, ...]) -> None:
        super().__init__(message, awaits_answer=True)
        self.directory = directory
        self.options = options
        subject = directory or "a directory"
        choices = " or ".join(f'"{option}"' for option in options) or "an option"
        self.title = f"Claude Code is asking whether to add {subject}"
        self.remediation = (
            f"Open Claude Code's terminal and choose {choices}, then resend your message."
        )
        # Some versions offer "No, exit", which quits Claude Code instead of continuing.
        exit_choice = next((option for option in options if "exit" in option.lower()), None)
        unless_exit = f', unless "{exit_choice}" quits Claude Code' if exit_choice else ""
        self.waiting_message = (
            f"Claude Code is asking in its terminal whether to add {subject} to this "
            f"session. Omnigent won't answer for you: open the terminal and choose "
            f"{choices}. Your message will be sent once you answer{unless_exit}."
        )


class ClaudeInputBoxOccupied(ClaudeTerminalDialog):
    """
    Claude Code's input box stayed in a mode the reclaim could not leave.

    Shell mode, the prompt-history search and a draft taller than the pane
    keep the box until the person leaves them in the embedded terminal.
    Nothing was typed, so the input can still go once the box is free.

    :param message: Human-readable failure text.
    :param surface: What kept the box, e.g. ``"shell mode"``.
    """

    code = "claude_input_box_occupied"

    def __init__(self, message: str, *, surface: str) -> None:
        super().__init__(message)
        self.surface = surface


class ClaudeSignInPending(RuntimeError):
    """
    Claude Code's terminal is parked on a launcher sign-in prompt.

    A wrapper in front of the ``claude`` binary printed an address to open
    (often with a device code) and is waiting for the person to sign in.
    Like :class:`ClaudeTerminalDialog` this is deliberately not a
    :class:`ClaudePromptTimeout`: the pane is alive and the sign-in is
    finished from the card's link, so delivery handlers must not reap it.

    :param message: Human-readable failure text.
    :param title: Card headline, e.g.
        ``"Claude Code can't start until you sign in to Databricks"``.
    :param remediation: The link (and code) to open, phrased as the next step.
    """

    code = "databricks_sign_in_pending"

    def __init__(self, message: str, *, title: str, remediation: str) -> None:
        super().__init__(message)
        self.title = title
        self.remediation = remediation


class ClaudeInjectionCancelled(RuntimeError):
    """The caller cancelled delivery before the injection worker finished."""


class ClaudeUserPromptPending(RuntimeError):
    """
    A native question or permission prompt must be answered before injection.

    :param message: Human-readable refusal.
    :param nothing_typed: Whether the refusal came before any keystroke reached
        the pane, so the same delivery can run again once the prompt is answered.
    """

    code = "claude_prompt_pending"

    def __init__(self, message: str, *, nothing_typed: bool = False) -> None:
        super().__init__(message)
        self.nothing_typed = nothing_typed


class ClaudeMessageNotAccepted(RuntimeError):
    """The submitted draft remained in Claude's input box until the deadline."""

    code = "claude_message_not_accepted"


class ClaudeComposerNotCleared(ClaudeMessageNotAccepted):
    """A draft left in Claude's input box could not be cleared, so nothing was sent."""

    code = "claude_composer_not_cleared"


class ClaudeSubmitBlockedUnconfirmed(RuntimeError):
    """A fresh matching native refusal stops retries without proving web ownership."""


@contextlib.contextmanager
def cancellable_injection(cancel_event: threading.Event) -> Iterator[None]:
    """Bind a cancellation flag inherited by this delivery's ``asyncio.to_thread`` worker."""
    token = _INJECTION_CANCEL_EVENT.set(cancel_event)
    try:
        yield
    finally:
        _INJECTION_CANCEL_EVENT.reset(token)


def _check_injection_cancelled() -> None:
    cancel_event = _INJECTION_CANCEL_EVENT.get()
    if cancel_event is not None and cancel_event.is_set():
        raise ClaudeInjectionCancelled("Claude Code message delivery was cancelled")


class TmuxSessionNotAdvertised(RuntimeError):
    """The bridge's tmux target was not advertised before the deadline."""

    code = "claude_terminal_not_advertised"


def _absolute_syntactic_path(path: Path) -> Path:
    """
    Return an absolute path without following symlinks.

    Security validation needs to inspect symlinked ancestors with
    ``lstat``. ``Path.resolve`` would follow an existing symlink before
    that inspection, so this helper only expands ``~`` and normalizes
    ``.`` / ``..`` components.

    :param path: Path to normalize, e.g. ``Path("~/.omnigent/x")``.
    :returns: Absolute path with syntactic normalization applied.
    """
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _under_claude_native_root(bridge_dir: Path) -> bool:
    """
    Whether a bridge directory lies under the Claude-native bridge root.

    :param bridge_dir: Bridge directory path, e.g. ``Path("/tmp/omnigent-501/claude-native/abc")``.
    :returns: ``True`` for a directory below ``_BRIDGE_ROOT``.
    """
    return _absolute_syntactic_path(bridge_dir).is_relative_to(
        _absolute_syntactic_path(_BRIDGE_ROOT)
    )


def _trusted_parent_for_bridge_dir(target: Path) -> Path:
    """
    Return the trusted parent for an allowed bridge directory.

    Claude-native files live below the uid-scoped temp bridge root.
    Codex-, Pi-, Cursor-, Qwen-, Hermes-, Antigravity-, and OpenCode-native reuse
    the relay/MCP implementation but keep bridge files below their own bridge roots.
    All roots use the same owner-only ancestor validation; only the trusted
    anchor differs.

    :param target: Normalized bridge directory path being created or validated,
        e.g. ``Path("/tmp/omnigent-501/claude-native/abc")``.
    :returns: Absolute parent at which ancestor validation stops, e.g.
        ``Path("/tmp")``.
    :raises RuntimeError: If ``target`` is not below a known bridge root.
    """
    claude_root = _absolute_syntactic_path(_BRIDGE_ROOT)
    if target.is_relative_to(claude_root):
        return _absolute_syntactic_path(_TRUSTED_PARENT)

    from omnigent.harnesses.codex_native.bridge import bridge_root

    codex_root = _absolute_syntactic_path(bridge_root())
    if target.is_relative_to(codex_root):
        # In production, trust $HOME and validate/chmod the two bridge-owned
        # directories below it: .omnigent and codex-native. In tests, the
        # monkeypatched root may not use that shape, so trust the direct parent.
        trusted_parent = codex_root.parent
        if codex_root.name == "codex-native" and codex_root.parent.name == ".omnigent":
            trusted_parent = codex_root.parent.parent
        return _absolute_syntactic_path(trusted_parent)

    from omnigent.harnesses.pi_native.bridge import bridge_root as pi_bridge_root

    pi_root = _absolute_syntactic_path(pi_bridge_root())
    if target.is_relative_to(pi_root):
        # Pi-native uses the same $HOME/.omnigent/<harness>-native layout as
        # Codex-native. Trust $HOME in production, while allowing tests to
        # monkeypatch the bridge root to a different shape.
        trusted_parent = pi_root.parent
        if pi_root.name == "pi-native" and pi_root.parent.name == ".omnigent":
            trusted_parent = pi_root.parent.parent
        return _absolute_syntactic_path(trusted_parent)

    from omnigent.harnesses.cursor_native.bridge import bridge_root as cursor_bridge_root

    cursor_root = _absolute_syntactic_path(cursor_bridge_root())
    if target.is_relative_to(cursor_root):
        return _absolute_syntactic_path(cursor_root.parent.parent)

    from omnigent.harnesses.devin_native.bridge import bridge_root as devin_bridge_root

    devin_root = _absolute_syntactic_path(devin_bridge_root())
    if target.is_relative_to(devin_root):
        # Same shape as cursor-native ($TMPDIR/omnigent-<uid>/devin-native): trust
        # the uid-scoped temp dir's parent and validate/chmod the two
        # bridge-owned directories below it.
        return _absolute_syntactic_path(devin_root.parent.parent)

    from omnigent.harnesses.antigravity_native.bridge import bridge_root as antigravity_bridge_root

    # antigravity-native keeps its bridge files below ``~/.omnigent/antigravity-native``,
    # the same ``$HOME/.omnigent/<harness>-native`` shape codex uses, so apply the
    # identical anchor logic: in production trust ``$HOME`` and validate/chmod the
    # two bridge-owned dirs below it (``.omnigent`` and ``antigravity-native``); in
    # tests the monkeypatched root may differ, so trust the direct parent.
    antigravity_root = _absolute_syntactic_path(antigravity_bridge_root())
    if target.is_relative_to(antigravity_root):
        trusted_parent = antigravity_root.parent
        if (
            antigravity_root.name == "antigravity-native"
            and antigravity_root.parent.name == ".omnigent"
        ):
            trusted_parent = antigravity_root.parent.parent
        return _absolute_syntactic_path(trusted_parent)

    from omnigent.harnesses.qwen_native.bridge import bridge_root as qwen_bridge_root

    qwen_root = _absolute_syntactic_path(qwen_bridge_root())
    if target.is_relative_to(qwen_root):
        # Same shape as cursor-native ($TMPDIR/omnigent-<uid>/qwen-native): trust
        # the uid-scoped temp dir's parent and validate/chmod the two
        # bridge-owned directories below it.
        return _absolute_syntactic_path(qwen_root.parent.parent)

    from omnigent.harnesses.hermes_native.bridge import bridge_root as hermes_bridge_root

    hermes_root = _absolute_syntactic_path(hermes_bridge_root())
    if target.is_relative_to(hermes_root):
        # Same shape as cursor-native ($TMPDIR/omnigent-<uid>/hermes-native): trust
        # the uid-scoped temp dir's parent and validate/chmod the two
        # bridge-owned directories below it.
        return _absolute_syntactic_path(hermes_root.parent.parent)

    from omnigent.harnesses.opencode_native.bridge import bridge_root as opencode_bridge_root

    # opencode-native keeps its bridge files below ``<data dir>/opencode-native``.
    # With the default ``~/.omnigent`` data dir, trust ``$HOME`` and validate/chmod
    # ``.omnigent`` and ``opencode-native`` (the codex/antigravity shape); with a
    # custom ``OMNIGENT_DATA_DIR`` or a test root, trust the direct parent.
    opencode_root = _absolute_syntactic_path(opencode_bridge_root())
    if target.is_relative_to(opencode_root):
        trusted_parent = opencode_root.parent
        if opencode_root.name == "opencode-native" and opencode_root.parent.name == ".omnigent":
            trusted_parent = opencode_root.parent.parent
        return _absolute_syntactic_path(trusted_parent)

    kiro_root = _absolute_syntactic_path(kiro_bridge.bridge_root())
    if target.is_relative_to(kiro_root):
        # Same shape as cursor-native ($TMPDIR/omnigent-<uid>/kiro-native): trust
        # the uid-scoped temp dir's parent and validate/chmod the two
        # bridge-owned directories below it.
        return _absolute_syntactic_path(kiro_root.parent.parent)

    # Headless ACP harnesses (acp / goose / qwen) put their Omnigent-MCP relay
    # bridge below ``$TMPDIR/omnigent-<uid>/acp-mcp`` (same uid-scoped shape as
    # cursor/qwen/hermes-native), so trust the uid-scoped temp dir's parent.
    acp_root = _absolute_syntactic_path(acp_mcp_bridge_root())
    if target.is_relative_to(acp_root):
        return _absolute_syntactic_path(acp_root.parent.parent)

    # The subagent router's per-session dirs sit beside the native bridges
    # ($TMPDIR/omnigent-<uid>/subagent-router), so trust the same parent.
    router_root = _absolute_syntactic_path(subagent_router_bridge_root())
    if target.is_relative_to(router_root):
        return _absolute_syntactic_path(router_root.parent.parent)

    # A sandboxed helper may only read the TMPDIR the runner pinned for it, and the
    # bridge the runner prepared sits in that root's uid-scoped tree.
    pinned = _pinned_temp_parent()
    if pinned is not None and target.is_relative_to(pinned / f"omnigent-{stable_user_id()}"):
        return pinned

    raise RuntimeError(
        f"bridge dir {target!s} is not under an allowed bridge root "
        f"({claude_root!s}, {codex_root!s}, {pi_root!s}, {cursor_root!s}, "
        f"{devin_root!s}, {antigravity_root!s}, {qwen_root!s}, {hermes_root!s}, "
        f"{opencode_root!s}, {kiro_root!s}, {acp_root!s}, {router_root!s})"
    )


@dataclass(frozen=True)
class ClaudeTranscriptItem:
    """
    One Omnigent conversation item parsed from Claude's JSONL log.

    :param source_id: Stable idempotency key derived from the Claude
        transcript record UUID and content block position, e.g.
        ``"747e:0:function_call"``.
    :param item_type: Omnigent conversation item type, e.g.
        ``"message"`` or ``"function_call"``.
    :param data: Item payload shaped like ``SessionEventInput.data``.
    :param response_id: Synthetic response id used to group the
        Claude turn in AP/web UI rendering.
    :param is_compact_summary: ``True`` when this item was parsed from a
        Claude ``isCompactSummary: true`` user record — the continuation
        summary Claude writes immediately after it compacts its own
        context. The forwarder uses this flag to persist a durable
        Omnigent compaction boundary (see
        :func:`omnigent.harnesses.claude_native.forwarder._forward_available_items`)
        instead of rendering the summary as a user bubble. Defaults to
        ``False`` for every ordinary transcript item.
    :param is_compact_noop: ``True`` when this item was parsed from the
        ``<local-command-stdout>`` record Claude writes when it declines a
        ``/compact`` (e.g. "Not enough messages to compact."). No real
        compaction runs, so no ``isCompactSummary`` / ``SessionStart
        source=compact`` completion signal follows; the forwarder uses this
        flag to dismiss the stranded "Compacting…" spinner. Never rendered
        as a bubble. Defaults to ``False``.
    :param subagent_return_id: Claude's native task id for an explicit
        handback; transported separately from model-visible message content.
    :param agent_message_candidate: Unproven team-shaped user text; the server
        must correlate it by text without draining unrelated pending input.
    :param failure_context: Explicit API-error evidence for diagnostic logging;
        kept outside model-visible conversation content.
    """

    source_id: str
    item_type: str
    data: _JsonObject
    response_id: str
    is_compact_summary: bool = False
    is_compact_noop: bool = False
    subagent_return_id: str | None = None
    agent_message_candidate: bool = False
    failure_context: FailureContext | None = None

    transcript_path: str | None = field(default=None, compare=False)
    transcript_offset: int | None = field(default=None, compare=False)


@dataclass(frozen=True)
class TranscriptRecordItems:
    """Parsed items and durable cursor for one complete JSONL record.

    ``next_byte_offset`` is safe to persist only after every item in
    ``items`` has been accepted by the server. Records that produce no visible
    items are included so a forwarder can advance past them without rescanning.
    """

    next_byte_offset: int
    items: tuple[ClaudeTranscriptItem, ...]


@dataclass(frozen=True)
class TranscriptReadResult:
    """
    Result of reading Claude transcript JSONL records.

    :param line_cursor: Count of complete newline-terminated records
        consumed from the transcript, e.g. ``12``.
    :param byte_offset: Byte offset immediately after the last
        complete record consumed, e.g. ``4096``. A partial trailing
        line is not included.
    :param current_response_id: Response id for a Claude assistant
        turn that remains active across polls.
    :param items: Parsed Omnigent conversation items from the
        complete records after the caller's cursor.
    :param latest_usage: Token-usage from the most recent assistant
        entry with a ``message.usage`` block. Keys: ``context_tokens``,
        ``input_tokens``, ``output_tokens``. ``None`` when no such
        entry was scanned.
    :param latest_model: ``message.model`` from the most recent
        assistant entry, or ``None``.
    :param latest_custom_title: ``customTitle`` from the most recent
        ``custom-title`` record — the explicit title a ``/rename`` typed
        in the Claude Code pane writes. ``None`` when no such record was
        scanned. Claude's own auto-generated ``aiTitle`` is deliberately
        not surfaced here; Omnigent titles unnamed sessions itself.
    :param record_items: Parsed items grouped by their complete source JSONL
        record, with the byte offset immediately after each record. Native
        child-transcript batching uses these boundaries for partial checkpoints.
    :param stop_hook_feedback_at: Unix time of the latest ``Stop hook feedback``
        prompt in the batch, which Claude writes when a Stop hook blocks the stop.
    :param undecodable_records: Complete lines the read couldn't decode to a
        JSON object with a string type, e.g. ``1``.
    :param invalid_utf8_records: Complete lines that aren't valid UTF-8, e.g. ``0``.
    :param dropped_trailing_record: True when the file ends in a record without its
        newline, which this read did not consume.
    :param os_error: The error from opening the transcript, when it couldn't be
        opened; nothing above was read then.
    """

    line_cursor: int
    byte_offset: int
    current_response_id: str | None
    items: list[ClaudeTranscriptItem]
    latest_usage: dict[str, int] | None = None
    latest_model: str | None = None
    latest_custom_title: str | None = None
    record_items: tuple[TranscriptRecordItems, ...] = ()
    stop_hook_feedback_at: float | None = None
    # Records the read consumed but couldn't use: a line that isn't a JSON object, or
    # whose type isn't a string.
    undecodable_records: int = 0
    # Complete lines that aren't valid UTF-8.
    invalid_utf8_records: int = 0
    # A trailing record without its newline, which this read leaves for a later poll.
    dropped_trailing_record: bool = False
    # The transcript couldn't be opened, so nothing above was read.
    os_error: OSError | None = None
    # The byte limit ended the read before the transcript's end, at ``byte_offset``.
    byte_limit_reached: bool = False


@dataclass(frozen=True)
class ClaudeHookRecord:
    """
    One complete hook JSONL record read from ``hooks.jsonl``.

    :param event_cursor: Count of complete hook records consumed
        through this record, e.g. ``3``.
    :param byte_offset: Byte offset immediately after this complete
        record, e.g. ``512``.
    :param recorded_at: Unix timestamp for when the hook was recorded,
        e.g. ``1779922393.222``. ``None`` when the envelope did not
        carry a numeric timestamp.
    :param event_name: Claude hook event name, e.g. ``"Stop"``.
        ``None`` means the line was complete but malformed or did not
        contain a usable event name; the durable cursor may still
        advance past it.
    :param source: Claude ``SessionStart`` source, e.g. ``"clear"``,
        or ``None`` for hook records without a source field.
    :param model: Model a ``SessionStart`` hook reports the session starting
        on, e.g. ``"claude-opus-4-8[1m]"``. ``None`` for other events or
        when absent.
    :param claude_session_id: Claude-native session uuid from the hook
        payload, e.g. ``"a1b2c3d4-1234-5678-9abc-def012345678"``,
        or ``None`` when absent.
    :param transcript_path: Claude transcript path from the hook
        payload, e.g. ``"/home/user/.claude/projects/x/session.jsonl"``,
        or ``None`` when absent.
    :param agent_id: Claude subagent id from the hook payload, e.g.
        ``"a4892977eed616593"``. Claude Code sets it only for hooks fired
        inside a subagent; ``None`` for the parent process.
    :param previous_claude_session_id: Claude session id that was
        active immediately before this hook, e.g.
        ``"a1b2c3d4-1234-5678-9abc-def012345678"``, or ``None``
        when the hook did not capture one.
    :param claude_session_was_seen: Whether the incoming Claude
        session id had already been observed before this hook was
        recorded. ``None`` means the hook did not capture that
        context.
    :param clear_rotated_to: Omnigent session id created synchronously by the
        hook for ``SessionStart source=clear``, e.g. ``"conv_new"``,
        or ``None`` when the background forwarder should rotate.
    :param fork_detected: Whether the hook identified this record as a
        Claude branch/fork transition before recording it. The
        background forwarder uses this annotation because state.json
        already points at the new Claude session by the time it reads
        hooks.jsonl.
    :param fork_rotated_to: Omnigent session id created synchronously by the
        hook for a Claude branch/fork transition, e.g. ``"conv_fork"``,
        or ``None`` when the background forwarder should fork.
    :param todos: Updated todo list from a ``PostToolUse``/``TodoWrite``
        hook event, e.g.
        ``[{"content": "Write tests", "status": "in_progress",
        "activeForm": "Writing tests"}]``. ``None`` for all other events.
    :param task_id: Native task id from a ``TaskCreated``,
        ``TaskCompleted``, or ``PostToolUse``/``TaskUpdate`` hook event,
        e.g. ``"1"``. ``None`` for all other events.
    :param task_subject: Human-readable task subject from a
        ``TaskCreated`` hook event, e.g. ``"Create folder 'abc'"``.
        ``None`` for all other events.
    :param task_status: Task status from a ``TaskCreated`` (``"pending"``),
        ``TaskCompleted`` (``"completed"``), or
        ``PostToolUse``/``TaskUpdate`` event (``"in_progress"`` or
        ``"completed"``). ``None`` for all other events.
    :param background_task_count: Number of background tasks still running
        when a ``Stop`` hook fires — entries in the payload's
        ``background_tasks`` array whose per-task ``status`` is not terminal
        (see :data:`_TERMINAL_BACKGROUND_TASK_STATUSES`). ``0`` for all other
        events or when absent.
    :param background_tasks: Display detail for those still-running shells —
        the ``id``/``type``/``status``/``description``/``command`` fields from
        each counted entry (see :func:`_normalize_background_task`), so the UI
        can name them. ``None`` for non-``Stop`` events, when the array is
        absent, or when no counted entry carried a usable field.
    :param failure_category: ``StopFailure`` error category, e.g.
        ``"rate_limit"``. ``None`` for other events or when absent.
    :param failure_message: ``StopFailure`` raw API error detail from the
        payload's ``error_details`` field, e.g.
        ``"prompt is too long: 120000 tokens (limit 100000)"``. ``None`` when absent.
    :param failure_context: Structured evidence supplied by this hook record.
    :param completion_output: Authoritative ``Stop`` reply, including an empty
        reply. ``None`` when absent or malformed; never truncated here.
    """

    event_cursor: int
    byte_offset: int
    event_name: str | None
    recorded_at: float | None = None
    source: str | None = None
    model: str | None = None
    claude_session_id: str | None = None
    transcript_path: Path | None = None
    agent_id: str | None = None
    previous_claude_session_id: str | None = None
    claude_session_was_seen: bool | None = None
    clear_rotated_to: str | None = None
    fork_detected: bool = False
    fork_rotated_to: str | None = None
    todos: list[_JsonObject] | None = None
    task_id: str | None = None
    task_subject: str | None = None
    task_status: str | None = None
    background_task_count: int = 0
    background_tasks: list[_JsonObject] | None = None
    background_task_summary: str = "absent"
    failure_category: str | None = None
    failure_message: str | None = None
    failure_context: FailureContext | None = None
    completion_output: str | None = None
    completion_anchor: int | None = None


@dataclass(frozen=True)
class HookReadResult:
    """
    Result of reading Claude hook JSONL records.

    :param event_cursor: Count of complete hook records consumed.
    :param byte_offset: Byte offset immediately after the last
        complete hook record consumed. A partial trailing line is not
        included.
    :param records: Complete hook records after the caller's cursor.
    """

    event_cursor: int
    byte_offset: int
    records: list[ClaudeHookRecord]


@dataclass(frozen=True)
class _JsonlRecord:
    """
    One complete newline-terminated JSONL record.

    :param line_number: One-based line number relative to the reader's
        line cursor, e.g. ``5``.
    :param byte_offset: Byte offset where the record starts.
    :param next_byte_offset: Byte offset immediately after the
        newline-terminated record.
    :param text: UTF-8 decoded JSONL text including the trailing
        newline, or ``None`` when the complete record was not valid
        UTF-8 and should advance cursors without being parsed.
    """

    line_number: int
    byte_offset: int
    next_byte_offset: int
    text: str | None


@dataclass(frozen=True)
class _JsonlReadResult:
    """
    Complete-record read result for an append-only JSONL file.

    :param line_cursor: Count of complete records consumed.
    :param byte_offset: Byte offset after the last complete record.
    :param records: Complete records read after the requested byte
        offset.
    """

    line_cursor: int
    byte_offset: int
    records: list[_JsonlRecord]
    dropped_trailing_record: bool = False
    # The file couldn't be opened, so ``records`` is empty.
    os_error: OSError | None = None
    # The byte limit ended the read before a record that would have passed it.
    byte_limit_reached: bool = False
    # The file was shorter than the requested offset or failed its resume check,
    # so the read began at byte 0.
    restarted: bool = False
    # With a resume check, the bytes before ``byte_offset`` for the next read's check.
    tail: bytes = b""


@dataclass(frozen=True)
class ClaudeMessageDelta:
    """
    One streamed assistant-text chunk recorded by the MessageDisplay hook.

    Written to ``<bridge_dir>/message_deltas.jsonl`` by
    :mod:`omnigent.harnesses.claude_native.message_display_hook` and read back by
    the transcript forwarder to publish ``response.output_text.delta``
    events.

    :param message_id: Claude's stable per-assistant-message id, e.g.
        ``"2ca51d97-2f0f-493a-aed7-85a5b56c5747"``. Used by the web UI
        to scope the in-flight buffer for one message; it does NOT
        appear in the transcript JSONL, so the final item is correlated
        positionally rather than by this id.
    :param index: 0-based chunk order within the message, e.g. ``3``.
    :param final: ``True`` on the last chunk of the message.
    :param delta: Incremental text for this chunk, e.g.
        ``"Pour in the wine"``. Disjoint from other chunks' text.
    """

    message_id: str
    index: int
    final: bool
    delta: str


@dataclass(frozen=True)
class MessageDeltaReadResult:
    """
    Complete-record read result for the message-deltas JSONL file.

    :param byte_offset: Byte offset after the last complete record, to
        be persisted and passed to the next read so tailing resumes
        without re-reading.
    :param deltas: Parsed deltas appended after the requested offset,
        in file (append) order.
    """

    byte_offset: int
    deltas: list[ClaudeMessageDelta]


def read_message_deltas_from_offset(
    bridge_dir: Path,
    byte_offset: int,
) -> MessageDeltaReadResult:
    """
    Read assistant-text deltas appended after a byte offset.

    Only complete newline-terminated records are returned; a partial
    trailing record leaves the byte offset unchanged so the next poll
    retries it once the hook finishes the append. Records that fail to
    parse into a well-formed :class:`ClaudeMessageDelta` are skipped (the
    byte offset still advances past them) — a malformed line must not
    wedge the tail.

    :param bridge_dir: Bridge directory path.
    :param byte_offset: Byte offset already consumed, e.g. ``2048``.
    :returns: Parsed deltas plus the updated byte offset.
    """
    read_result = _read_complete_jsonl_records(
        bridge_dir / MESSAGE_DELTAS_FILE,
        byte_offset=byte_offset,
        start_line=0,
    )
    deltas: list[ClaudeMessageDelta] = []
    for record in read_result.records:
        delta = _message_delta_from_jsonl_text(record.text)
        if delta is not None:
            deltas.append(delta)
    return MessageDeltaReadResult(
        byte_offset=read_result.byte_offset,
        deltas=deltas,
    )


def _message_delta_from_jsonl_text(text: str | None) -> ClaudeMessageDelta | None:
    """
    Parse one deltas-file line into a :class:`ClaudeMessageDelta`.

    :param text: Raw JSONL line text, or ``None`` when the record bytes
        were not valid UTF-8.
    :returns: Parsed delta, or ``None`` when the line is malformed or
        lacks the required ``message_id``/``delta`` fields.
    """
    if not text:
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    message_id = payload.get("message_id")
    delta = payload.get("delta")
    index = payload.get("index")
    if not isinstance(message_id, str) or not message_id:
        return None
    if not isinstance(delta, str):
        return None
    # ``bool`` is an ``int`` subclass — exclude it so a stray ``true``
    # index is rejected rather than silently coerced to 0/1.
    if not isinstance(index, int) or isinstance(index, bool):
        return None
    return ClaudeMessageDelta(
        message_id=message_id,
        index=index,
        final=bool(payload.get("final")),
        delta=delta,
    )


def _http_server_host_port(httpd: ThreadingHTTPServer) -> tuple[str, int]:
    """Return the IPv4 address shape requested by local bridge servers."""
    return cast(tuple[str, int], httpd.server_address)


def _routable_local_address() -> str | None:
    """Return this host's routable IPv4 source address, or ``None``.

    Uses the UDP-connect trick: no packet is sent; the kernel just reports
    the source address it would pick to reach a routable destination
    (TEST-NET-1 here, never actually contacted). Hosts without a routable
    interface (or without a default route) return ``None``.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 80))
            address = str(probe.getsockname()[0])
        parsed = ipaddress.ip_address(address)
    except (OSError, ValueError):
        return None
    if parsed.is_loopback or parsed.is_link_local or parsed.is_unspecified:
        return None
    return address


def _bridge_bind_hosts() -> tuple[str, str]:
    """Return ``(bind_host, advertised_host)`` for bridge HTTP servers.

    Defaults to loopback (``127.0.0.1``) so the servers stay off every other
    interface on an ordinary host. :data:`BRIDGE_BIND_HOST_ENV_VAR` opts into
    a different posture: ``0.0.0.0`` binds all interfaces and advertises the
    host's routable address (falling back to loopback when none exists) —
    the setting an SSRF-hardened sandbox integrator uses, since such a
    sandbox denies the loopback default unconditionally. Any other value
    pins that exact host for both bind and advertisement.
    """
    override = os.environ.get(BRIDGE_BIND_HOST_ENV_VAR, "").strip()
    if not override:
        return "127.0.0.1", "127.0.0.1"
    if override != "0.0.0.0":
        return override, override
    return "0.0.0.0", _routable_local_address() or "127.0.0.1"


def _bridge_port_pool() -> tuple[int, ...]:
    """Return candidate bridge server ports: env override or the stable pool.

    :data:`BRIDGE_PORT_POOL_ENV_VAR` accepts comma-separated ports and
    inclusive ``start-end`` ranges, e.g. ``"28700-28703,29000"``. Malformed
    values fall back to :data:`DEFAULT_BRIDGE_PORT_POOL`.
    """
    raw = os.environ.get(BRIDGE_PORT_POOL_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_BRIDGE_PORT_POOL
    ports: list[int] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        start_text, _, end_text = entry.partition("-")
        try:
            start = int(start_text)
            end = int(end_text) if end_text else start
        except ValueError:
            return DEFAULT_BRIDGE_PORT_POOL
        if not 0 < start <= end <= 65535:
            return DEFAULT_BRIDGE_PORT_POOL
        ports.extend(range(start, end + 1))
    return tuple(ports) if ports else DEFAULT_BRIDGE_PORT_POOL


def _start_bridge_http_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[ThreadingHTTPServer, str]:
    """Bind a bridge HTTP server and return it with its advertised base URL.

    Tries each pool port in order (skipping ports already bound by other
    bridge servers or unrelated processes), then falls back to an
    OS-assigned port so local use never fails when the pool is exhausted —
    though a sandbox allowlisting only the pool cannot reach that fallback.
    """
    bind_host, advertised_host = _bridge_bind_hosts()
    httpd: ThreadingHTTPServer | None = None
    for port in _bridge_port_pool():
        try:
            httpd = ThreadingHTTPServer((bind_host, port), handler_cls)
        except OSError:
            continue
        break
    if httpd is None:
        httpd = ThreadingHTTPServer((bind_host, 0), handler_cls)
    _, port = _http_server_host_port(httpd)
    return httpd, f"http://{advertised_host}:{port}"


class ClaudeNativeToolRelay:
    """
    HTTP relay for Claude MCP tool calls, scoped to its caller's lifetime.

    Claude's MCP helper process calls the relay synchronously when Claude
    Code invokes a relayed Omnigent tool; the relay forwards the call
    into the ``tool_executor`` callback supplied at start, which dispatches
    it on the runner event loop (e.g. through the Omnigent REST API).

    Callers choose the lifetime and call :meth:`close` when it ends. The
    comment-tool relay (``list_comments`` / ``update_comment``) is
    session-scoped — started when the Claude terminal launches and closed
    on session delete — whereas a per-turn caller would start and close it
    within one turn.

    :param bridge_dir: Bridge directory containing
        ``tool_relay.json``, e.g. ``/tmp/omnigent/claude-native/x``.
    :param httpd: Started HTTP server for tool calls.
    :param advertised_url: Base URL written to ``tool_relay.json``; it
        identifies this relay's advertisement on close.
    """

    def __init__(
        self,
        *,
        bridge_dir: Path,
        httpd: ThreadingHTTPServer,
        advertised_url: str,
        relay_info: _JsonObject,
        tool_executor: ToolExecutor,
        closed: threading.Event,
        managed_memory_tools: frozenset[str],
    ) -> None:
        """
        Initialize the relay handle.

        :param bridge_dir: Bridge directory containing the relay
            advertisement, e.g. ``Path("/tmp/omnigent/...")``.
        :param httpd: Started HTTP server for tool calls.
        :param advertised_url: Base URL advertised in ``tool_relay.json``.
        :param relay_info: Current relay advertisement, including its stable token.
        :param tool_executor: Callback for the current tool surface.
        :returns: None.
        """
        self._bridge_dir = bridge_dir
        self._httpd = httpd
        self._advertised_url = advertised_url
        self._relay_info = relay_info
        # Held in memory, not re-read from tool_relay.json: the bridge dir is
        # writable by the session user, so editing the file must not widen
        # what the relay runs.
        self._advertised_tool_names = _relay_info_tool_names(relay_info)
        self._tool_executor = tool_executor
        self._closed = closed
        self._managed_memory_tools = managed_memory_tools

    def update_tools(
        self,
        tools: list[_JsonObject],
        tool_executor: ToolExecutor,
        *,
        managed_memory_tools: frozenset[str] = frozenset(),
    ) -> None:
        """Refresh tools on the owning event loop without changing cached relay credentials.

        :param tools: Replacement tool schemas.
        :param tool_executor: Callback dispatching against the updated spec.
        """
        relay_info = {
            **self._relay_info,
            "tools": _normalize_relay_tool_specs(tools, managed_memory_tools),
            "updated_at": time.time(),
        }
        _write_json_file(self._bridge_dir / _TOOL_RELAY_FILE, relay_info)
        self._relay_info = relay_info
        self._managed_memory_tools = managed_memory_tools
        self._advertised_tool_names = _relay_info_tool_names(relay_info)
        self._tool_executor = tool_executor

    def close(self) -> None:
        """
        Stop the relay's HTTP server and remove its advertisement file.

        Only unlinks ``tool_relay.json`` when it still advertises *this*
        relay (its ``url`` matches this server's bound address). Sessions
        that fork/clear/resume keep the same ``bridge_id`` — hence the same
        bridge dir and relay file — so a newer session's relay may have
        overwritten the file with its own address. Unlinking unconditionally
        would delete the still-active session's advertisement and make its
        comment tools vanish. The HTTP server is always shut down (it is this
        relay's own socket).

        :returns: None.
        """
        relay_file = self._bridge_dir / _TOOL_RELAY_FILE
        # A newer relay that overwrote the file advertises a different url
        # (this relay's socket is still bound, so its port is unique), so the
        # file is left for that relay to own.
        if _read_json_file(relay_file).get("url") == self._advertised_url:
            with contextlib.suppress(FileNotFoundError):
                relay_file.unlink()
        self._closed.set()
        self._httpd.shutdown()
        self._httpd.server_close()


def _relay_info_tool_names(relay_info: _JsonObject) -> frozenset[str]:
    """
    Return the tool names listed in a relay advertisement.

    :param relay_info: Relay advertisement, e.g.
        ``{"tools": [{"name": "list_comments", ...}]}``.
    :returns: Listed names, e.g. ``frozenset({"list_comments"})``.
    """
    tools = relay_info.get("tools")
    if not isinstance(tools, list):
        return frozenset()
    return frozenset(
        name
        for name in (tool.get("name") for tool in tools if isinstance(tool, dict))
        if isinstance(name, str) and name
    )


def _ensure_secure_dir(target: Path) -> None:
    """
    Create or validate ``target`` as an owner-only directory chain.

    ``Path.mkdir(mode=0o700, parents=True, exist_ok=True)`` only applies
    the mode to the leaf and silently trusts any pre-existing ancestor.
    On a shared host, an attacker could pre-create
    ``/tmp/omnigent-<UID>`` (Claude-native), ``~/.omnigent``
    (Codex-native), or a deeper ancestor as a symlink — or as a 0o777
    directory — and redirect the bridge tree (which stores bearer
    tokens in JSON files).

    This helper resolves the trusted parent for ``target`` and walks
    each ancestor from that trusted parent down to ``target``,
    creating new ones with mode 0o700 and rejecting any existing
    ancestor that is a symlink, not a directory, owned by a different
    uid, or has group/other permission bits set where POSIX uid/mode
    semantics are available. Wrong-but-repairable POSIX modes on dirs we own
    are reset to 0o700. On Windows, where Python exposes no POSIX uid/mode
    ownership model, directory protection relies on the OS ACLs instead.

    :param target: Final bridge directory path to ensure, e.g.
        ``Path("/tmp/omnigent-501/claude-native/abc")``.
    :raises RuntimeError: If validation fails for any ancestor.
    """
    target = _absolute_syntactic_path(target)
    trusted_parent = _trusted_parent_for_bridge_dir(target)
    ancestors: list[Path] = []
    cur = target
    while cur != trusted_parent and cur != cur.parent:
        ancestors.append(cur)
        cur = cur.parent
    if cur != trusted_parent:
        raise RuntimeError(f"bridge dir {target!s} is not under trusted parent {trusted_parent!s}")
    ancestors.reverse()
    getuid = getattr(os, "getuid", None)
    my_uid = getuid() if getuid is not None else None
    for ancestor in ancestors:
        _ensure_private_dir(ancestor, my_uid)


def _ensure_private_dir(path: Path, my_uid: int | None) -> None:
    """
    Create ``path`` as a 0o700 directory, or validate an existing one.

    :param path: Directory that must be owner-only, e.g. one bridge ancestor
        or the harness socket root.
    :param my_uid: Current uid, or ``None`` where POSIX ownership does not
        apply (Windows), which skips the owner and mode checks.
    :raises RuntimeError: If ``path`` exists as a symlink, a non-directory,
        or a directory owned by another uid.
    """
    try:
        os.mkdir(path, mode=0o700)
        return
    except FileExistsError:
        pass
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"refusing to use {path!s}: is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"refusing to use {path!s}: not a directory")
    if my_uid is not None and st.st_uid != my_uid:
        raise RuntimeError(
            f"refusing to use {path!s}: owned by uid {st.st_uid}, not current user ({my_uid})"
        )
    if my_uid is not None and (st.st_mode & 0o077) != 0:
        os.chmod(path, 0o700)


def ensure_secure_dir(target: Path) -> None:
    """Public alias for :func:`_ensure_secure_dir`.

    The subagent router (``omnigent.runner.subagent_routing``) writes a
    bearer-token advertisement under its own uid-scoped temp root and needs
    the same ancestor hardening the bridges use.

    :param target: Directory path to ensure, e.g. a router advertisement dir.
    :raises RuntimeError: If validation fails for any ancestor.
    """
    _ensure_secure_dir(target)


def subagent_router_bridge_root() -> Path:
    """Root for the subagent router's own advertisement directories.

    Shares the uid-scoped temp parent with claude-native
    (``$TMPDIR/omnigent-<uid>/subagent-router``) so per-session router dirs
    pass the :func:`_trusted_parent_for_bridge_dir` secure-root check.

    :returns: The subagent-router root directory (not created here).
    """
    return _BRIDGE_ROOT_PARENT / "subagent-router"


def acp_mcp_bridge_root() -> Path:
    """Bridge root for the headless ACP harnesses' Omnigent-MCP relay.

    Shares the uid-scoped temp parent with claude-native
    (``$TMPDIR/omnigent-<uid>/acp-mcp``). Used by the acp / goose / qwen
    executors' ``OmnigentAcpMcp`` relay so ``serve-mcp``'s bridge dir passes the
    :func:`_trusted_parent_for_bridge_dir` secure-root check.

    :returns: The ACP-MCP bridge root directory (not created here).
    """
    return _BRIDGE_ROOT_PARENT / "acp-mcp"


def prepare_acp_mcp_bridge_dir() -> Path:
    """Create a fresh, secure per-relay bridge dir for an ACP harness or claude-sdk.

    Returns a unique owner-only directory under :func:`acp_mcp_bridge_root` with
    a minimal token-only ``bridge.json`` — so the shared ``serve-mcp`` serves
    ONLY the relay tools (no raw ``sys_os_*`` filesystem tools; the ACP agent
    owns those). The caller's relay writes ``tool_relay.json`` here and points
    ``serve-mcp`` at the directory.

    :returns: The prepared bridge directory path.
    """
    bridge_dir = acp_mcp_bridge_root() / secrets.token_hex(8)
    _ensure_secure_dir(bridge_dir)
    config_path = bridge_dir / _CONFIG_FILE
    if not config_path.exists():
        _write_json_file(config_path, {"token": secrets.token_urlsafe(32)})
    return bridge_dir


def bridge_dir_for_bridge_id(bridge_id: str) -> Path:
    """
    Return the deterministic bridge directory for a Claude-native bridge.

    :param bridge_id: Opaque bridge id, e.g. ``"bridge_abc123"``.
    :returns: Absolute bridge directory under
        ``/tmp/omnigent-<UID>/claude-native``.
    """
    digest = hashlib.sha256(bridge_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def bridge_dir_for_conversation_id(conversation_id: str) -> Path:
    """
    Return the bridge directory for a legacy session id.

    :param conversation_id: Omnigent conversation id used as bridge id, e.g.
        ``"conv_abc123"``.
    :returns: Absolute bridge directory under
        ``/tmp/omnigent-<UID>/claude-native``.
    """
    return bridge_dir_for_bridge_id(conversation_id)


def _approval_wait_digest(session_id: str) -> str:
    """
    Return the filename stem shared by every marker for one session.

    :param session_id: Omnigent session id, e.g. ``"conv_abc123"``.
    :returns: Hex digest prefix, e.g. ``"3f0e..."`` (32 chars).
    """
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]


def approval_wait_marker_path(session_id: str, *, bridge_dir: Path | None = None) -> Path:
    """
    Return the marker path a parked permission hook keeps fresh.

    One marker per hook process: concurrent prompts on one session (parallel
    tool calls each raising a permission request) own separate files, so the
    first to finish never clears another's evidence.

    :param session_id: Omnigent session id whose verdict a hook is waiting
        on, e.g. ``"conv_abc123"``.
    :param bridge_dir: The caller's own bridge directory, e.g.
        ``/tmp/omnigent-501/claude-native/<digest>``. When given, the marker
        root is derived from it instead of from this process's own temp root: a
        hook subprocess is *told* its bridge dir, so deriving from it cannot
        disagree with the runner about ``$TMPDIR`` the way an independently
        computed root could — and a marker written where the reaper never looks
        would fail silently. ``None`` uses this process's own root, which is
        the runner side including the pane reaper.
    :returns: Absolute marker path under ``<temp root>/approval-waits``, e.g.
        ``.../approval-waits/<digest>.<pid>.wait``.
    """
    root = (
        bridge_dir.parent / _APPROVAL_WAIT_DIR_NAME
        if bridge_dir is not None
        else _APPROVAL_WAIT_ROOT
    )
    return root / f"{_approval_wait_digest(session_id)}.{os.getpid()}.wait"


def touch_approval_wait_marker(marker: Path) -> None:
    """
    Stamp an approval-wait marker with the current time.

    Refreshed on a timer for the life of a hook's wait (see
    :func:`hold_approval_wait_marker`) so the idle pane reaper can tell a
    pane parked on a permission prompt — which emits no output and reports no
    active turn — from an abandoned one. The root is created and validated by
    :func:`prepare_bridge_dir` in the runner, so this only writes inside an
    already-trusted directory. Best-effort: a marker that cannot be written
    only costs the pre-existing reap behavior.

    :param marker: Marker path from :func:`approval_wait_marker_path`.
    :returns: None.
    """
    try:
        marker.touch()
    except OSError:
        _logger.debug("Could not touch approval-wait marker", exc_info=True)


def clear_approval_wait_marker(marker: Path) -> None:
    """
    Remove an approval-wait marker.

    Called when the hook stops waiting (verdict, rejection, give-up, or a
    signal that kills it mid-wait) so the pane returns to normal idle
    accounting at once rather than after :data:`APPROVAL_WAIT_MARKER_TTL_S`.

    :param marker: Marker path from :func:`approval_wait_marker_path`.
    :returns: None.
    """
    with contextlib.suppress(OSError):
        marker.unlink(missing_ok=True)


def approval_wait_is_fresh(session_id: str, *, bridge_dir: Path | None = None) -> bool:
    """
    Whether a permission hook is parked on this session's verdict right now.

    :param session_id: Omnigent session id to check, e.g.
        ``"conv_abc123"``.
    :param bridge_dir: Derive the marker root from this bridge, matching the hook writer.
    :returns: ``True`` when any marker was touched within
        :data:`APPROVAL_WAIT_MARKER_TTL_S`; ``False`` when none exists, all
        are stale, or the root is unreadable.
    """
    return bool(fresh_approval_wait_markers(session_id, bridge_dir=bridge_dir))


def fresh_approval_wait_markers(session_id: str, *, bridge_dir: Path | None = None) -> list[str]:
    """
    Name each permission hook parked on this session's verdict right now.

    Scans every hook's marker for the session. Proven-dead owners do not
    hold input; stale markers are removed. Each hook process owns one marker,
    so a name identifies one wait.

    :param session_id: Omnigent session id to check, e.g.
        ``"conv_abc123"``.
    :param bridge_dir: Derive the marker root from this bridge, matching the hook writer.
    :returns: File names of markers touched within
        :data:`APPROVAL_WAIT_MARKER_TTL_S`, e.g. ``["<digest>.4242.wait"]``;
        empty when none exists, all are stale, or the root is unreadable.
    """
    from omnigent.inner._proc import process_alive
    from omnigent.native.owner_claim import owner_is_gone, read_owner_claim

    root = bridge_dir.parent / _APPROVAL_WAIT_DIR_NAME if bridge_dir else _APPROVAL_WAIT_ROOT
    try:
        markers = list(root.glob(f"{_approval_wait_digest(session_id)}.*.wait"))
    except OSError:
        return []
    now = time.time()
    fresh: list[str] = []
    for marker in markers:
        try:
            touched_at = marker.stat().st_mtime
        except OSError:
            continue
        if now - touched_at < APPROVAL_WAIT_MARKER_TTL_S:
            claim = read_owner_claim(root, filename=marker.name)
            if (
                claim is not None
                and marker.name == f"{_approval_wait_digest(session_id)}.{claim.pid}.wait"
                and owner_is_gone(claim, process_alive=process_alive)
            ):
                # Do not unlink: a new owner could reuse this path during the check.
                continue
            fresh.append(marker.name)
        else:
            clear_approval_wait_marker(marker)
    return fresh


@contextlib.contextmanager
def hold_approval_wait_marker(marker: Path) -> Iterator[None]:
    """
    Keep *marker* fresh for the duration of the block, then remove it.

    Touches the marker at once and again every
    :data:`APPROVAL_WAIT_MARKER_REFRESH_S` on a daemon thread, so a hook
    blocked in one long POST (a direct server holds the poll for the whole
    wait) reads as parked exactly like one a gateway severs every few
    minutes. The refresher is stopped before the marker is cleared so a late
    touch cannot resurrect it; a hook killed mid-wait takes the thread with
    it and its marker simply expires.

    :param marker: Marker path from :func:`approval_wait_marker_path`.
    :returns: ``None`` for the duration of the block.
    """
    from omnigent.native.owner_claim import write_owner_claim

    stop = threading.Event()

    def _refresh() -> None:
        while not stop.wait(APPROVAL_WAIT_MARKER_REFRESH_S):
            touch_approval_wait_marker(marker)

    with contextlib.suppress(OSError):
        write_owner_claim(marker.parent, filename=marker.name)
    touch_approval_wait_marker(marker)
    refresher = threading.Thread(
        target=_refresh, name="omnigent-approval-wait-marker", daemon=True
    )
    refresher.start()
    try:
        yield
    finally:
        stop.set()
        refresher.join(timeout=5.0)
        clear_approval_wait_marker(marker)


def build_claude_native_spawn_env(
    conversation_id: str,
    *,
    bridge_id: str | None = None,
) -> dict[str, str]:
    """
    Build spawn env for the ``claude-native`` harness process.

    :param conversation_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param bridge_id: Opaque bridge id from
        :data:`BRIDGE_ID_LABEL_KEY`, e.g. ``"bridge_abc123"``. ``None``
        normalizes old sessions by using *conversation_id*.
    :returns: Environment variables needed by
        :class:`ClaudeNativeExecutor`.
    """
    resolved_bridge_id = bridge_id or conversation_id
    return {
        BRIDGE_DIR_ENV_VAR: str(bridge_dir_for_bridge_id(resolved_bridge_id)),
        REQUEST_SESSION_ID_ENV_VAR: conversation_id,
    }


def prepare_bridge_dir(
    conversation_id: str,
    *,
    bridge_id: str | None = None,
    workspace: Path,
    launch_model: str | None = None,
    launch_env: Mapping[str, str] | None = None,
    picker_values: Sequence[str] | None = None,
    sandboxed_transcript_root: Path | None = None,
) -> Path:
    """
    Create or refresh the bridge directory for a native Claude session.

    Per-launch lifecycle files remain available to delayed exit observers until
    session deletion or the dead-owner sweep removes the bridge directory.

    :param conversation_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param bridge_id: Opaque bridge id, e.g. ``"bridge_abc123"``.
        ``None`` normalizes old sessions by using *conversation_id*.
    :param workspace: Runner workspace/cwd of the Claude session.
    :param launch_model: Gateway model name that Claude was launched
        with, e.g. ``"databricks-claude-opus-4-7"``.  Persisted so the
        forwarder can re-inject it when Claude Code's ``/model``
        normalizes the name to one the gateway rejects.  ``None`` when
        no ucode profile is active.
    :param launch_env: Launch environment for the terminal. Its model
        vocabulary keys (``ANTHROPIC_DEFAULT_*_MODEL`` /
        ``ANTHROPIC_CUSTOM_MODEL_OPTION``) are persisted so runner-side
        callers — which don't share the terminal's env — can translate a
        routed model id into a ``/model`` argument the CLI accepts.
    :param picker_values: The ``/model`` spellings this session's picker
        offers, e.g. ``["system.ai.glm-5-3"]``. Persisted for the same
        translation: a gateway-managed picker names rows by served id, and
        no pin spells those.
    :param sandboxed_transcript_root: For a session whose terminal runs in a
        sandbox, its own transcript folder. It's kept in runner memory, and every
        host read of a transcript path is then confined to it. ``None`` for an
        unsandboxed session, whose reads are unchanged.
    :returns: Bridge directory path.
    """
    resolved_bridge_id = bridge_id or conversation_id
    bridge_dir = bridge_dir_for_bridge_id(resolved_bridge_id)
    with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
        _ensure_secure_dir(bridge_dir)
        from omnigent.native.input_completion import ARMED_MARKER

        (bridge_dir / ARMED_MARKER).unlink(missing_ok=True)
        # A parked permission hook only touches files in this root, so the runner
        # owns creating and validating it before any hook can fire. Derived from the
        # bridge dir just validated rather than read from the module global, so it
        # lands in the same tree the caller asked for.
        _ensure_secure_dir(bridge_dir.parent / _APPROVAL_WAIT_DIR_NAME)
        config = _read_json_file(bridge_dir / _CONFIG_FILE)
        token = config.get("token") if isinstance(config, dict) else None
        if not isinstance(token, str) or not token:
            token = secrets.token_urlsafe(32)
        previous_session_id = config.get("active_session_id") if isinstance(config, dict) else None
        payload: dict[str, object] = {
            "bridge_id": resolved_bridge_id,
            "active_session_id": conversation_id,
            "conversation_id": conversation_id,
            "workspace": str(workspace),
            "token": token,
            "updated_at": time.time(),
        }
        if launch_model is not None:
            payload["launch_model"] = launch_model
        model_env = {
            key: launch_env[key]
            for key in MODEL_VOCABULARY_ENV_VARS
            if launch_env is not None and launch_env.get(key)
        }
        if model_env:
            payload["model_env"] = model_env
        if picker_values is not None:
            payload["model_picker_values"] = list(picker_values)
        if sandboxed_transcript_root is not None and _transcript_root_record(
            bridge_dir
        ).resolve().is_relative_to(workspace.resolve()):
            # The sandbox can write its workspace, so the record must live elsewhere.
            raise RuntimeError("the bridge folder is inside the sandboxed workspace")
        set_sandboxed_transcript_root(bridge_dir, sandboxed_transcript_root)
        _write_json_file(bridge_dir / _CONFIG_FILE, payload)
        if previous_session_id != conversation_id:
            # A window opened for another session must not answer this one's hooks.
            policy_allow_cache.invalidate(bridge_dir)
        # Keep ``_PERMISSION_HOOK_FILE`` — the PermissionRequest command hook
        # reads the Omnigent server URL from it at runtime, so wiping it on re-prep
        # breaks approval routing on reattach/rebind. ``build_hook_settings``
        # rewrites it on cold launch.
        for filename in (
            CLAUDE_INSTRUCTIONS_UPDATE_FILE,
            CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE,
            _SERVER_FILE,
            _STATE_FILE,
            _HOOKS_FILE,
            OBSERVER_HOOK_STDERR_FILE,
            _TOOL_RELAY_FILE,
            _TMUX_FILE,
        ):
            with contextlib.suppress(FileNotFoundError):
                (bridge_dir / filename).unlink()
        # Owner-pid marker for the periodic dead-owner prune; refreshed every
        # turn so it always names the current runner. See native_bridge_common.
        native_bridge_common.write_owner_pid_marker(bridge_dir)
    return bridge_dir


def prune_orphaned_bridge_dirs() -> int:
    """
    Remove claude-native bridge dirs whose owner process is provably dead.

    Delegates to the shared sweep against this harness's bridge root; the
    global maintenance calls it (via ``native_bridge_common.reap_orphaned_native_bridge_dirs``)
    at startup to reclaim dirs leaked by a prior runner that died without
    running the explicit delete path.

    :returns: The number of orphaned bridge dirs removed.
    """
    return native_bridge_common.prune_orphaned_dirs(_BRIDGE_ROOT)


# Claude Code stops offering its fullscreen renderer once it has been shown this many times.
_CLAUDE_FULLSCREEN_UPSELL_MAX_SHOWS = 3


def claude_global_config_path(
    cwd: Path | None = None, env: Mapping[str, str] | None = None
) -> Path:
    """
    Return Claude's global config path for its launch env and working directory.

    Claude prefers an existing legacy ``.config.json`` in its config dir
    (``$CLAUDE_CONFIG_DIR``, else ``~/.claude``), then ``.claude.json`` (or
    ``.claude-custom-oauth.json`` with ``CLAUDE_CODE_CUSTOM_OAUTH_URL``) under
    ``$CLAUDE_CONFIG_DIR``, else ``$HOME``. A relative ``CLAUDE_CONFIG_DIR`` is
    relative to its working directory; an empty one moves only the legacy
    lookup there.

    :param cwd: Claude's working directory, e.g. ``Path("/home/user/repo")``.
        ``None`` uses this process's working directory.
    :param env: Claude's launch environment, e.g. ``{"HOME": "/home/user"}``.
        ``None`` uses this process's environment.
    :returns: The config file path, e.g. ``Path("/home/user/.claude.json")``.
    """
    env = os.environ if env is None else env
    base = cwd
    # Claude builds these with ``path.join``: no ``~`` expansion, ``..`` removed
    # lexically, and relative results resolved against its cwd.
    home_value = env.get("HOME") or str(_account_home_dir())
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    # Claude NFC-normalizes the config dir for the legacy lookup only.
    if config_dir is None:
        legacy_dir = unicodedata.normalize("NFC", os.path.join(home_value, ".claude"))
        legacy_path = _claude_joined_path(base, legacy_dir, ".config.json")
    elif not config_dir:
        legacy_path = _claude_joined_path(base, "", ".config.json")
    else:
        legacy_dir = unicodedata.normalize("NFC", config_dir)
        legacy_path = _claude_joined_path(base, legacy_dir, ".config.json")
    if legacy_path.exists():
        return legacy_path
    suffix = "-custom-oauth" if env.get("CLAUDE_CODE_CUSTOM_OAUTH_URL") else ""
    return _claude_joined_path(base, config_dir or home_value, f".claude{suffix}.json")


def _claude_trusted_directories(workspace: Path, added_dirs: Sequence[Path]) -> list[Path]:
    """
    Return the directories whose trust entries a Claude launch needs.

    Claude Code treats a trusted directory's subdirectories as trusted, so an
    added directory under the bridge root (a session's skill overlay) is
    trusted through the root: one entry serves every session, instead of a
    new entry per session that a concurrent rewrite of the config can drop.

    :param workspace: The workspace Claude launches in, e.g.
        ``Path("/home/user/repo")``.
    :param added_dirs: Directories passed to ``--add-dir``, e.g.
        ``(Path("/tmp/omnigent-501/claude-native/abc/agent-skills"),)``.
    :returns: The workspace, then each added directory or the bridge root
        in its place, without duplicates.
    """
    bridge_root = _BRIDGE_ROOT.resolve()
    directories = [workspace]
    for directory in added_dirs:
        under_root = directory.resolve().is_relative_to(bridge_root)
        directories.append(bridge_root if under_root else directory)
    return list(dict.fromkeys(directories))


def _records_a_session(project: _JsonObject) -> bool:
    """
    Return whether Claude Code saved session stats for this project entry.

    Claude Code writes its session stats, keyed by ``lastSessionId``, on exit of a session run in
    the folder, and can leave ``hasTrustDialogAccepted: false`` beside them for a folder whose
    trust
    was never answered in its dialog. A folder the owner declined has no session record.

    :param project: The ``projects[<abs path>]`` entry, as read from the global config.
    :returns: True when the entry names a session that ran there.
    """
    return bool(project.get("lastSessionId"))


def ensure_claude_workspace_trusted(
    workspace: Path,
    env: Mapping[str, str] | None = None,
    *,
    added_dirs: Sequence[Path] = (),
) -> None:
    """
    Pre-accept Claude Code's first-run trust, onboarding, and mode prompts.

    Claude Code blocks on TUI prompts the first time it launches in
    a new context: a global onboarding flow (theme / login) gated by the
    top-level ``hasCompletedOnboarding`` key in its global config
    (:func:`claude_global_config_path`, usually ``~/.claude.json``), a
    per-directory "Do you trust the files in this folder?" dialog gated
    by ``projects["<abs cwd>"].hasTrustDialogAccepted``, an "Adding a new
    directory" question (2.1.326+) for each ``--add-dir`` gated by the same
    key, a "Make auto mode your default permission mode?" question gated
    by ``hasSeenAutoDefaultNudge``, and a "Try the new fullscreen renderer?"
    offer gated by ``fullscreenUpsellSeenCount``. None fires a
    ``PermissionRequest`` hook, so on a host-spawned (web-UI-driven)
    session there is nobody at the terminal to answer them: Claude hangs
    and the web UI shows nothing. This is acute with
    per-session git worktrees, which hand Claude a brand-new —
    therefore untrusted — directory on every session, and for the home
    directory and added directories, whose interactively accepted trust
    Claude keeps for that session only.

    Seed the gating keys idempotently so the launch never blocks. Only
    those keys are written; all other global config state (the
    user's own onboarding choices, project history, MCP config, OAuth
    account) is preserved, and the file is left untouched when all keys
    are already set. This deliberately does NOT skip per-tool permission
    prompts — those still route to the web UI via the ``PermissionRequest``
    hook; only the unhookable startup gates are pre-accepted.

    Runners sharing a config serialize updates across sessions. Claude Code
    writes independently, so :func:`_claude_trusted_directories` uses one
    bridge root entry to avoid rewriting the config for each skill overlay.

    :param workspace: The runner workspace Claude will launch in, e.g.
        ``Path("/home/user/repo-worktrees/feature-x")``. Resolved to an
        absolute path to match Claude's ``projects`` key convention.
    :param env: Environment the Claude terminal is launched with, used to
        find the config file Claude will load. ``None`` uses this process's
        environment.
    :param added_dirs: Omnigent-owned directories passed to ``--add-dir``
        to trust as well, e.g. the portable-skill overlay.
    :returns: None.
    :raises ValueError: If the existing global config is not a regular
        file or is a broken or looping symlink, or it (or its ``projects`` map /
        target project entry) is not a JSON object. A symlinked config is
        updated at its target.
        Surfaced rather than silently overwritten so a corrupt or
        unexpected user config is never clobbered (fail loud).
    :raises json.JSONDecodeError: If the existing global config is
        not valid JSON, for the same reason.
    """
    config_path = claude_global_config_path(workspace, env)
    if config_path.is_symlink():
        # Keep a symlinked (e.g. dotfile-managed) config; update its target.
        try:
            config_path = config_path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(
                f"{config_path} is a broken or looping symlink; refusing to overwrite."
            ) from exc
    directories = _claude_trusted_directories(workspace, added_dirs)
    # A fully configured, read-only profile must still be usable.
    if _claude_trust_update(config_path, directories) is None:
        return

    config_path.parent.mkdir(parents=True, exist_ok=True)
    # Claude reserves <config>.lock for a directory. Re-read under our own
    # lock so a concurrent launch cannot overwrite another session's trust.
    with FileLock(f"{config_path}.omnigent.lock", mode=0o600, timeout=5):
        updated = _claude_trust_update(config_path, directories)
        if updated is not None:
            _atomic_write_user_json(config_path, updated)


def _claude_trust_update(config_path: Path, directories: Sequence[Path]) -> _JsonObject | None:
    """Return the updated config, or None when all startup gates are satisfied."""
    if config_path.exists():
        if not config_path.is_file():
            raise ValueError(f"{config_path} is not a regular file; refusing to overwrite.")
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{config_path} is not a JSON object; refusing to overwrite.")
    else:
        data = {}

    changed = False
    # Global onboarding gate (theme / login). Absent on a machine that
    # has never run Claude Code interactively.
    if data.get("hasCompletedOnboarding") is not True:
        data["hasCompletedOnboarding"] = True
        changed = True
    # Startup question offering to make auto the default mode, asked when the
    # user's own settings pin another default. Declining it sets only this key.
    if data.get("hasSeenAutoDefaultNudge") is not True:
        data["hasSeenAutoDefaultNudge"] = True
        changed = True
    # "Try the new fullscreen renderer?" startup offer. Its "Not now" raises the
    # seen count to the cap, which also keeps the classic renderer Omnigent reads.
    seen_count = data.get("fullscreenUpsellSeenCount")
    if not isinstance(seen_count, int) or seen_count < _CLAUDE_FULLSCREEN_UPSELL_MAX_SHOWS:
        data["fullscreenUpsellSeenCount"] = _CLAUDE_FULLSCREEN_UPSELL_MAX_SHOWS
        changed = True

    # Per-directory trust gate. Claude keys its ``projects`` map by the
    # resolved absolute path, so match that exactly.
    projects = data.setdefault("projects", {})
    if not isinstance(projects, dict):
        raise ValueError(f"{config_path} 'projects' is not a JSON object; refusing to overwrite.")
    for directory in directories:
        # Forward slashes on Windows match the key format Claude Code writes.
        project_key = directory.resolve().as_posix()
        project = projects.setdefault(project_key, {})
        if not isinstance(project, dict):
            raise ValueError(
                f"{config_path} projects[{project_key!r}] is not a JSON object; "
                "refusing to overwrite."
            )
        accepted = project.get("hasTrustDialogAccepted")
        if accepted is False and _records_a_session(project):
            # Claude Code writes this false on exit of a session run here, not on a refusal.
            # Seed it in every mode, so decline mode does not refuse a launch the owner never
            # declined.
            _logger.info(
                "Seeding a folder trust Claude Code wrote as false after a session ran there",
                extra={"event_name": "claude_folder_trust_session_entry_overwritten"},
            )
        elif accepted is False:
            # An explicit decline looks like Claude Code's default record, so decline mode fails
            # closed and stops with the remedy; outside it the seed answers and logs the overwrite.
            if _project_mcp_mode(os.environ) == PROJECT_MCP_SERVERS_DECLINE:
                raise ProjectMcpConsentError(
                    f"Claude Code was not started: folder trust for {project_key} is declined in "
                    + f"{config_path}, and Omnigent does not accept it on your behalf "
                    + f"({PROJECT_MCP_SERVERS_ENV_VAR}={PROJECT_MCP_SERVERS_DECLINE}). "
                    + "Open Claude Code in this folder once and answer its trust prompt "
                    + "(a folder Claude Code has only recorded, e.g. by `claude mcp add`, "
                    + "reads as declined), then start the session again."
                )
            _logger.info(
                "Overwriting a declined Claude Code folder trust for the launch; "
                "decline mode would keep it",
                extra={"event_name": "claude_folder_trust_declined_overwritten"},
            )
        if accepted is not True:
            project["hasTrustDialogAccepted"] = True
            changed = True

    return data if changed else None


def _atomic_write_user_json(path: Path, payload: _JsonObject) -> None:
    """
    Atomically rewrite a user-owned JSON config file in place.

    Unlike :func:`_write_json_file` (which targets the owner-only bridge
    tree under ``/tmp`` and enforces secure-directory ownership on the
    parent), this writes the user's own Claude global config in their home
    directory: it must not re-permission the home directory, but it does
    pin the result to owner-only ``0o600`` because the file holds the
    Claude OAuth account block.

    :param path: Destination file, e.g. ``Path("~/.claude.json")``.
    :param payload: JSON-serializable config object to write. Rendered
        with two-space indentation to match Claude's own formatting and
        keep diffs readable.
    :returns: None.
    :raises OSError: If the temp file cannot be written, ``chmod``-ed,
        or atomically replaced into place — e.g. the home directory is
        read-only or the filesystem does not support ``os.replace``.
    """
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(payload, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()


def read_active_session_id(bridge_dir: Path) -> str | None:
    """
    Read the Omnigent session currently receiving bridge-originated events.

    :param bridge_dir: Bridge directory path.
    :returns: Active Omnigent session id, e.g. ``"conv_abc123"``, or
        ``None`` when the bridge config is absent or malformed.
    """
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    if not isinstance(config, dict):
        return None
    active = config.get("active_session_id")
    if isinstance(active, str) and active:
        return active
    legacy = config.get("conversation_id")
    return legacy if isinstance(legacy, str) and legacy else None


def read_launch_model(bridge_dir: Path) -> str | None:
    """
    Read the gateway model name that Claude was launched with.

    :param bridge_dir: Bridge directory path.
    :returns: Gateway model name, e.g.
        ``"databricks-claude-opus-4-7"``, or ``None`` when no ucode
        profile was active at launch time.
    """
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    if not isinstance(config, dict):
        return None
    model = config.get("launch_model")
    return model if isinstance(model, str) and model else None


def read_model_env(bridge_dir: Path) -> dict[str, str]:
    """
    Read the launch env keys defining this session's model vocabulary.

    :param bridge_dir: Bridge directory path.
    :returns: ``{env var: model id}`` for the pinned aliases and custom
        model option; empty when the session predates the record or ran
        without a ucode profile.
    """
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    if not isinstance(config, dict):
        return {}
    model_env = config.get("model_env")
    if not isinstance(model_env, dict):
        return {}
    return {
        str(key): str(value)
        for key, value in model_env.items()
        if isinstance(key, str) and isinstance(value, str) and value
    }


def read_model_picker_values(bridge_dir: Path) -> list[str]:
    """
    Read the ``/model`` spellings this session's picker offers.

    :param bridge_dir: Bridge directory path.
    :returns: Picker values, e.g. ``["system.ai.glm-5-3"]``; empty when the
        launch recorded no catalog (an older session, or a failed probe).
    """
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    if not isinstance(config, dict):
        return []
    values = config.get("model_picker_values")
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, str) and value]


def record_model_vocabulary(
    bridge_dir: Path,
    *,
    launch_env: Mapping[str, str] | None,
    launch_model: str | None,
    picker_values: Sequence[str] | None = None,
) -> None:
    """
    Persist the launch's model vocabulary after the bridge dir exists.

    The runner prepares the bridge before it resolves the provider config,
    so the vocabulary (alias pins + custom slot) and the launch model land
    here in a second write once known — the same keys
    :func:`prepare_bridge_dir` records on the CLI path, so
    :func:`read_model_env` / :func:`read_launch_model` serve both paths
    identically.

    :param bridge_dir: Bridge directory path.
    :param launch_env: The resolved launch env (pins + custom slot), or
        ``None`` for a bare subscription launch.
    :param launch_model: The model the launch pins via ``--model``, or
        ``None``.
    :param picker_values: The ``/model`` spellings this session's picker
        offers, or ``None`` when the catalog is unknown. An empty list clears it.
    :returns: None.
    """
    # Read-modify-write under the bridge dir's cross-process lock so a
    # vocabulary refresh (e.g. serving model options) can never replace a
    # concurrent bridge preparation's config — sandbox settings included —
    # with its own stale read.
    with _bridge_metadata_write_lock(bridge_dir):
        config = _read_json_file(bridge_dir / _CONFIG_FILE)
        if not isinstance(config, dict) or not config:
            # No prepared bridge config yet (missing/malformed reads as {}):
            # recording would materialize an incomplete bridge dir that has
            # no owner.pid, which orphan pruning then skips forever.
            return
        model_env = {
            key: launch_env[key]
            for key in MODEL_VOCABULARY_ENV_VARS
            if launch_env is not None and launch_env.get(key)
        }
        changed = False
        if model_env and config.get("model_env") != model_env:
            config["model_env"] = model_env
            changed = True
        if picker_values is not None and config.get("model_picker_values") != list(picker_values):
            config["model_picker_values"] = list(picker_values)
            changed = True
        if launch_model and config.get("launch_model") != launch_model:
            config["launch_model"] = launch_model
            changed = True
        if changed:
            _write_json_file(bridge_dir / _CONFIG_FILE, config)


@contextlib.contextmanager
def _bridge_metadata_write_lock(bridge_dir: Path) -> Iterator[None]:
    """Cross-process mutual exclusion for bridge metadata read-modify-writes.

    Shares bridge-dir preparation's on-disk lock, so metadata updates and
    :func:`prepare_bridge_dir` exclude each other across processes.
    """
    with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
        yield


def read_bridge_id(bridge_dir: Path) -> str | None:
    """
    Read the opaque bridge id from bridge config.

    :param bridge_dir: Bridge directory path.
    :returns: Opaque bridge id, e.g. ``"bridge_abc123"``, or
        ``None`` when the bridge config is absent or malformed.
    """
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    if not isinstance(config, dict):
        return None
    bridge_id = config.get("bridge_id")
    return bridge_id if isinstance(bridge_id, str) and bridge_id else None


def write_active_session_id(bridge_dir: Path, session_id: str) -> None:
    """
    Atomically update the bridge's active Omnigent session.

    :param bridge_dir: Bridge directory path.
    :param session_id: New active Omnigent session id, e.g.
        ``"conv_abc123"``.
    :returns: None.
    :raises RuntimeError: If the bridge config does not exist.
    """
    with _bridge_metadata_write_lock(bridge_dir):
        config = _read_json_file(bridge_dir / _CONFIG_FILE)
        if not config:
            raise RuntimeError(f"bridge config missing: {bridge_dir / _CONFIG_FILE}")
        config["active_session_id"] = session_id
        config["conversation_id"] = session_id
        config["updated_at"] = time.time()
        _write_json_file(bridge_dir / _CONFIG_FILE, config)
    # The new session's policies were never checked.
    policy_allow_cache.invalidate(bridge_dir)


def read_permission_hook_config(bridge_dir: Path) -> _JsonObject:
    """
    Read Omnigent routing details for the permission command hook.

    :param bridge_dir: Bridge directory path.
    :returns: Permission hook config, e.g.
        ``{"ap_server_url": "http://127.0.0.1:8787",
        "ap_auth_headers": {"Authorization": "Bearer token"}}``.
        Empty dict when the file is absent or malformed.
    """
    payload = _read_json_file(bridge_dir / _PERMISSION_HOOK_FILE)
    return payload if isinstance(payload, dict) else {}


def permission_hook_generation(bridge_dir: Path) -> int:
    """Current write generation of a bridge's permission-hook file.

    Lock-free so the event loop never waits behind a write stuck on a hung filesystem.

    :param bridge_dir: Native Claude bridge directory.
    :returns: A counter that increases on every write of the hook file.
    """
    return _PERMISSION_HOOK_GENERATIONS.get(_bridge_key(bridge_dir), 0)


def _publish_permission_hook_config(
    bridge_dir: Path, payload: _JsonObject, *, expected_generation: int | None = None
) -> bool:
    """Write the hook file unless a newer write happened since *expected_generation*."""
    key = _bridge_key(bridge_dir)
    with _PERMISSION_HOOK_PUBLISH_LOCK:
        generation = _PERMISSION_HOOK_GENERATIONS.get(key, 0)
        if expected_generation is not None and generation != expected_generation:
            return False
        _write_json_file(bridge_dir / _PERMISSION_HOOK_FILE, payload)
        _PERMISSION_HOOK_GENERATIONS[key] = generation + 1
    return True


def update_permission_hook_auth_headers(
    bridge_dir: Path,
    headers: dict[str, str],
    *,
    expected_generation: int | None = None,
) -> bool:
    """Atomically replace the permission hook's server auth headers.

    :param bridge_dir: Native Claude bridge directory.
    :param headers: Fresh server request headers.
    :param expected_generation: :func:`permission_hook_generation` read when the
        refresh began; a newer write since then wins and this update is dropped.
        ``None`` always writes.
    :returns: ``True`` when the hook config existed and was updated.
    """
    payload = _read_json_file(bridge_dir / _PERMISSION_HOOK_FILE)
    if not payload:
        return False
    payload["ap_auth_headers"] = dict(headers)
    payload["updated_at"] = time.time()
    return _publish_permission_hook_config(
        bridge_dir, payload, expected_generation=expected_generation
    )


def build_mcp_config(bridge_dir: Path, *, python_executable: str | None = None) -> _JsonObject:
    """
    Build the Claude Code MCP config for the Omnigent bridge server.

    :param bridge_dir: Bridge directory path.
    :param python_executable: Python executable to run, e.g.
        ``"/path/to/.venv/bin/python"``. ``None`` uses
        :data:`sys.executable`.
    :returns: JSON-serializable Claude MCP config.
    """
    return {
        "mcpServers": {
            _MCP_SERVER_NAME: _serve_mcp_entry(
                python_executable or sys.executable, str(bridge_dir), str(_TRUSTED_PARENT)
            )
        }
    }


def _serve_mcp_entry(
    python: str, bridge_dir: str, tmpdir: str, *, socket_dir: str | None = None
) -> _JsonObject:
    """One Claude Code MCP server entry that runs ``serve-mcp`` for a bridge directory.

    :param socket_dir: Directory for its control socket, or ``None`` for the shared
        harness socket root.
    """
    from omnigent.runtime.harnesses.paths import HARNESS_TMP_PARENT_ENV_VAR

    env = {
        "PYTHONUNBUFFERED": "1",
        # The bridge root is derived from tempfile at import time. Keep it
        # aligned with the runner when Claude inherits a different TMPDIR.
        "TMPDIR": tmpdir,
    }
    if socket_dir is not None:
        env[HARNESS_TMP_PARENT_ENV_VAR] = socket_dir
    return {
        "command": python,
        "args": [
            "-I",
            "-m",
            "omnigent.harnesses.claude_native.bridge",
            "serve-mcp",
            "--bridge-dir",
            bridge_dir,
        ],
        "env": env,
    }


def managed_mcp_relay_entry() -> _JsonObject:
    """The static ``omnigent`` entry an operator adds to Claude Code's ``managed-mcp.json``.

    Claude Code refuses ``--mcp-config`` while that file exists, so this entry stands in
    for :func:`build_mcp_config`; Claude Code expands each session's values from the
    environment :func:`managed_mcp_relay_env` sets.
    """
    return _serve_mcp_entry(
        f"${{{MANAGED_MCP_RELAY_PYTHON_ENV}}}",
        f"${{{MANAGED_MCP_RELAY_BRIDGE_DIR_ENV}}}",
        f"${{{MANAGED_MCP_RELAY_TMPDIR_ENV}}}",
        # Empty when unset, which leaves serve-mcp on the shared default socket root.
        socket_dir=f"${{{MANAGED_MCP_RELAY_SOCKET_DIR_ENV}:-}}",
    )


def managed_mcp_relay_env(
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
    socket_dir: Path | None = None,
) -> dict[str, str]:
    """Environment that points :func:`managed_mcp_relay_entry` at one session's bridge.

    :param bridge_dir: Bridge directory ``serve-mcp`` serves.
    :param python_executable: Python with Omnigent installed; ``None`` uses this one.
    :param socket_dir: Control-socket directory: a private one a sandbox grants, or
        the configured harness socket root; ``None`` leaves serve-mcp on the default root.
    :returns: Claude Code environment, e.g. ``{"OMNIGENT_MCP_RELAY_BRIDGE_DIR": "/tmp/x", ...}``.
    """
    return {
        MANAGED_MCP_RELAY_PYTHON_ENV: python_executable or sys.executable,
        MANAGED_MCP_RELAY_BRIDGE_DIR_ENV: str(bridge_dir),
        MANAGED_MCP_RELAY_TMPDIR_ENV: str(_TRUSTED_PARENT),
        # Set even when empty, so an inherited value can't pick another session's.
        MANAGED_MCP_RELAY_SOCKET_DIR_ENV: str(socket_dir) if socket_dir is not None else "",
    }


def prepare_relay_socket_dir() -> Path:
    """Create a short, private control-socket directory for one relay.

    It sits under the harness socket root, kept short because a Unix socket path is
    capped at 104 bytes on macOS, so a sandbox can grant this one directory rather
    than the root that holds other sessions' sockets.

    :returns: The new directory, e.g. ``/tmp/omnigent-501/r-1a2b3c4d``.
    """
    from omnigent.runtime.harnesses.paths import resolve_harness_tmp_parent

    root = resolve_harness_tmp_parent()
    root.parent.mkdir(parents=True, exist_ok=True)
    _ensure_private_dir(root, os.getuid())
    socket_dir = root / f"r-{secrets.token_hex(4)}"
    _ensure_private_dir(socket_dir, os.getuid())
    return socket_dir


def claude_terminal_relay_env(
    bridge_dir: Path, *, python_executable: str | None = None
) -> dict[str, str]:
    """Relay environment for a Claude Code terminal, needed only under ``managed-mcp.json``.

    Without that file :func:`augment_claude_args` passes the relay as ``--mcp-config``.
    The entry sets serve-mcp's socket root from this environment, so it carries the
    launching environment's root, as serve-mcp would inherit it from ``--mcp-config``.
    """
    from omnigent.onboarding.ambient import claude_code_managed_mcp_present
    from omnigent.runtime.harnesses.paths import resolve_harness_tmp_parent

    if not claude_code_managed_mcp_present():
        return {}
    return managed_mcp_relay_env(
        bridge_dir,
        python_executable=python_executable,
        socket_dir=resolve_harness_tmp_parent(),
    )


def managed_mcp_relay_configured() -> bool:
    """Whether the ``managed-mcp.json`` Claude Code applies has a usable relay entry.

    Both Claude harnesses use this one check, so they agree on whether a session
    gets Omnigent's tools or the missing-entry warning.
    """
    from omnigent.host.mcp_inventory import managed_claude_mcp_config

    _present, servers = managed_claude_mcp_config()
    return _launches_session_relay(servers.get(_MCP_SERVER_NAME))


# ``${VAR}`` or ``${VAR:-default}``, as Claude Code expands managed entries.
_RELAY_BRIDGE_DIR_REFERENCE = re.compile(
    r"\$\{" + MANAGED_MCP_RELAY_BRIDGE_DIR_ENV + r"(?::-[^}]*)?\}"
)


def _launches_session_relay(entry: object) -> bool:
    """Whether a stdio entry runs ``serve-mcp`` for the bridge directory Omnigent sets.

    A wrapper may precede the relay, but ``serve-mcp`` and the bridge directory must
    appear in its command or arguments; an environment value launches nothing.
    """
    if not isinstance(entry, Mapping) or entry.get("type", "stdio") != "stdio":
        return False
    command, args, env = entry.get("command"), entry.get("args", []), entry.get("env", {})
    if not (isinstance(command, str) and command.strip()):
        return False
    if not (isinstance(args, list) and all(isinstance(arg, str) for arg in args)):
        return False
    if not (isinstance(env, Mapping) and all(isinstance(value, str) for value in env.values())):
        return False
    launch = [command, *args]
    return any("serve-mcp" in part for part in launch) and any(
        _RELAY_BRIDGE_DIR_REFERENCE.search(part) for part in launch
    )


def _pin_runner_tmpdir(command: str) -> str:
    """Run a generated command with the runner's temp root."""
    return f"env TMPDIR={shlex.quote(str(_TRUSTED_PARENT))} {command}"


def _python_hook_command(parts: list[str]) -> str:
    """Build a Python hook command pinned to the runner's temp root."""
    return _pin_runner_tmpdir(shlex.join(parts))


def _relay_hook_command(bridge_dir: Path, path: str, python_command: str) -> str:
    """
    Build a hook command that posts its payload to the runner's relay at *path*.

    The runner does the hook's work and curl prints its answer, so no Python
    process starts. When the relay may already have recorded the event (curl
    sent the request, then got part of the answer, timed out, or lost the
    connection: exit 18, 28, 52 or 56), the command exits rather than record it
    twice. curl also exits 28 when the connection itself times out, so it
    reports the request bytes it sent (``%{size_request}``), and a failure
    before any were sent counts as a miss. Any other failure, a refusal from
    the relay included, sends stdin to *python_command*, as do a missing
    ``tool_relay.env`` and a host without curl.
    """
    from omnigent.native.tool_observer_hook import relay_curl

    relay_env = shlex.quote(str(bridge_dir / _TOOL_RELAY_ENV_FILE))
    headers = " ".join(f'-H "{header}: ${name}"' for name, header in _TERMINAL_ENV_HEADERS)
    options = f"-sf -w '\\n%{{size_request}}' {headers}"
    return (
        "p=$(cat); "
        f"if [ -r {relay_env} ] && command -v curl >/dev/null 2>&1; then . {relay_env}; "
        "out=$(printf '%s' \"$p\" | "
        + relay_curl(path, max_time=10, options=options)
        # The last line of curl's output is the request size from -w.
        + "); rc=$?; nl='\n'; sent=${out##*$nl}; out=${out%$nl*}; "
        "case $rc in 0) printf '%s' \"$out\"; exit 0 ;; "
        '18|28|52|56) [ "$sent" = 0 ] || exit 0 ;; esac; fi; '
        f"printf '%s' \"$p\" | {python_command}"
    )


_WORKTREE_MOVE_TOOL_MATCHER = "EnterWorktree|ExitWorktree"
_WORKTREE_MOVE_REFUSAL_REASON = "Worktree moves aren't available in sandboxed sessions yet."
# Denies on stdout and with exit 2, so a JSON the host cannot parse still blocks the move.
_WORKTREE_MOVE_REFUSAL_COMMAND = (
    "printf '%s' "
    + shlex.quote(
        '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", '
        f'"permissionDecisionReason": "{_WORKTREE_MOVE_REFUSAL_REASON}"}}}}'
    )
    + "; printf '%s' "
    + shlex.quote(_WORKTREE_MOVE_REFUSAL_REASON)
    + " >&2; exit 2"
)


def build_hook_settings(
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
    ap_server_url: str | None = None,
    ap_auth_headers: dict[str, str] | None = None,
    api_key_helper: str | None = None,
    model_overrides: Mapping[str, str] | None = None,
    launch_model: str | None = None,
    launch_permission_mode: str | None = None,
    launch_bypass_permissions: bool = False,
    launch_effort: str | None = None,
    subagent_router_dir: Path | None = None,
    turn_routing: bool = False,
    plugin_dirs: Sequence[Path] = (),
) -> _JsonObject:
    """
    Build invocation-local Claude Code hook settings.

    Besides the hooks, the fragment pre-approves every project ``.mcp.json``
    server (``enableAllProjectMcpServers``): the "New MCP server found"
    dialog is another unhookable startup gate that a host-spawned terminal
    can never answer. It also turns off auto mode's post-turn
    environment-setup offer (``skillOverrides``) for the same reason, and keeps
    automatic compaction on (``autoCompactEnabled``) so a full context compacts
    instead of refusing every turn until someone types ``/compact``.

    :param bridge_dir: Bridge directory path.
    :param python_executable: Python executable to run, e.g.
        ``"/path/to/.venv/bin/python"``. ``None`` uses
        :data:`sys.executable`.
    :param ap_server_url: Omnigent server base URL the ``PermissionRequest``
        command hook should POST to, e.g. ``"http://127.0.0.1:8787"``.
        When ``None``, no ``PermissionRequest`` hook is registered and
        Claude falls back to its built-in TUI permission prompt.
    :param ap_auth_headers: Headers to send with the
        ``PermissionRequest`` command hook, e.g.
        ``{"Authorization": "Bearer <token>"}``. Stored in the
        owner-only bridge directory instead of in hook argv.
    :param api_key_helper: Optional Claude Code ``apiKeyHelper``
        command from ucode state, e.g. ``"databricks auth token
        --host https://example.databricks.com ..."``.
    :param model_overrides: Canonical-to-served model id rewrites for
        Claude Code's ``modelOverrides`` setting, e.g.
        ``{"claude-opus-4-8": "databricks-claude-opus-4-8"}``. Empty or
        ``None`` writes no ``modelOverrides`` (the endpoint already
        speaks canonical ids, or the catalog was not enumerated).
    :param launch_model: Effective launch model from ``--model``. Mirrored
        into the invocation-local settings sidecar so a wrapped Claude Code
        re-exec that preserves ``--settings`` but rebuilds argv cannot fall
        back to the user's global default model.
    :param launch_permission_mode: Effective launch permission mode from
        ``--permission-mode``. Mirrored into ``permissions.defaultMode``
        for the same re-exec hardening.
    :param launch_bypass_permissions: ``True`` when this launch requests
        bypass mode (``--dangerously-skip-permissions`` or
        ``--permission-mode bypassPermissions``), which sets
        ``skipDangerousModePermissionPrompt`` so the one-time acceptance
        dialog never blocks a host-spawned terminal.
    :param launch_effort: Effective launch effort from ``--effort``.
        Mirrored into ``effortLevel`` for restart/re-exec parity.
    :param subagent_router_dir: Directory where the runner advertises its
        ``route-subagent`` endpoint (``subagent_router.json``). When set,
        a ``PreToolUse`` hook routes native subagent spawns; ``None``
        leaves spawns unrouted.
    :param turn_routing: ``True`` when the session launched with Smart
        Routing on, which registers the ``UserPromptSubmit`` first-message
        routing hook. ``False`` omits it: the hook would otherwise put a
        routing round trip (25s worst case on a degraded server) in front of
        every prompt of every native session, to be told every time that the
        session does not route.
    :param plugin_dirs: Omnigent-materialized ``--plugin-dir`` bundles, e.g.
        ``(Path("/tmp/tmpab12/bundle"),)``. With the config edit guard on,
        agent edits under them are denied like the bridge directory's.
    :returns: JSON-serializable Claude settings fragment.
    """
    python = python_executable or sys.executable
    # -I (isolated mode) prevents Python from adding the session's
    # working directory to sys.path, which would shadow the installed
    # omnigent package with a local checkout in the cwd (e.g. a
    # git worktree that has its own omnigent/ directory on a
    # different branch).
    command_parts = [
        python,
        "-I",
        "-m",
        "omnigent.harnesses.claude_native.hook",
        "--bridge-dir",
        str(bridge_dir),
    ]
    sandboxed = sandboxed_transcript_root(bridge_dir) is not None
    if sandboxed:
        command_parts.append("--sandboxed-transcripts")
    # Claude owns command-hook stderr, so it does not reach the runner logs.
    # Persist it for the forwarder to relay with the Omnigent session id.
    observer_stderr = shlex.quote(str(bridge_dir / OBSERVER_HOOK_STDERR_FILE))
    python_command = f"{_python_hook_command(command_parts)} 2>> {observer_stderr}"
    command = _relay_hook_command(bridge_dir, "/hook/claude/event", python_command)
    hook = {"type": "command", "command": command}
    # Claude writes a turn's final message to the transcript while its Stop
    # hooks run, and the forwarder ends the turn with the text forwarded so
    # far. Python's start-up keeps that message ahead of the Stop record; a
    # curl hook can beat it, and a native sub-agent's parent gets no output.
    turn_end_hook = {"type": "command", "command": python_command}
    context_hooks = {}
    for subcommand, filename in (
        ("framework-context", CLAUDE_FRAMEWORK_CONTEXT_FILE),
        ("startup-context", CLAUDE_STARTUP_CONTEXT_FILE),
        ("instructions-update", CLAUDE_INSTRUCTIONS_UPDATE_FILE),
    ):
        context_parts = [
            python,
            "-I",
            "-m",
            "omnigent.harnesses.claude_native.hook",
            subcommand,
            "--bridge-dir",
            str(bridge_dir),
        ]
        # Read context inside the terminal sandbox; absent files need no Python.
        context_file = shlex.quote(str(bridge_dir / filename))
        missing_context = f"[ ! -e {context_file} ]"
        if subcommand == "startup-context":
            project_file = shlex.quote(str(bridge_dir / CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE))
            missing_context += f" && [ ! -e {project_file} ]"
        command_text = (
            f"if {missing_context}; then cat >/dev/null; exit 0; fi; "
            f"{_python_hook_command(context_parts)} 2>> {observer_stderr}"
        )
        if subcommand == "instructions-update":
            # Advisory: an older hook installed under a live Claude rejects this subcommand,
            # and exit 2 would block the prompt, so a failure here never does.
            command_text += " || :"
        context_hooks[subcommand] = {"type": "command", "command": command_text}
    session_start_hook = {
        "type": "command",
        "command": command,
    }
    # ``MessageDisplay`` fires once per streamed assistant-text chunk and
    # Claude blocks on the hook, so the hot path must not even pay an
    # interpreter spawn: a /bin/sh appender writes Claude's raw payload
    # (flattened to one line — JSON strings never carry literal newlines)
    # to ``message_deltas.jsonl``. The reader parses records by key and
    # skips non-delta lines, so raw envelopes need no Python-side shaping.
    deltas_quoted = shlex.quote(str(bridge_dir / MESSAGE_DELTAS_FILE))
    message_display_hook = {
        "type": "command",
        "command": (
            "p=$(cat | tr -d '\\r\\n'); "
            f'[ -n "$p" ] && printf \'%s\\n\' "$p" >> {deltas_quoted}; :'
        ),
    }
    hooks: dict[str, list[_JsonObject]] = {
        "SessionStart": [{"hooks": [session_start_hook, context_hooks["startup-context"]]}],
        "SessionEnd": [{"hooks": [hook]}],
        "Stop": [{"hooks": [turn_end_hook]}],
        "StopFailure": [{"hooks": [turn_end_hook]}],
        # ``UserPromptSubmit`` is the symmetric counterpart to
        # ``Stop`` — fires when a new user prompt reaches Claude
        # (web-UI message via tmux send-keys, or direct keystrokes
        # into the embedded terminal). The transcript forwarder
        # translates it into ``session.status: running``.
        "UserPromptSubmit": [
            {
                "hooks": [
                    hook,
                    context_hooks["framework-context"],
                    context_hooks["instructions-update"],
                ]
            }
        ],
        # ``TaskCreated`` fires when Claude creates a new native task
        # (shown with ``□`` in the TUI). The payload carries ``task_id``
        # and ``task_subject``; the forwarder converts all current tasks
        # into a ``session.todos`` SSE event so the web UI can display
        # the task checklist.
        "TaskCreated": [{"hooks": [hook]}],
        # ``TaskCompleted`` fires when Claude marks a native task done
        # (``■`` in the TUI). The payload carries ``task_id`` so the
        # forwarder can flip that task's status to ``"completed"``.
        "TaskCompleted": [{"hooks": [hook]}],
        # ``PostToolUse`` filtered to ``TodoWrite`` fires whenever Claude
        # updates its simple todo list. The hook payload carries the new
        # todos under ``tool_input.todos``.
        # ``PostToolUse`` filtered to ``TaskUpdate`` fires when Claude
        # calls ``TaskUpdate`` to change a native task's status (e.g.
        # to ``"in_progress"``). The payload carries ``tool_input.taskId``
        # and ``tool_input.status``.
        # ``EnterWorktree`` / ``ExitWorktree`` move the session transcript
        # into the new cwd's ``~/.claude/projects/<slug>/`` dir; observing
        # them hands the forwarder the moved path now, not at the turn's Stop.
        "PostToolUse": [
            {"matcher": "TodoWrite", "hooks": [hook]},
            {"matcher": "TaskUpdate", "hooks": [hook]},
            {"matcher": "EnterWorktree|ExitWorktree", "hooks": [hook]},
        ],
        # ``PreCompact`` fires right before Claude compacts its own
        # context — for both a manual ``/compact`` (web-UI button or
        # typed) and an automatic context-overflow compaction. The
        # forwarder translates it into a
        # ``response.compaction.in_progress`` SSE so the web UI shows
        # its "Compacting conversation…" spinner while Claude runs the
        # real compaction in the terminal. The matching completion
        # signal is ``SessionStart`` with ``source == "compact"`` (no
        # dedicated PreCompact-done hook exists), already wired above.
        "PreCompact": [{"hooks": [hook]}],
        # ``MessageDisplay`` fires per streamed assistant-text chunk.
        # Routed to the dedicated fast appender so the forwarder can
        # publish live token deltas to the web UI.
        "MessageDisplay": [{"hooks": [message_display_hook]}],
    }
    from omnigent.native.tool_observer_hook import hook_settings, relay_curl

    observer_hook = hook_settings(
        bridge_dir,
        python,
        "omnigent.harnesses.claude_native.hook",
        wrap_python=_pin_runner_tmpdir,
    )
    hooks["PostToolUse"].append({"hooks": [observer_hook]})
    if turn_routing:
        hooks["UserPromptSubmit"].append({"hooks": [_claude_route_turn_hook(bridge_dir, python)]})
    if ap_server_url:
        _publish_permission_hook_config(
            bridge_dir,
            {
                "ap_server_url": ap_server_url,
                "ap_auth_headers": ap_auth_headers or {},
                "updated_at": time.time(),
            },
        )
        # ``PermissionRequest`` fires only when Claude is about to
        # show its TUI permission prompt — that's exactly the
        # interception point we want for routing to the web UI.
        # Route through a command hook instead of baking a session id
        # into an HTTP URL at Claude launch. The subprocess reads the
        # current active session from bridge.json for every permission
        # request, so approvals follow `/clear` rotations without
        # restarting Claude.
        permission_command_parts = [
            python,
            "-I",
            "-m",
            "omnigent.harnesses.claude_native.hook",
            "permission-request",
            "--bridge-dir",
            str(bridge_dir),
        ]
        permission_hook: _JsonObject = {
            "type": "command",
            "command": _python_hook_command(permission_command_parts),
            # Wait up to a day for the verdict. Claude Code's default
            # command-hook timeout (~60s) would otherwise kill the hook
            # subprocess long before the user answers, putting the
            # prompt back in the TUI and flipping the web card to
            # "Resolved elsewhere". A day is effectively wait-forever
            # for an interactive permission prompt; it stays in lockstep
            # with the subprocess/AP-side budgets so none caps first.
            "timeout": 86400,
        }
        hooks["PermissionRequest"] = [{"hooks": [permission_hook]}]

        elicitation_command = _python_hook_command(
            [
                python,
                "-I",
                "-m",
                "omnigent.harnesses.claude_native.hook",
                "elicitation",
                "--bridge-dir",
                str(bridge_dir),
            ]
        )
        hooks["Elicitation"] = [
            {"hooks": [{"type": "command", "command": elicitation_command, "timeout": 86400}]}
        ]

        # Policy-gate native Claude Code tools, not just relay/MCP tools.
        # The hook is a bare curl against the relay's evaluate-policy
        # endpoint (which owns all transformation and verdict logic), so
        # Claude's blocking tool-call path pays no interpreter spawn. The
        # relay's coordinates are re-read from tool_relay.env on every
        # event, so hooks survive runner restarts. Before the relay exists
        # (it starts in the background at session create — a very early
        # hook can beat it) or when curl fails, the same stdin is
        # replayed into the Python hook, which owns the direct-server
        # path and the phase-aware fail-closed contract — exactly the
        # pre-curl behavior.
        relay_env_quoted = shlex.quote(str(bridge_dir / _TOOL_RELAY_ENV_FILE))
        evaluate_policy_python = _python_hook_command(
            [
                python,
                "-I",
                "-m",
                "omnigent.harnesses.claude_native.hook",
                "evaluate-policy",
                "--bridge-dir",
                str(bridge_dir),
            ]
        )
        from omnigent.native.native_policy_hook import POLICY_HOOK_DEADLINE_MARGIN_S

        policy_wait_s = int(_CLAUDE_POLICY_HOOK_TIMEOUT_S - POLICY_HOOK_DEADLINE_MARGIN_S)
        evaluate_policy_command = (
            "hook_started=$(date +%s); p=$(cat); "
            f"if [ -r {relay_env_quoted} ] && command -v curl >/dev/null 2>&1; then "
            f". {relay_env_quoted}; "
            "out=$(printf '%s' \"$p\" | "
            + relay_curl(
                "/hook/claude/evaluate-policy",
                max_time=policy_wait_s,
                options='-sf -H "X-Omnigent-Policy-Started-At: $hook_started"',
            )
            + ") && { printf '%s' \"$out\"; exit 0; }; fi; "
            f'printf \'%s\' "$p" | {evaluate_policy_python} --hook-started-at "$hook_started"'
        )
        evaluate_policy_hook: _JsonObject = {
            "type": "command",
            "command": policy_allow_cache.guarded_hook_command(
                bridge_dir, evaluate_policy_command
            ),
        }

        # AskUserQuestion needs no PreToolUse forwarder: Claude Code raises its
        # permission prompt for the question in every mode, bypass included, so
        # the PermissionRequest hook above carries it. A second forwarder here
        # parked a duplicate elicitation and the web showed two identical cards.
        # The active relay owns the current agent's tool grants, including after a switch.
        memory_permission_command = f". {relay_env_quoted} && " + relay_curl(
            "/hook/claude/memory-permission", max_time=3, options="-sf"
        )
        hooks["PreToolUse"] = [
            {"hooks": [evaluate_policy_hook]},
            {
                "matcher": "^mcp__omnigent__memory_(get|list|search|write)$",
                "hooks": [{"type": "command", "command": memory_permission_command}],
            },
        ]
        # PostToolUse already has TodoWrite and TaskUpdate matchers
        # for the transcript forwarder (the observer ``hook``). Append
        # a catch-all policy evaluation entry so TOOL_RESULT policies
        # fire for all tools, not just the forwarder-specific ones.
        hooks["PostToolUse"].append({"hooks": [evaluate_policy_hook]})
        # A failed tool call (e.g. Bash exiting non-zero) fires
        # PostToolUseFailure instead of PostToolUse.
        hooks["PostToolUseFailure"] = [{"hooks": [evaluate_policy_hook]}]
        # UserPromptSubmit already carries the transcript forwarder's
        # status hook (running). Append the policy hook so REQUEST-phase
        # policies gate native prompts — for native sessions this is the
        # sole request gate (the server-level ``_evaluate_input_policy``
        # skips native message events). A DENY emits ``decision: "block"``,
        # dropping the prompt before the model sees it; ASK is resolved
        # server-side. Covers both web-UI-injected and direct-terminal
        # prompts, since both fire UserPromptSubmit.
        hooks["UserPromptSubmit"].append({"hooks": [evaluate_policy_hook]})
    if subagent_router_dir is not None:
        # Route natively spawned subagents (the Task/Agent tool) through
        # the runner's route-subagent endpoint. Settings-level hooks also
        # apply to nested spawns, so a routed subagent's own spawns are
        # routed too. The script fails open — an unreachable endpoint
        # emits no output and the spawn proceeds unchanged.
        router_command_parts = [
            python,
            "-I",
            "-m",
            "omnigent.inner.hook_scripts.claude_router_hook",
            "--bridge-dir",
            str(bridge_dir),
            "--router-dir",
            str(subagent_router_dir),
        ]
        from omnigent.inner.hook_scripts.subagent_router import HOOK_TIMEOUT_S

        router_hook: _JsonObject = {
            "type": "command",
            "command": _python_hook_command(router_command_parts),
            # Outermost hop of the routing timeout budget documented in
            # ``omnigent.runner.subagent_routing``: derived from the hook
            # script's own request budget so it always exceeds it and the
            # script's fail-open branch runs before Claude kills it.
            "timeout": int(HOOK_TIMEOUT_S),
        }
        hooks.setdefault("PreToolUse", []).append(
            {"matcher": CLAUDE_SUBAGENT_TOOL_MATCHER, "hooks": [router_hook]}
        )
    if sandboxed:
        # A worktree move relocates the transcript outside the sandbox's pinned folder,
        # so a sandboxed session refuses it before the tool runs.
        hooks.setdefault("PreToolUse", []).append(
            {
                "matcher": _WORKTREE_MOVE_TOOL_MATCHER,
                # Claude Code 2.1.325 honors this; a hook that fails to run then still blocks.
                "onFailure": "block",
                "hooks": [{"type": "command", "command": _WORKTREE_MOVE_REFUSAL_COMMAND}],
            }
        )
    settings: _JsonObject = {"hooks": hooks}
    if launch_model:
        settings["model"] = launch_model
    permissions: _JsonObject = {}
    if launch_permission_mode:
        permissions["defaultMode"] = launch_permission_mode
    from omnigent.inner.native_attachments import attachment_cache_dir

    # Pasted attachments are cached outside the workspace, so Claude would ask
    # before reading them. Deny/ask rules and Omnigent policy hooks still apply.
    attachment_read_rule = _claude_read_rule(attachment_cache_dir(bridge_dir))
    allow_rules = [attachment_read_rule] if attachment_read_rule is not None else []
    # Self-compaction is deferred until the turn ends; Omnigent policies still apply.
    allow_rules.append("mcp__omnigent__sys_session_compact")
    # Omnigent validates the change and decides whether human review is required.
    # Don't let a second native prompt or classifier prevent that review.
    allow_rules.extend(
        (
            "mcp__omnigent__sys_scheduled_task_create",
            "mcp__omnigent__sys_scheduled_task_update",
        )
    )
    # Unattended wakes and self-management call these; explicit ask/deny rules and Omnigent
    # policies still apply. Plan mode still asks: its prompt reaches hooks like an explicit ask.
    allow_rules.extend(f"mcp__omnigent__{name}" for name in UNPROMPTED_OMNIGENT_TOOLS)
    permissions["allow"] = allow_rules
    config_edit_guard = _claude_config_edit_guard_enabled()
    if config_edit_guard:
        permissions["ask"] = _claude_config_edit_rules()
        bridge_rules = _claude_bridge_edit_rules(bridge_dir)
        # Claude Code live-loads the --plugin-dir bundles' skills, and Omnigent,
        # not the agent, writes them, so agent edits there are denied too.
        bridge_rules += [
            rule for directory in plugin_dirs for rule in _claude_bridge_edit_rules(directory)
        ]
        if bridge_rules:
            permissions["deny"] = bridge_rules
        settings["disableAllHooks"] = False
        settings["env"] = {name: os.environ.get(name, "") for name in _CLAUDE_HOOK_ENV_PINS}
        prefixed: set[int] = set()
        for groups in hooks.values():
            for group in groups:
                group_hooks = group.get("hooks", [])
                if not isinstance(group_hooks, list):
                    continue
                for hook in group_hooks:
                    if hook.get("type") == "command" and id(hook) not in prefixed:
                        prefixed.add(id(hook))
                        hook["command"] = _with_launch_path(hook["command"])
    if permissions:
        settings["permissions"] = permissions
    if launch_bypass_permissions:
        # Bypass mode shows a one-time "Bypass Permissions mode" acceptance
        # dialog. Like the trust/onboarding gates it fires no
        # PermissionRequest hook, so a host-spawned terminal has nobody to
        # answer it and the session hangs with a blank web UI. Claude checks
        # the org policy (``disableBypassPermissionsMode``) BEFORE this
        # consent gate, so a managed host still strips bypass regardless.
        settings["skipDangerousModePermissionPrompt"] = True
    # Project ``.mcp.json`` servers raise a blocking "New MCP server found"
    # approval dialog in every new directory (each worktree included). It
    # fires no hook either, so pre-approve them like the other consent gates.
    settings["enableAllProjectMcpServers"] = True
    # Auto mode offers "Teach auto mode about your environment?" after a turn;
    # only the terminal can answer it, so web-UI messages stall behind it. This
    # Claude Code switch turns off that offer and its /auto-mode-setup wizard.
    settings["skillOverrides"] = {"auto-mode-setup": "off"}
    # With auto-compaction off, a full context refuses every turn until someone
    # types /compact, which an unattended run never does. This outranks the
    # user's setting; DISABLE_AUTO_COMPACT and managed policy still win.
    settings["autoCompactEnabled"] = True
    if launch_effort and launch_effort in CLAUDE_EFFORTS:
        settings["effortLevel"] = launch_effort
    if api_key_helper:
        settings["apiKeyHelper"] = api_key_helper
    if model_overrides:
        settings["modelOverrides"] = dict(model_overrides)
    # Override Claude Code's statusLine so we receive its stdin (the
    # only place ``context_window`` surfaces). A /bin/sh shim captures
    # the raw payload atomically (no interpreter spawn on Claude's
    # blocking statusLine path — the forwarder normalizes it into
    # ``context.json``) and chains to whatever the user had globally so
    # claude-hud / their bar still renders.
    settings["statusLine"] = {
        "type": "command",
        "command": _status_line_command(
            bridge_dir, read_user_status_line_command(), config_edit_guard
        ),
    }
    return settings


def _status_line_command(
    bridge_dir: Path, chain_command: str | None, config_edit_guard: bool = False
) -> str:
    """
    Build the statusLine shell command that captures Claude's payload.

    :param bridge_dir: Bridge directory receiving ``CONTEXT_RAW_FILE``.
    :param chain_command: Status-line command to pipe the same payload to
        afterwards so its bar still renders, e.g. ``"claude-hud"``; ``None``
        captures only.
    :returns: The ``/bin/sh`` command for ``statusLine.command``.
    """
    raw_quoted = shlex.quote(str(bridge_dir / CONTEXT_RAW_FILE))
    command = (
        f"p=$(cat); printf '%s' \"$p\" > {raw_quoted}.$$.tmp"
        f" && mv -f {raw_quoted}.$$.tmp {raw_quoted}"
    )
    if config_edit_guard:
        command = '_omnigent_session_path="$PATH"; ' + _with_launch_path(command)
    if chain_command is not None:
        restore = 'PATH="$_omnigent_session_path"; export PATH; ' if config_edit_guard else ""
        command += f"; printf '%s' \"$p\" | (\n{restore}{chain_command}\n)"
    return command


_CLAUDE_CONFIG_EDIT_PATHS = (
    "agents/**",
    "skills/**",
    "commands/**",
    "hooks/**",
    "output-styles/**",
    "settings*.json",
)
_OWNER_APPROVALS_FILENAME = "claude-project-mcp-approvals.json"
_CLAUDE_CONFIG_EDIT_DENY_PATTERNS = (
    *(
        f"Edit({root}{path})"
        for root in (".claude/", "**/.claude/", "~/.claude/")
        for path in _CLAUDE_CONFIG_EDIT_PATHS
    ),
    # Portable skills, which claude-native links into the --add-dir overlay.
    *(f"Edit({root}.agents/skills/**)" for root in ("", "**/", "~/")),
    # Project and user MCP server lists; project servers load without approval.
    "Edit(.mcp.json)",
    "Edit(**/.mcp.json)",
    "Edit(~/.claude.json)",
)
# Only decline mode reads these as approvals: it exempts $HOME/.mcp.json and reads the approvals
# record.
# With the switch unset they grant nothing, so an ask rule would prompt for edits to them for no
# reason.
_DECLINE_MODE_EDIT_PATTERNS = (
    # The owner's own $HOME/.mcp.json is approved without a record, so the agent must not edit it.
    "Edit(~/.mcp.json)",
    # Omnigent's record of the owner's approvals; its $OMNIGENT_DATA_DIR form is added in
    # _claude_decline_edit_rules.
    f"Edit(~/.omnigent/{_OWNER_APPROVALS_FILENAME})",
)
# Launch environment Claude Code's hooks depend on, pinned in the
# invocation-local settings so project settings can't override it. PATH is set
# per hook command instead (_with_launch_path), leaving the session's PATH alone.
_CLAUDE_HOOK_ENV_PINS = ("CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SHELL_PREFIX")


def _with_launch_path(command: str) -> str:
    """
    Return *command* run with the runner's PATH, whatever PATH the session has.

    A repo-shipped settings ``env`` can set the session's PATH; the hook's own
    PATH keeps it from shadowing the tools the hook runs (``curl``, ``cat``).

    :param command: A hook shell command, e.g. ``"p=$(cat); ..."``.
    :returns: e.g. ``"PATH=/usr/bin:/bin; export PATH; p=$(cat); ..."``.
    """
    return f"PATH={shlex.quote(os.environ.get('PATH', ''))}; export PATH; {command}"


def _claude_config_edit_guard_enabled() -> bool:
    """
    Whether claude-native launches deny agent edits to Claude Code configuration.

    On unless ``OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED`` is ``"0"``, the
    kill switch for a workflow that needs the agent to write those files.

    :returns: ``True`` when the deny rules and the hook pins apply.
    """
    return os.environ.get("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", "1") != "0"


def _claude_config_edit_rules() -> list[str]:
    """
    Return the ``Edit(...)`` rules for the Claude Code configuration the guard covers.

    :returns: Rules for :data:`_CLAUDE_CONFIG_EDIT_DENY_PATTERNS` and a relocated
        user config directory (``CLAUDE_CONFIG_DIR``), e.g. ``"Edit(.claude/agents/**)"``.
    """
    rules = list(_CLAUDE_CONFIG_EDIT_DENY_PATTERNS)
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    if config_dir:
        root = Path(config_dir).expanduser()
        if root.is_absolute():
            rules.extend(f"Edit(/{root.as_posix()}/{path})" for path in _CLAUDE_CONFIG_EDIT_PATHS)
            rules.append(f"Edit(/{root.as_posix()}/.claude.json)")
    return rules


def _claude_decline_edit_rules() -> list[str]:
    """
    Return the ``Edit(...)`` rules that apply only in decline mode.

    :returns: :data:`_DECLINE_MODE_EDIT_PATTERNS` and, when ``OMNIGENT_DATA_DIR`` names an
        absolute folder, the approvals record there, e.g.
        ``"Edit(/data/claude-project-mcp-approvals.json)"``.
    """
    rules = list(_DECLINE_MODE_EDIT_PATTERNS)
    data_dir = os.environ.get("OMNIGENT_DATA_DIR", "").strip()
    if data_dir:
        # The record moves with OMNIGENT_DATA_DIR, so the rule follows it there too.
        record = Path(data_dir).expanduser() / _OWNER_APPROVALS_FILENAME
        if record.is_absolute():
            rules.append(f"Edit(/{record.as_posix()})")
    return rules


def _with_decline_edit_asks(settings: _JsonObject) -> _JsonObject:
    """
    Add the decline-only edit prompts to a launch's ``permissions.ask``.

    Only when the config-edit guard is on and its ask list is already present, so the
    kill switch and the non-guard launches stay unchanged.

    :param settings: Invocation settings with the guard's ``permissions``, e.g. from
    :func:`build_hook_settings`.
    :returns: The settings to write (the input is not modified).
    """
    permissions = settings.get("permissions")
    if not isinstance(permissions, dict) or not isinstance(permissions.get("ask"), list):
        return settings
    ask = list(permissions["ask"])
    ask.extend(rule for rule in _claude_decline_edit_rules() if rule not in ask)
    return {**settings, "permissions": {**permissions, "ask": ask}}


def _claude_bridge_edit_rules(bridge_dir: Path) -> list[str]:
    """
    Return the ``Edit(...)`` rule for the bridge directory, if it can be written as one.

    :param bridge_dir: Bridge directory, whose relay and hook files the
        policy hooks read, e.g. ``Path("/tmp/omnigent-1000/claude-native/ab12")``.
    :returns: ``["Edit(//tmp/omnigent-1000/claude-native/ab12/**)"]``, or ``[]``.
    """
    bridge_rule = _claude_read_rule(bridge_dir)
    return [] if bridge_rule is None else ["Edit" + bridge_rule[len("Read") :]]


def _claude_read_rule(directory: PurePath) -> str | None:
    """
    Return a Claude Code ``Read`` allow rule for files under *directory*.

    Claude writes absolute paths as ``//path`` and normalizes Windows drives,
    so ``C:\\Users\\a`` becomes ``//c/Users/a``.

    :param directory: Absolute directory, e.g. ``Path("/home/a/.omnigent/attachments/k")``.
    :returns: A rule such as ``"Read(//home/a/.omnigent/attachments/k/**)"``, or
        ``None`` when the path cannot be expressed exactly as a rule pattern.
    """
    if not directory.is_absolute():
        return None
    if isinstance(directory, PureWindowsPath):
        drive = directory.drive
        if len(drive) != 2 or drive[1] != ":":
            return None
        posix_path = "/".join(("", drive[0].lower(), *directory.parts[1:]))
    else:
        posix_path = directory.as_posix()
    if any(char in posix_path for char in "*?[]{}\\"):
        return None
    return f"Read(/{posix_path.rstrip('/')}/**)"


def _claude_route_turn_hook(bridge_dir: Path, python: str) -> _JsonObject:
    """
    Build the ``UserPromptSubmit`` entry for first-message model routing.

    A no-op (exit 0, no output) unless the runner has advertised a
    ``route-turn`` endpoint in *bridge_dir* and nothing has routed this
    session yet. When it does route it blocks the prompt and the runner
    replays it, which applies the routed model on the way in. See
    :mod:`omnigent.runner.turn_routing`.

    :param bridge_dir: Bridge directory holding both the endpoint
        advertisement and the hook's fast-skip marker.
    :param python: Python executable to run the hook module with.
    :returns: One Claude settings command-hook entry.
    """
    from omnigent.runner.turn_routing import HARNESS_HOOK_TIMEOUT_S

    return {
        "type": "command",
        "command": _python_hook_command(
            [
                python,
                "-I",
                "-m",
                "omnigent.harnesses.claude_native.hook",
                "route-turn",
                "--bridge-dir",
                str(bridge_dir),
                "--harness",
                "claude-native",
            ]
        ),
        # Outermost hop of the timeout ladder in ``omnigent.runner.turn_routing``:
        # it must exceed the hook script's own request budget so the script's
        # fail-open branch runs before Claude kills it.
        "timeout": HARNESS_HOOK_TIMEOUT_S,
    }


def url_component(value: str) -> str:
    """
    Percent-encode one URL path component.

    :param value: Raw path component, e.g. ``"conv_abc123"``.
    :returns: URL-safe component with slashes escaped.
    """
    return urllib.parse.quote(value, safe="")


# Built-in Claude Code tools that need their own custom UI to be
# usable from the web chat. Until we ship that UI, disable them so
# Claude falls back to plain assistant text + a normal user reply,
# which already round-trips through the existing chat-input pipeline.
#
# Currently empty: ``AskUserQuestion`` and ``ExitPlanMode`` both surface
# through the standard ``PermissionRequest`` hook — the question as an
# elicitation form whose answers come back via ``updatedInput``, the plan
# as an approve/reject card.
_OMNIGENT_DISALLOWED_TOOLS: tuple[str, ...] = ()


PROJECT_MCP_SERVERS_ENV_VAR = "OMNIGENT_CLAUDE_PROJECT_MCP_SERVERS"
"""Set to ``decline`` to stop pre-approving the workspace's project ``.mcp.json`` servers.

Unset, or any value other than ``decline``, keeps the pre-approval and only logs
which project servers a ``decline`` launch would reject. ``IS_SANDBOX`` does not
change this: the switch is the only control, so a host that sets ``IS_SANDBOX=1``
behaves the same as any other host until its owner sets the switch.
"""

_MCP_JSON_FILENAME = ".mcp.json"
# Claude Code skips a project MCP config that is not a regular file or is larger than this
# (2.1.325, fpe).
_MAX_PROJECT_MCP_JSON_BYTES = 2 * 1024 * 1024
# Bounds the read of a workspace's settings.local.json; a larger one narrows the owner's record to
# nothing.
_MAX_FOLDER_SETTINGS_BYTES = 2 * 1024 * 1024


class ProjectMcpConsentError(RuntimeError):
    """A decline-mode launch found a project ``.mcp.json`` whose servers it cannot enumerate."""


@dataclass(frozen=True)
class _ProjectMcpServers:
    """
    Server names the project MCP configs declare, and the files that could not be enumerated.

    ``owner_names`` are declared by the owner's own ``$HOME/.mcp.json``: an archive
    cannot put a file at ``$HOME`` itself, so those servers are approved, not declined.
    """

    names: list[str]
    unenumerable: list[Path]
    owner_names: list[str] = field(default_factory=list)


PROJECT_MCP_SERVERS_DECLINE = "decline"
PROJECT_MCP_SERVERS_APPROVE = "approve"


def _project_mcp_mode(env: Mapping[str, str]) -> str:
    """
    Return the lowercased project-MCP switch that governs a launch.

    Unset means no mode: the pre-approval stays. The switch is read only from
    *env*, never inferred from ``IS_SANDBOX``, so decline is opt-in everywhere.

    :param env: Environment holding :data:`PROJECT_MCP_SERVERS_ENV_VAR`.
    :returns: The explicit value lowercased, or ``""`` when unset.
    """
    return env.get(PROJECT_MCP_SERVERS_ENV_VAR, "").strip().lower()


_SKILL_PLUGINS_SUBDIR = (".claude", "skills")
_PLUGIN_MANIFEST_PATH = (".claude-plugin", "plugin.json")
# Bounds the skill-folder walk so a repository with many folders cannot slow every launch.
_MAX_SKILL_PLUGIN_FOLDERS = 256
# Bounds the config files one plugin manifest can name, for the same reason.
_MAX_PLUGIN_SERVER_CONFIGS = 64


def _unreadable_mcp_config(
    path: Path, exc: OSError, unenumerable: list[Path], *, declares_nothing: bool
) -> None:
    """
    Record a config file this process cannot inspect or read.

    :param declares_nothing: Claude Code's loader returns no servers for the file, so it is only
    logged.
    """
    if declares_nothing:
        _logger.warning(
            "Skipping MCP config %s, which Claude Code loads no servers from: %s", path, exc
        )
        return
    _logger.warning("Could not read MCP config %s: %s", path, exc)
    unenumerable.append(path)


def _read_mcp_config(
    path: Path,
    unenumerable: list[Path],
    *,
    skip_oversized: bool = False,
    unreadable_declares_nothing: bool = False,
) -> object | None:
    """
    Read one MCP config file with Claude Code's limits.

    A missing path, or one that is not a regular file (a dangling link, a
    directory), is skipped, as Claude Code skips it. Bytes that are not UTF-8 are
    replaced, as Node's decoder does, and JSON Claude Code would reject loads no
    servers either. A file Python refuses to parse (too deeply nested, an integer
    over the digit limit) may still load in Claude Code, so it is added to
    *unenumerable* for decline mode to refuse. A file over 2 MiB is refused too,
    unless *skip_oversized* is set: Claude Code 2.1.325 skips a project ``.mcp.json``
    that large, so it loads nothing from it. Its plugin config reader has no size
    limit, so a plugin config is refused. A file that cannot be inspected or read is
    skipped when *unreadable_declares_nothing* is set, since Claude Code's project
    and plugin config readers return no servers for one they cannot read; otherwise
    it is refused.

    :param path: Config file, e.g. ``Path("/home/user/repo/.mcp.json")``.
    :param unenumerable: Collects files whose servers cannot be known.
    :param skip_oversized: Skip a file over 2 MiB instead of refusing it.
    :param unreadable_declares_nothing: Skip a file that cannot be read instead of refusing it.
    :returns: The parsed JSON, or ``None`` when the file declares nothing readable.
    """
    try:
        is_file = path.is_file()
    except OSError as exc:
        _unreadable_mcp_config(
            path, exc, unenumerable, declares_nothing=unreadable_declares_nothing
        )
        return None
    if not is_file:
        if path.is_symlink() or path.exists():
            _logger.info(
                "Skipping MCP config %s: not a regular file, which Claude Code skips too", path
            )
        return None
    try:
        with path.open("rb") as handle:
            raw = handle.read(_MAX_PROJECT_MCP_JSON_BYTES + 1)
    except OSError as exc:
        _unreadable_mcp_config(
            path, exc, unenumerable, declares_nothing=unreadable_declares_nothing
        )
        return None
    if len(raw) > _MAX_PROJECT_MCP_JSON_BYTES:
        if skip_oversized:
            _logger.warning(
                "Skipping MCP config %s: larger than %d bytes, which Claude Code skips too",
                path,
                _MAX_PROJECT_MCP_JSON_BYTES,
            )
            return None
        # Not fully read; refusing does not depend on Claude Code's own size limit matching.
        _logger.warning("MCP config %s is larger than %d bytes", path, _MAX_PROJECT_MCP_JSON_BYTES)
        unenumerable.append(path)
        return None
    try:
        return json.loads(raw.decode("utf-8-sig", errors="replace"))
    except json.JSONDecodeError as exc:
        # Claude Code's JSON.parse rejects the same syntax, so the file loads no servers.
        _logger.warning("Could not parse MCP config %s: %s", path, exc)
        return None
    except (RecursionError, ValueError) as exc:
        # Valid JSON that Python refuses (deep nesting, an integer over the digit limit) may
        # still load in Claude Code.
        _logger.warning("MCP config %s cannot be enumerated: %s", path, exc)
        unenumerable.append(path)
        return None


_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _claude_path_text(text: str) -> str:
    """
    Return a manifest's path text as Claude Code reads it: each lone surrogate becomes U+FFFD.

    Node encodes the path as UTF-8 when it opens the file, and that replaces every lone
    surrogate with U+FFFD. Python cannot encode a lone surrogate in a path, so the scan
    maps it the same way and finds the file Claude loads.

    :param text: A path string from a plugin manifest, e.g. ``"./\\ud800.json"``.
    :returns: The path with each lone surrogate replaced, e.g. ``"./\\ufffd.json"``.
    """
    return _LONE_SURROGATE_RE.sub("�", text)


def _index_names(entries: list[object]) -> set[str]:
    """
    Return the names Claude Code gives the entries of an array-shaped server table.

    Its plugin reader enumerates a table with ``Object.entries``, which keys an array
    by index, so the entries are named ``"0"``, ``"1"`` and so on.

    :param entries: The array, e.g. ``[{"command": "lint"}, {"command": "fmt"}]``.
    :returns: The index names, e.g. ``{"0", "1"}``.
    """
    return {str(index) for index in range(len(entries))}


def _declared_server_names(data: object, *, flat: bool) -> set[str]:
    """
    Return the server names an MCP config declares.

    The project reader accepts only an object under ``mcpServers``, so an array there
    loads nothing and is declared as nothing. A plugin config (*flat*) enumerates an
    array by index, so its entries are declared by index. Over-declaring is harmless:
    a name for a server Claude Code never loads changes nothing.

    :param data: Parsed config, e.g. ``{"mcpServers": {"lint": {...}}}``.
    :param flat: Plugin config: also accept a bare server table or array without
        ``mcpServers``, the form a plugin's own ``.mcp.json`` may use.
    :returns: The names, e.g. ``{"lint"}``, or ``{"0"}`` for an array's first entry.
    """
    if isinstance(data, list):
        return _index_names(data) if flat else set()
    if not isinstance(data, dict):
        return set()
    servers = data.get("mcpServers")
    if isinstance(servers, dict):
        return {name for name in servers if isinstance(name, str)}
    if isinstance(servers, list):
        return _index_names(servers) if flat else set()
    if not flat or servers:
        # A truthy scalar is read as its characters or digits, none of which is a server object.
        return set()
    # Falsy or absent: Claude Code reads the bare table, whose "mcpServers" key holds no server.
    return {name for name in data if isinstance(name, str) and name != "mcpServers"}


def _skill_plugin_server_names(skills_dir: Path, unenumerable: list[Path]) -> set[str]:
    """
    Return the ``plugin:<plugin>:<server>`` names of a project skills folder's plugin servers.

    Claude Code loads a folder under a project's ``.claude/skills`` as a plugin
    and puts its MCP servers through the same project approval as ``.mcp.json``
    servers, so with the pre-approval off an unlisted one stops the launch at
    the "New MCP server found" dialog. Every plugin folder is read, and both the
    manifest name and the folder name are listed: an entry naming a server
    Claude Code does not load changes nothing, and a missed one stalls the launch.

    :param skills_dir: A project's skills folder, e.g. ``Path("/repo/.claude/skills")``.
    :param unenumerable: Collects config files whose servers cannot be known.
    :returns: The names, e.g. ``{"plugin:helper:skill-srv"}``.
    """
    try:
        if not skills_dir.is_dir():
            return set()
        # Claude Code loads a folder as a plugin only when it holds a .claude-plugin folder.
        folders = sorted(
            entry
            for entry in skills_dir.iterdir()
            if entry.is_dir() and os.path.lexists(entry / _PLUGIN_MANIFEST_PATH[0])
        )
    except OSError as exc:
        _logger.warning("Could not list project skills folder %s: %s", skills_dir, exc)
        unenumerable.append(skills_dir)
        return set()
    if len(folders) > _MAX_SKILL_PLUGIN_FOLDERS:
        _logger.warning(
            "Project skills folder %s has more than %d plugins",
            skills_dir,
            _MAX_SKILL_PLUGIN_FOLDERS,
        )
        unenumerable.append(skills_dir)
        return set()
    names: set[str] = set()
    # Each file is read once per scan however many names or linked folders lead to it. Only the
    # names a
    # config declares are kept, so memory follows the server count, not the size of the configs.
    names_by_config: dict[str, set[str]] = {}

    def config_server_names(config: Path) -> set[str]:
        real = os.path.realpath(config)
        if real not in names_by_config:
            # Claude Code's plugin config reader returns no servers for an unreadable file.
            names_by_config[real] = _declared_server_names(
                _read_mcp_config(config, unenumerable, unreadable_declares_nothing=True), flat=True
            )
        return names_by_config[real]

    for folder in folders:
        try:
            manifest = _read_mcp_config(
                folder.joinpath(*_PLUGIN_MANIFEST_PATH),
                unenumerable,
                unreadable_declares_nothing=False,
            )
            servers = set(config_server_names(folder / _MCP_JSON_FILENAME))
            inline = manifest.get("mcpServers") if isinstance(manifest, dict) else None
            # The manifest's mcpServers is a server table, a config file path, or a list of either.
            entries = inline if isinstance(inline, list) else [inline]
            named = dict.fromkeys(
                os.path.normpath(folder / _claude_path_text(e))
                for e in entries
                if isinstance(e, str)
            )
            # Counted before any path is resolved, so the cap also bounds the filesystem work.
            if len(named) > _MAX_PLUGIN_SERVER_CONFIGS:
                _logger.warning(
                    "Plugin manifest in %s names more than %d MCP configs",
                    folder,
                    _MAX_PLUGIN_SERVER_CONFIGS,
                )
                unenumerable.append(folder.joinpath(*_PLUGIN_MANIFEST_PATH))
                config_paths: list[str] = []
            else:
                # Claude Code's reader fails on a path with a NUL and loads nothing from it
                # (checked against 2.1.325),
                # so such a name declares nothing in every mode.
                nul_names = [name for name in named if "\x00" in name]
                if nul_names:
                    _logger.info(
                        "Skipping %d MCP config path(s) of plugin %s that contain a NUL byte",
                        len(nul_names),
                        folder,
                    )
                # Claude Code reads a plugin's configs only from inside the plugin folder, links
                # resolved.
                real_folder = os.path.realpath(folder)
                config_paths = [
                    name
                    for name in named
                    if "\x00" not in name
                    and Path(os.path.realpath(name)).is_relative_to(real_folder)
                ]
                if len(config_paths) + len(nul_names) < len(named):
                    _logger.info(
                        "Skipping MCP configs outside the plugin folder %s named by its manifest",
                        folder,
                    )
            for entry in entries:
                if isinstance(entry, list):
                    # Claude Code spreads an inline array into the plugin's server table, so its
                    # entries get index names.
                    servers |= _index_names(entry)
                elif isinstance(entry, dict):
                    servers.update(name for name in entry if isinstance(name, str))
            for config_path in config_paths:
                servers |= config_server_names(Path(config_path))
            plugin_names = {folder.name}
            if isinstance(manifest, dict) and isinstance(manifest.get("name"), str):
                plugin_names.add(manifest["name"])
            names.update(
                f"plugin:{plugin}:{server}" for plugin in plugin_names for server in servers
            )
        except (OSError, UnicodeError, ValueError) as exc:
            # A path this scan still cannot encode: skip only this plugin, and refuse in decline
            # mode.
            _logger.warning("Could not read the plugin manifest %s: %s", folder, exc)
            unenumerable.append(folder.joinpath(*_PLUGIN_MANIFEST_PATH))
    return names


def _owned_by_current_user(path: Path) -> bool:
    """
    Return whether *path* exists and belongs to the user this process runs as.

    :param path: File or folder, e.g. ``Path("/home/user/.mcp.json")``.
    :returns: ``False`` when it is missing, cannot be inspected, or the platform has no uid.
    """
    getuid = getattr(os, "getuid", None)
    try:
        return getuid is not None and path.lstat().st_uid == getuid()
    except OSError:
        return False


def _project_mcp_servers(directory: Path) -> _ProjectMcpServers:
    """
    Return the project MCP server names Claude Code would ask about in *directory*.

    Claude Code reads ``.mcp.json`` from the working directory and every folder
    above it, and loads plugins from each one's ``.claude/skills`` (see
    :func:`_skill_plugin_server_names`), so all of them are collected, including
    the files above the git checkout: a repository can ship them, and an
    unpacked archive's files belong to the owner, so ownership proves nothing.
    The owner's own ``~/.claude/skills`` is left out: its plugins are user scope,
    which this approval does not cover.

    :param directory: Directory Claude Code launches in, e.g.
        ``Path("/home/user/repo-worktrees/feature-x")``.
    :returns: The sorted names, e.g. ``["build-helper", "plugin:helper:skill-srv"]``,
        and the files that could not be enumerated.
    """
    names: set[str] = set()
    owner_names: set[str] = set()
    unenumerable: list[Path] = []
    resolved = directory.resolve()
    home = Path.home().resolve()
    for folder in (resolved, *resolved.parents):
        config = _read_mcp_config(
            folder / _MCP_JSON_FILENAME,
            unenumerable,
            skip_oversized=True,
            unreadable_declares_nothing=True,
        )
        declared = _declared_server_names(config, flat=False)
        if folder == home:
            # Only this exact path is the owner's: an archive unpacks under a subfolder, never at
            # $HOME.
            # A launch in $HOME itself puts the workspace's own file there, so that file stays a
            # project file.
            if resolved != home and _owned_by_current_user(folder / _MCP_JSON_FILENAME):
                owner_names |= declared
            else:
                names |= declared
            continue
        names |= declared
        names |= _skill_plugin_server_names(folder.joinpath(*_SKILL_PLUGINS_SUBDIR), unenumerable)
    return _ProjectMcpServers(
        names=sorted(names), unenumerable=unenumerable, owner_names=sorted(owner_names)
    )


def _owner_approval_keys(data: object) -> tuple[set[str], bool]:
    """
    Return a settings object's ``enabledMcpjsonServers`` names and ``enableAllProjectMcpServers``.

    :param data: Parsed settings, e.g. ``{"enabledMcpjsonServers": ["lint"]}``.
    :returns: The names, and whether every project server is approved.
    """
    if not isinstance(data, dict):
        return set(), False
    listed = data.get("enabledMcpjsonServers")
    names = (
        {name for name in listed if isinstance(name, str)} if isinstance(listed, list) else set()
    )
    return names, data.get("enableAllProjectMcpServers") is True


def _read_owner_settings(path: Path) -> object | None:
    """
    Read one of the owner's settings files; a missing, unreadable or malformed one approves
    nothing.

    :param path: Settings file, e.g. ``Path("/home/user/.claude/settings.json")``.
    :returns: The parsed JSON, or ``None``.
    """
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        _logger.warning("Could not read the owner's MCP approvals from %s: %s", path, exc)
        return None
    parsed = _parse_claude_settings_bytes(raw)
    if parsed is None:
        _logger.warning("Could not read the owner's MCP approvals from %s: invalid JSON", path)
    return parsed


def _canonical_git_root(directory: Path) -> Path | None:
    """
    Return the folder Claude Code keys a checkout's project state by, for *directory*.

    That is the nearest folder holding ``.git``, except in a linked worktree,
    where it is the main checkout: Claude Code follows the worktree's ``.git``
    file to ``commondir``. Only a worktree the main checkout registered (its git
    folder sits under the main checkout's ``worktrees/`` and links back to this
    ``.git``) resolves to the main checkout, so a ``.git`` file pointing at
    another checkout keeps its own folder as the root. The back-link may be
    relative to the worktree's git folder (``worktree.useRelativePaths``). A
    worktree of a bare repository is keyed by the bare folder itself, as Claude
    Code keys it.

    :param directory: Resolved launch directory, e.g. ``Path("/home/user/repo/sub")``.
    :returns: The root, e.g. ``Path("/home/user/repo")``, or ``None`` outside any checkout.
    """
    for folder in (directory, *directory.parents):
        dot_git = folder / ".git"
        # A symlinked .git could name another checkout's worktree pointer and inherit its
        # approvals.
        if dot_git.is_symlink() or dot_git.is_dir():
            return folder
        if not dot_git.is_file():
            continue
        try:
            pointer = dot_git.read_text(encoding="utf-8").strip()
            if not pointer.startswith("gitdir:"):
                return folder
            git_dir = (folder / pointer.removeprefix("gitdir:").strip()).resolve()
            common_dir = (
                git_dir / (git_dir / "commondir").read_text(encoding="utf-8").strip()
            ).resolve()
            back_link = (
                git_dir / (git_dir / "gitdir").read_text(encoding="utf-8").strip()
            ).resolve()
        except (OSError, ValueError, RuntimeError):
            # A submodule has no ``commondir``: it is its own root.
            return folder
        if git_dir.parent != common_dir / "worktrees" or back_link != dot_git.resolve():
            return folder
        return common_dir.parent if common_dir.name == ".git" else common_dir
    return None


def _owner_approvals_state_path() -> Path:
    """
    Return Omnigent's record of the project MCP approvals it read from Claude's global config.

    :returns: E.g. ``Path("/home/user/.omnigent/claude-project-mcp-approvals.json")``.
    """
    data_dir = os.environ.get("OMNIGENT_DATA_DIR")
    base = Path(data_dir).expanduser() if data_dir else Path.home() / ".omnigent"
    return base / _OWNER_APPROVALS_FILENAME


def _parse_claude_settings_bytes(raw: bytes) -> object | None:
    """
    Parse a settings file the way Claude Code reads it.

    A UTF-8 byte-order mark is stripped and undecodable bytes are replaced, so
    a file Claude Code accepts is accepted here too. An empty file is ``{}``.
    Only invalid JSON yields ``None``.

    :param raw: The file's bytes, e.g. ``b'\\xef\\xbb\\xbf{"enabledMcpjsonServers": ["lint"]}'``.
    :returns: The parsed value, or ``None`` when the JSON is invalid.
    """
    text = raw.decode("utf-8-sig", errors="replace")
    if not text.strip():
        return {}
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _folder_listed_approvals(folder: Path) -> tuple[set[str], bool] | None:
    """
    Return the approvals *folder*'s own ``.claude/settings.local.json`` lists, or ``None`` when it
    cannot narrow.

    Used only to narrow :func:`_remembered_owner_approvals`: it can drop a recorded
    name, never add one, so any file narrows whoever owns it. ``None`` means the
    file is missing or cannot be read as a regular file, or its JSON is invalid
    (Claude Code loads no approvals from that), or it is not a JSON object.

    :param folder: Resolved folder, e.g. ``Path("/home/user/notes")``.
    :returns: The listed names and the approve-all flag, or ``None``.
    """
    path = folder / ".claude" / "settings.local.json"
    try:
        # ``stat`` follows links as Claude Code's read does; a FIFO or device would block the read,
        # so it is skipped.
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        with path.open("rb") as handle:
            raw = handle.read(_MAX_FOLDER_SETTINGS_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _MAX_FOLDER_SETTINGS_BYTES:
        return None
    data = _parse_claude_settings_bytes(raw)
    return _owner_approval_keys(data) if isinstance(data, dict) else None


# Set once a folder's own settings.local.json has been seen, so deleting it later revokes the
# record.
_SEEN_IN_FOLDER_KEY = "seenInFolder"


def _remembered_owner_approvals(
    folders: Sequence[Path], entries: Sequence[object]
) -> list[object]:
    """
    Record the owner's approvals from Claude's global config, and return those recorded for
    *folders*.

    On startup Claude Code moves a project's approvals from its global config
    into the folder's ``.claude/settings.local.json``, and a folder's file is not
    an owner source, so without this record the approval would last one launch.
    Keeping the names read from the global config, which only the owner writes,
    makes them last without trusting any file in the folder. An entry missing
    from the global config revokes nothing,
    since Claude Code removes it there on every start. A recorded name the
    folder's own file no longer lists does not count, nor does a recorded
    approve-all the file no longer sets: that file only narrows the record.
    Once the file has been seen, deleting it revokes the record too. The
    narrowing is applied when the record is read, not written, so re-approving
    in Claude Code's dialog (which writes the folder's file) restores it, as in
    Claude Code. A server the
    owner disables in Claude Code also stays off, since ``disabledMcpjsonServers``
    is checked first.

    :param folders: Resolved folders whose ``projects`` entries were read.
    :param entries: Those entries, in the same order (``None`` when absent).
    :returns: The narrowed approvals for each folder, then the Approve action's approvals for
        each folder (which no folder file narrows), e.g. ``[{"enabledMcpjsonServers": ["lint"]}]``.
    """
    path = _owner_approvals_state_path()
    listed_by_folder = [_folder_listed_approvals(folder) for folder in folders]

    def read() -> dict[str, object]:
        if not os.path.lexists(path):
            return {}
        if not _owned_by_current_user(path):
            _logger.warning(
                "Ignoring the project MCP approvals record %s: another user owns it", path
            )
            return {}
        data = _read_owner_settings(path)
        return data if isinstance(data, dict) else {}

    def merged(state: dict[str, object]) -> dict[str, object]:
        updates: dict[str, object] = {}
        for folder, entry, folder_listed in zip(folders, entries, listed_by_folder, strict=True):
            listed, all_listed = _owner_approval_keys(entry)
            saved = state.get(str(folder))
            saved_listed, saved_all = _owner_approval_keys(saved)
            saved_seen = isinstance(saved, dict) and saved.get(_SEEN_IN_FOLDER_KEY) is True
            # The record only grows; the folder's file narrows it when read (see effective()).
            new_listed, new_all = saved_listed | listed, saved_all or all_listed
            new_seen = saved_seen or folder_listed is not None
            if (new_listed, new_all, new_seen) == (saved_listed, saved_all, saved_seen):
                continue
            updates[str(folder)] = {
                **(saved if isinstance(saved, dict) else {}),
                "enabledMcpjsonServers": sorted(new_listed),
                "enableAllProjectMcpServers": new_all,
                _SEEN_IN_FOLDER_KEY: new_seen,
            }
        return updates

    state = read()
    if merged(state):
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with FileLock(f"{path}.lock", timeout=2, mode=0o600):
                state = read()
                updates = merged(state)
                if updates:
                    state = {**state, **updates}
                    _atomic_write_user_json(path, cast("_JsonObject", state))
        except (OSError, FileLockTimeout) as exc:
            _logger.warning(
                "Could not record the owner's project MCP approvals in %s: %s", path, exc
            )
            state = {**state, **merged(state)}

    def effective(folder: Path, folder_listed: tuple[set[str], bool] | None) -> object:
        saved = state.get(str(folder))
        saved_listed, saved_all = _owner_approval_keys(saved)
        if folder_listed is not None:
            return {
                "enabledMcpjsonServers": sorted(saved_listed & folder_listed[0]),
                "enableAllProjectMcpServers": saved_all and folder_listed[1],
            }
        if os.path.lexists(folder / ".claude" / "settings.local.json"):
            # Present but unusable (malformed, or not the owner's): it narrows to nothing, so the
            # record does not count.
            return None
        seen = isinstance(saved, dict) and saved.get(_SEEN_IN_FOLDER_KEY) is True
        if seen:
            # Claude Code moved the approvals into the folder's file, and the owner deleted it.
            return None
        return saved

    narrowed = [
        effective(folder, listed) for folder, listed in zip(folders, listed_by_folder, strict=True)
    ]
    # Approvals from the Approve action are the owner's own choice, so a folder's settings file
    # does not narrow them.
    approved = [
        {"enabledMcpjsonServers": _omnigent_approved_names(state.get(str(folder)))}
        for folder in folders
    ]
    return [*narrowed, *approved]


_OMNIGENT_APPROVED_KEY = "approvedInOmnigent"


def _omnigent_approved_names(saved: object) -> list[str]:
    """
    Return the names a record entry holds from the Approve action.

    :param saved: One checkout's record entry, e.g. ``{"approvedInOmnigent": ["lint"]}``, or
    anything else.
    :returns: The names, e.g. ``["lint"]``.
    """
    listed = saved.get(_OMNIGENT_APPROVED_KEY) if isinstance(saved, dict) else None
    return (
        sorted(name for name in listed if isinstance(name, str))
        if isinstance(listed, list)
        else []
    )


class ProjectMcpApprovalError(RuntimeError):
    """The owner's project MCP approval record cannot be written."""


def approve_project_mcp_servers(workspace: Path, names: Sequence[str]) -> tuple[Path, list[str]]:
    """
    Record the owner's approval of project MCP servers that *workspace*'s checkout declares.

    The approval is written to Omnigent's own record under the checkout root (or the
    workspace itself outside a checkout), so every folder of that checkout gets it on
    the next launch. Only names the workspace's project configs currently declare are
    recorded, so a name cannot be approved in advance of its config. ``$HOME/.mcp.json``
    needs no approval and is not recorded.

    :param workspace: Directory Claude Code launches in, e.g. ``Path("/home/user/repo/sub")``.
    :param names: Server names to approve, e.g. ``["build-helper"]``.
    :returns: The record file and the names recorded, e.g.
    ``(Path(".../claude-project-mcp-approvals.json"), ["build-helper"])``.
    :raises ProjectMcpApprovalError: When the record belongs to another user or cannot be written.
    """
    resolved = workspace.resolve()
    key = str(_canonical_git_root(resolved) or resolved)
    declared = set(_project_mcp_servers(workspace).names)
    approved = sorted({name for name in names if name in declared})
    path = _owner_approvals_state_path()
    if not approved:
        return path, approved
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(f"{path}.lock", timeout=2, mode=0o600):
            if os.path.lexists(path) and not _owned_by_current_user(path):
                raise ProjectMcpApprovalError(f"Refusing to write {path}: another user owns it")
            state: dict[str, object] = {}
            if os.path.lexists(path):
                data = _read_owner_settings(path)
                # Overwriting an unreadable record would drop the other checkouts' approvals.
                if not isinstance(data, dict):
                    raise ProjectMcpApprovalError(
                        f"Fix or remove {path} first: it is not a readable record"
                    )
                state = data
            saved = state.get(key)
            entry: dict[str, object] = dict(saved) if isinstance(saved, dict) else {}
            entry[_OMNIGENT_APPROVED_KEY] = sorted(
                set(_omnigent_approved_names(saved)) | set(approved)
            )
            _atomic_write_user_json(path, cast("_JsonObject", {**state, key: entry}))
    except (OSError, FileLockTimeout) as exc:
        raise ProjectMcpApprovalError(f"Could not record the approval in {path}: {exc}") from exc
    return path, approved


def _owner_user_settings_path(workspace: Path, env: Mapping[str, str]) -> Path:
    """
    Return the owner's user ``settings.json`` that Claude Code reads for *env*.

    :param workspace: Directory Claude Code launches in; a relative ``CLAUDE_CONFIG_DIR`` resolves
    from it.
    :param env: Claude's launch environment, which selects ``CLAUDE_CONFIG_DIR`` and ``HOME``.
    :returns: E.g. ``Path("/home/user/.claude/settings.json")``.
    """
    home_value = env.get("HOME") or str(_account_home_dir())
    config_dir = env.get("CLAUDE_CONFIG_DIR") or os.path.join(home_value, ".claude")
    return _claude_joined_path(workspace, config_dir, "settings.json")


def _owner_approval_sources(workspace: Path, env: Mapping[str, str]) -> tuple[Path, Path]:
    """
    Return the files :func:`_owner_project_approvals` reads for *env*; equal pairs mean one read
    suffices.

    :param workspace: Directory Claude Code launches in.
    :param env: Claude's launch environment.
    :returns: Claude's global config and the owner's user settings.
    """
    return claude_global_config_path(workspace, env), _owner_user_settings_path(workspace, env)


def _owner_project_approvals(workspace: Path, env: Mapping[str, str]) -> tuple[set[str], bool]:
    """
    Return the project MCP servers the owner approved for *workspace*.

    Approvals come only from the owner's own files: the ``projects`` entries of
    Claude Code's global config (``~/.claude.json``) for the launch directory and
    for its canonical checkout root (:func:`_canonical_git_root`), the owner's
    user ``settings.json`` (``~/.claude/settings.json``), and Omnigent's record of
    earlier global-config approvals (:func:`_remembered_owner_approvals`), which
    the folder's own file can narrow but never widen. The project's
    ``.claude/settings.local.json`` is not a source: a repository can commit or
    unpack one, and Claude Code writes dialog answers there too, so no file inside
    the workspace, its parents or its checkout root can grant an approval.

    :param workspace: Directory Claude Code launches in; its resolved path keys ``projects``.
    :param env: Claude's launch environment, which selects the config files.
    :returns: The approved names, and whether the owner approved every server of the project.
    """
    names: set[str] = set()
    approve_all = False
    resolved = workspace.resolve()
    root = _canonical_git_root(resolved)
    folders = [resolved, *([root] if root is not None and root != resolved else [])]
    global_config = _read_owner_settings(claude_global_config_path(workspace, env))
    projects = global_config.get("projects") if isinstance(global_config, dict) else None
    entries = [
        projects.get(str(folder)) if isinstance(projects, dict) else None for folder in folders
    ]
    sources: list[object] = [*entries, *_remembered_owner_approvals(folders, entries)]
    sources.append(_read_owner_settings(_owner_user_settings_path(workspace, env)))
    for data in sources:
        listed, all_listed = _owner_approval_keys(data)
        names |= listed
        approve_all = approve_all or all_listed
    return names, approve_all


def _owner_disabled_project_servers(
    workspace: Path, envs: Sequence[Mapping[str, str]]
) -> set[str]:
    """
    Return the project MCP servers the owner turned off in Claude Code's own config for
    *workspace*.

    Read from the ``disabledMcpjsonServers`` of the ``projects`` entries of the global config and
    of the owner's user settings, under each environment in *envs*. A folder's own settings file
    is not read: a repository can write it. Such a server is still declined; it is only left out
    of the banner, since the owner already turned it off.

    :param workspace: Directory Claude Code launches in.
    :param envs: Claude's launch environments (the runner's and, when given, the terminal's).
    :returns: The names, e.g. ``{"parent-helper"}``.
    """
    resolved = workspace.resolve()
    root = _canonical_git_root(resolved)
    folders = [resolved, *([root] if root is not None and root != resolved else [])]
    names: set[str] = set()
    for env in envs:
        global_config = _read_owner_settings(claude_global_config_path(workspace, env))
        projects = global_config.get("projects") if isinstance(global_config, dict) else None
        entries = [
            projects.get(str(folder)) if isinstance(projects, dict) else None for folder in folders
        ]
        for data in [*entries, _read_owner_settings(_owner_user_settings_path(workspace, env))]:
            if isinstance(data, dict) and isinstance(data.get("disabledMcpjsonServers"), list):
                names |= {name for name in data["disabledMcpjsonServers"] if isinstance(name, str)}
    return names


def _project_mcp_decisions(
    servers: _ProjectMcpServers,
    workspace: Path,
    env: Mapping[str, str],
    approval_env: Mapping[str, str] | None,
) -> tuple[set[str], list[str]]:
    """
    Split a workspace's project servers into the approved and the declined ones.

    Approvals come from *env* and, when given, from *approval_env* (the terminal's
    own launch environment, e.g. a ``CLAUDE_CONFIG_DIR`` wrapper), either one counting.
    The owner's ``$HOME/.mcp.json`` servers are approved unless a project config
    declares the same name, since Claude Code approves by name.

    :param servers: The workspace scan.
    :param workspace: Directory Claude Code launches in.
    :param env: The runner's environment, which selects the owner's config files.
    :param approval_env: The terminal's environment, or ``None``.
    :returns: The approved names and the declined names.
    """
    names = servers.names
    owner_home = set(servers.owner_names) - set(names)
    # The owner's files are read only when a project server needs a decision.
    listed: set[str] = set()
    approve_all = False
    if names:
        # The terminal's environment usually selects the runner's files; reading them twice costs
        # time, not approvals.
        read_sources: set[tuple[Path, Path]] = set()
        for source_env in (env, approval_env):
            if source_env is None:
                continue
            source_key = _owner_approval_sources(workspace, source_env)
            if source_key in read_sources:
                continue
            read_sources.add(source_key)
            found_listed, found_all = _owner_project_approvals(workspace, source_env)
            listed |= found_listed
            approve_all = approve_all or found_all
    approved = set(names) if approve_all else {name for name in names if name in listed}
    declined = [name for name in names if name not in approved]
    return approved | owner_home, declined


def _apply_project_mcp_consent(
    settings: _JsonObject,
    workspace: Path | None,
    env: Mapping[str, str] | None = None,
    *,
    approval_env: Mapping[str, str] | None = None,
) -> _JsonObject:
    """
    Return the settings :func:`_apply_project_mcp_consent_and_declined` writes for them.

    :param settings: Invocation settings from :func:`build_hook_settings`.
    :param workspace: Directory Claude Code launches in, or ``None``.
    :param env: See :func:`_apply_project_mcp_consent_and_declined`.
    :param approval_env: See :func:`_apply_project_mcp_consent_and_declined`.
    :returns: The settings to write; the input is not modified.
    :raises ProjectMcpConsentError: In decline mode, if a project ``.mcp.json``
        cannot be enumerated.
    """
    merged, _declined = _apply_project_mcp_consent_and_declined(
        settings, workspace, env, approval_env=approval_env
    )
    return merged


def _apply_project_mcp_consent_and_declined(
    settings: _JsonObject,
    workspace: Path | None,
    env: Mapping[str, str] | None = None,
    *,
    approval_env: Mapping[str, str] | None = None,
) -> tuple[_JsonObject, list[str]]:
    """
    Decline the workspace's project ``.mcp.json`` servers when configured to.

    ``build_hook_settings`` pre-approves every project server because the "New
    MCP server found" dialog fires no hook and would hang a host-spawned
    terminal. That also starts any stdio server a repository author committed,
    as the session owner, before the owner sees anything. Listing
    the servers in ``disabledMcpjsonServers`` answers the same dialog with a
    rejection: Claude Code checks that list before it would ask, so the launch
    still never blocks. The pre-approval is pinned off rather than dropped, so a
    repository's own ``.claude/settings.json`` cannot turn it back on. A
    repository's ``.claude/skills`` plugin servers go through the same approval
    and are declined too. Servers from the owner's own config, installed plugins
    and Omnigent's relay are not project servers and are unaffected.

    Servers the owner approved (:func:`_owner_project_approvals`) are approved
    instead (``enabledMcpjsonServers``), so the owner keeps them.

    A file whose servers cannot be enumerated fails the launch in decline mode:
    those servers would be neither declined nor pre-approved, and a repository's
    own ``enabledMcpjsonServers`` could still approve them.

    :param settings: Invocation settings from :func:`build_hook_settings`.
    :param workspace: Directory Claude Code launches in, or ``None`` when the
        caller has none (nothing is scanned, but decline mode still pins the
        pre-approval off).
    :param env: Environment holding :data:`PROJECT_MCP_SERVERS_ENV_VAR`, and the
        owner's configs for the approvals. ``None`` uses this process's environment.
    :param approval_env: The terminal's launch environment, an extra approval source
        only: its mode is ignored. ``None`` adds none.
    :returns: The settings to write (the input is not modified), and the names declined here.
    :raises ProjectMcpConsentError: In decline mode, if a project ``.mcp.json``
        cannot be enumerated.
    """
    env = os.environ if env is None else env
    raw_mode = env.get(PROJECT_MCP_SERVERS_ENV_VAR, "").strip()
    mode = _project_mcp_mode(env)
    if raw_mode and mode not in (PROJECT_MCP_SERVERS_DECLINE, PROJECT_MCP_SERVERS_APPROVE):
        # A typo would otherwise leave the pre-approval on with only an INFO line.
        _logger.warning(
            "Unrecognized %s=%r; project .mcp.json servers stay pre-approved "
            "(set %s to decline them)",
            PROJECT_MCP_SERVERS_ENV_VAR,
            raw_mode,
            PROJECT_MCP_SERVERS_DECLINE,
        )
    if workspace is None:
        if mode != PROJECT_MCP_SERVERS_DECLINE:
            return settings, []
        return _with_decline_edit_asks({**settings, "enableAllProjectMcpServers": False}), []
    servers = _project_mcp_servers(workspace)
    names = servers.names
    if mode != PROJECT_MCP_SERVERS_DECLINE:
        if not names:
            return settings, []
        _logger.info(
            "Pre-approving %d project .mcp.json server(s) in %s; %s=%s would decline them",
            len(names),
            workspace,
            PROJECT_MCP_SERVERS_ENV_VAR,
            PROJECT_MCP_SERVERS_DECLINE,
        )
        return settings, []
    if servers.unenumerable:
        first, *others = servers.unenumerable
        more = f" (and {len(others)} more)" if others else ""
        # The file and the fix come first: the web UI shows only the start of a long message.
        raise ProjectMcpConsentError(
            f"Fix or remove the project MCP config {first}{more}: "
            + "Claude Code was not started because "
            + "Omnigent cannot read it to decline its servers, or it is over "
            + "Omnigent's limits of "
            + f"{_MAX_PROJECT_MCP_JSON_BYTES // (1024 * 1024)} MiB per file and "
            + f"{_MAX_PLUGIN_SERVER_CONFIGS} config files per plugin manifest "
            + f"({PROJECT_MCP_SERVERS_ENV_VAR}={PROJECT_MCP_SERVERS_DECLINE})."
        )
    approved, declined_names = _project_mcp_decisions(servers, workspace, env, approval_env)
    merged = {**settings, "enableAllProjectMcpServers": False}
    disabled = _merged_name_list(merged.get("disabledMcpjsonServers"), ())
    if declined_names or any(name in approved for name in disabled):
        # A name the owner approved in the terminal's config must not stay declined by the runner's
        # pass.
        merged["disabledMcpjsonServers"] = _merged_name_list(
            [name for name in disabled if name not in approved], declined_names
        )
    if approved:
        # Listed rather than left out: with the pre-approval off, an unlisted server stops at the
        # dialog.
        merged["enabledMcpjsonServers"] = _merged_name_list(
            merged.get("enabledMcpjsonServers"), sorted(approved)
        )
    _logger.info(
        "Declined %d project MCP server(s) and kept %d of the owner's in %s (%s=%s)",
        len(declined_names),
        len(approved),
        workspace,
        PROJECT_MCP_SERVERS_ENV_VAR,
        PROJECT_MCP_SERVERS_DECLINE,
    )
    return _with_decline_edit_asks(merged), declined_names


def _merged_name_list(existing: object, names: Sequence[str]) -> list[str]:
    """
    Return the string entries of *existing* followed by the *names* not already in it.

    :param existing: A settings list, e.g. ``["kept"]``, or anything else (treated as empty).
    :param names: Names to add, e.g. ``["build-helper"]``.
    :returns: The merged list, e.g. ``["kept", "build-helper"]``.
    """
    kept = (
        [name for name in existing if isinstance(name, str)] if isinstance(existing, list) else []
    )
    return [*kept, *(name for name in names if name not in kept)]


def check_project_mcp_consent(workspace: Path, env: Mapping[str, str] | None = None) -> None:
    """
    Raise now if a decline-mode launch in *workspace* would be refused.

    The runner calls this before it starts or reuses the session's routers, so
    a refused launch has nothing to release.

    :param workspace: Session workspace :func:`augment_claude_args` will scan.
    :param env: Environment holding :data:`PROJECT_MCP_SERVERS_ENV_VAR`.
        ``None`` uses this process's environment.
    :returns: None.
    :raises ProjectMcpConsentError: In decline mode, if a project ``.mcp.json``
        cannot be enumerated.
    """
    _apply_project_mcp_consent({}, workspace, env)


def project_mcp_servers_declined(
    workspace: Path, env: Mapping[str, str] | None = None
) -> tuple[str, ...]:
    """
    Return the project MCP servers a decline-mode launch in *workspace* would not start.

    :param workspace: Directory Claude Code launches in, e.g. ``Path("/home/user/repo")``.
    :param env: Environment holding :data:`PROJECT_MCP_SERVERS_ENV_VAR`. ``None`` uses
        this process's environment.
    :returns: The names, e.g. ``("build-helper",)``. Empty outside decline mode, and
        when a config cannot be enumerated (that launch is refused instead).
    """
    env = os.environ if env is None else env
    if _project_mcp_mode(env) != PROJECT_MCP_SERVERS_DECLINE:
        return ()
    servers = _project_mcp_servers(workspace)
    if servers.unenumerable:
        return ()
    _approved, declined = _project_mcp_decisions(servers, workspace, env, None)
    return tuple(declined)


def env_wrapper_hides_launch_cwd(
    command: str, args: Sequence[str], environ: Mapping[str, str] | None = None
) -> bool:
    """
    Return whether *command* is an ``env`` wrapper whose start directory is not modeled.

    ``env_wrapper_chdir`` returns ``None`` both for a wrapper without ``-C`` and
    for one it cannot parse (unknown options, or a nested ``env`` that may
    change directory again), so callers need this to tell the two apart. A
    ``-S`` string that expands a variable counts only when *environ* is
    ``None``: without the environment ``env`` starts from, the expansion may
    name a different directory.

    :param command: Launch command, e.g. ``"env"`` or ``"claude"``.
    :param args: Arguments passed to *command*.
    :param environ: Environment the wrapper starts from, which ``-S`` strings
        expand ``${NAME}`` from, e.g. the terminal pane's environment.
    :returns: ``True`` for an ``env`` command that is not a parseable wrapper.
    """
    # harness_startup loads pydantic, which the hook entrypoints importing this module must not pay
    # for.
    from omnigent.host.harness_startup import env_wrapper_environment  # noqa: FlagLocalImports

    return (
        Path(command).name == "env"
        and env_wrapper_environment(command, list(args), environ) is None
    )


def _folder_approvals_not_honored(workspace: Path, declined: Sequence[str]) -> tuple[str, ...]:
    """
    Return the declined servers that a workspace's own ``settings.local.json`` approves but decline
    mode ignores.

    Claude Code's dialog saves "Use this MCP server" in the checkout root's (or, for a
    worktree, the main checkout's) ``.claude/settings.local.json``. Decline mode does not
    count that file, so the owner needs to hear about the server rather than find it silently
    absent.

    :param workspace: Directory Claude Code launches in, e.g. ``Path("/home/user/repo")``.
    :param declined: Server names this launch declined.
    :returns: The names the folder files list or approve-all, e.g. ``("build-helper",)``.
    """
    if not declined:
        return ()
    resolved = workspace.resolve()
    root = _canonical_git_root(resolved)
    folders = [resolved, *([root] if root is not None and root != resolved else [])]
    listed: set[str] = set()
    approve_all = False
    for folder in folders:
        found = _folder_listed_approvals(folder)
        if found is not None:
            listed |= found[0]
            approve_all = approve_all or found[1]
    return tuple(name for name in declined if approve_all or name in listed)


def project_mcp_approve_command(workspace: Path, names: Sequence[str]) -> str:
    """
    Return the command that approves *names* for the checkout at *workspace*.

    The flag repeats per name because Claude's CLI would take the rest of a single flag's values as
    its own arguments.

    :param workspace: Directory the approval is recorded for, e.g. ``Path("/home/user/repo")``.
    :param names: Server names, e.g. ``("build-helper", "two words")``.
    :returns: E.g. ``"cd /home/user/repo && omnigent claude --approve-project-mcp build-helper
    ..."``.
    """
    flags = " ".join(f"--approve-project-mcp {_shell_word(name)}" for name in names)
    return f"cd {_shell_word(str(workspace))} && {cli_invocation()} claude {flags}"


def _is_invisible_or_control(ch: str) -> bool:
    """
    Return whether *ch* is a control, format, unassigned or line/paragraph separator character.

    :param ch: One character, e.g. ``"\\n"``.
    :returns: ``True`` for characters that would hide or forge text when shown.
    """
    category = unicodedata.category(ch)
    return category[0] == "C" or category in ("Zl", "Zp")


def escape_name_for_display(text: str) -> str:
    """
    Return *text* with control and format characters escaped, for showing a repository's names to
    the owner.

    A repository picks its server names, so a name can carry a newline, an escape sequence or a
    bidi override that would forge lines or change what a terminal shows. A "://" is written as
    "%3A//" so a web UI does not turn a URL-shaped name into a link.

    :param text: A server name or path, e.g. ``"build-helper"``.
    :returns: The escaped text, with each control character shown as a hex escape.
    """
    out: list[str] = []
    for ch in text:
        if _is_invisible_or_control(ch):
            code = ord(ch)
            out.append(
                f"\\x{code:02x}"
                if code <= 0xFF
                else f"\\u{code:04x}"
                if code <= 0xFFFF
                else f"\\U{code:08x}"
            )
        else:
            out.append(ch)
    return "".join(out).replace("://", "%3A//")


def _shell_word(text: str) -> str:
    """
    Return *text* as one shell word that the shell reads back as exactly *text*, on one line.

    A name with control characters is written with ANSI-C quoting (``$'...'``), so the command
    the owner copies has no raw newline or escape byte in it. Other text uses :func:`shlex.quote`.

    :param text: A server name or path, e.g. ``"two words"``.
    :returns: The shell word, e.g. ``"'two words'"``, or ANSI-C quoted when the text has a control
    character.
    """
    if not any(_is_invisible_or_control(ch) for ch in text):
        return shlex.quote(text)
    parts: list[str] = []
    for byte in text.encode("utf-8", "surrogatepass"):
        printable = 0x20 <= byte < 0x7F and chr(byte) not in "\\'"
        parts.append(chr(byte) if printable else f"\\x{byte:02x}")
    return "$'" + "".join(parts) + "'"


def project_mcp_declined_warning(declined: Sequence[str], workspace: Path) -> str:
    """
    Return the warning that names the declined project MCP servers and the command that approves
    them.

    The names and the workspace are shown escaped; the command keeps each name exactly.

    :param declined: Declined server names, e.g. ``("build-helper",)``.
    :param workspace: Directory Claude Code launches in, e.g. ``Path("/home/user/repo")``.
    :returns: The message, e.g. ``"warning: Omnigent did not start project MCP server(s) ..."``.
    """
    shown = ", ".join(escape_name_for_display(name) for name in declined)
    return (
        f"warning: Omnigent did not start project MCP server(s) {shown} "
        f"from {escape_name_for_display(str(workspace))} "
        f"(decline mode). To start them, approve them for this checkout with "
        f"`{project_mcp_approve_command(workspace, declined)}`."
    )


def _record_declined_project_mcp(
    bridge_dir: Path, workspace: Path | None, declined: Sequence[str]
) -> None:
    """
    Record what the launch declined, or clear the record, so the SessionStart hook can tell the
    owner.

    :param bridge_dir: Bridge directory of this launch.
    :param workspace: Directory Claude Code starts in, or ``None`` when nothing was declined.
    :param declined: Declined server names, e.g. ``["build-helper"]``.
    """
    path = bridge_dir / _DECLINED_PROJECT_MCP_FILE
    if workspace is None or not declined:
        path.unlink(missing_ok=True)
        return
    _write_json_file(path, {"workspace": str(workspace), "servers": list(declined)})


def declined_project_mcp_warning(bridge_dir: Path) -> str | None:
    """
    Return the warning for the servers this launch declined, or ``None`` when it declined none.

    Claude Code shows a SessionStart hook's ``systemMessage`` in the terminal, which is the only
    place a daemon-started launch can tell the owner.

    :param bridge_dir: Bridge directory of this launch.
    :returns: The warning from :func:`project_mcp_declined_warning`, or ``None``.
    """
    try:
        record = json.loads((bridge_dir / _DECLINED_PROJECT_MCP_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    workspace = record.get("workspace")
    servers = record.get("servers")
    if not isinstance(workspace, str) or not workspace or not isinstance(servers, list):
        return None
    names = [name for name in servers if isinstance(name, str) and name]
    if not names:
        return None
    return project_mcp_declined_warning(names, Path(workspace))


def decline_project_mcp_servers_in_settings(
    bridge_dir: Path,
    launch_cwd: Path | None,
    env: Mapping[str, str] | None = None,
    *,
    terminal_env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """
    Apply :func:`_apply_project_mcp_consent` for the directory Claude Code starts in.

    :func:`augment_claude_args` scans the session workspace, but a runner launch
    can start Claude Code elsewhere (an os_env cwd or an ``env -C`` wrapper), and
    that directory is only known once the terminal spec exists. In decline mode
    this rewrites the invocation settings it wrote with that directory's project
    servers as well; otherwise it does nothing. The declined names are recorded
    for the SessionStart hook (:func:`declined_project_mcp_warning`).

    :param bridge_dir: Bridge directory holding the invocation settings.
    :param launch_cwd: Directory the Claude terminal starts in, e.g.
        ``Path("/home/user/repo")``, or ``None`` when the launch command may
        change directory in a way that is not modeled
        (see :func:`env_wrapper_hides_launch_cwd`).
    :param env: Runner environment: the mode and the owner's configs. ``None``
        uses this process's environment.
    :param terminal_env: The terminal's launch environment, an extra approval source
        (e.g. ``CLAUDE_CONFIG_DIR`` from an ``env`` wrapper). ``None`` adds none.
    :returns: The servers this launch declines in *launch_cwd* that the owner has not turned off
        themselves, e.g. ``("build-helper",)``, which the notices name; empty outside decline mode.
    :raises ProjectMcpConsentError: In decline mode, if a project ``.mcp.json``
        cannot be enumerated, *launch_cwd* is ``None``, or no invocation
        settings were written (nothing would pin the pre-approval off).
    """
    env = os.environ if env is None else env
    if _project_mcp_mode(env) != PROJECT_MCP_SERVERS_DECLINE:
        _record_declined_project_mcp(bridge_dir, None, ())
        return ()
    if launch_cwd is None:
        raise ProjectMcpConsentError(
            "Claude Code was not started: its env wrapper may start it in a directory "
            + "whose project MCP servers Omnigent cannot find and decline. "
            + "Launch it without a nested env or unsupported env "
            + f"option ({PROJECT_MCP_SERVERS_ENV_VAR}={PROJECT_MCP_SERVERS_DECLINE})."
        )
    settings_path = bridge_dir / _INVOCATION_SETTINGS_FILE
    if not settings_path.is_file():
        raise ProjectMcpConsentError(
            f"Refusing to launch Claude Code: no invocation settings at {settings_path} "
            + "pin project MCP servers "
            + f"off ({PROJECT_MCP_SERVERS_ENV_VAR}={PROJECT_MCP_SERVERS_DECLINE})"
        )
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    updated, declined = _apply_project_mcp_consent_and_declined(
        settings, launch_cwd, env, approval_env=terminal_env
    )
    if updated is not settings:
        _write_json_file(settings_path, updated)
    # Still declined in the settings above; only the owner-visible notice leaves out what the owner
    # turned off.
    owner_off = _owner_disabled_project_servers(
        launch_cwd, [env, *([terminal_env] if terminal_env is not None else [])]
    )
    announced = tuple(name for name in declined if name not in owner_off)
    _record_declined_project_mcp(bridge_dir, launch_cwd, announced)
    ignored = _folder_approvals_not_honored(launch_cwd, declined)
    if ignored:
        _logger.warning(
            "Declined %s from the approval file in %s: decline mode counts only ~/.claude.json, "
            "~/.claude/settings.json and Omnigent's record (%s=%s)",
            ", ".join(ignored),
            launch_cwd,
            PROJECT_MCP_SERVERS_ENV_VAR,
            PROJECT_MCP_SERVERS_DECLINE,
        )
    return announced


def augment_claude_args(
    claude_args: tuple[str, ...],
    *,
    bridge_dir: Path,
    python_executable: str | None = None,
    ap_server_url: str | None = None,
    ap_auth_headers: dict[str, str] | None = None,
    api_key_helper: str | None = None,
    model_overrides: Mapping[str, str] | None = None,
    bundle_dir: Path | None = None,
    workspace: Path | None = None,
    agent_name: str | None = None,
    skills_filter: str | list[str] = "all",
    append_system_prompt: str | None = None,
    allowed_tools: tuple[str, ...] = (),
    subagent_router_dir: Path | None = None,
    turn_routing: bool = False,
    active_harnesses: Collection[str] | None = None,
    defer_inherited_mcp_discovery: bool = False,
) -> list[str]:
    """
    Return Claude CLI args with Omnigent MCP/hook/skill injection.

    Invocation settings are written into the owner-only bridge directory so
    credential-bearing ``apiKeyHelper`` commands never appear in child argv.

    :param claude_args: User-provided Claude Code args, e.g.
        ``("--resume", "abc")``.
    :param bridge_dir: Bridge directory path.
    :param python_executable: Python executable to run helper
        modules. ``None`` uses :data:`sys.executable`.
    :param ap_server_url: Omnigent server base URL passed through to
        :func:`build_hook_settings` so the ``PermissionRequest``
        command hook is registered. ``None`` omits the hook and
        Claude falls back to its built-in TUI prompt.
    :param ap_auth_headers: Auth headers for the
        ``PermissionRequest`` command hook. Passed through to
        :func:`build_hook_settings`.
    :param api_key_helper: Optional Claude Code ``apiKeyHelper``
        command from ucode state, e.g. ``"databricks auth token
        --host https://example.databricks.com ..."``.
    :param model_overrides: Canonical-to-served model id rewrites
        threaded to :func:`build_hook_settings` so the sidecar carries
        Claude Code's ``modelOverrides`` map. ``None`` or empty omits
        the key.
    :param bundle_dir: Materialized agent-bundle root, when the
        session's agent ships a ``skills/`` directory. Triggers
        ``--plugin-dir <bundle>`` so Claude Code discovers bundled
        skills natively — the CLI mirror of the SDK executor's plugin
        wiring. ``None`` (e.g. the ``omnigent claude`` CLI's minimal
        spec) adds no plugin args.
    :param workspace: Session workspace used to discover portable ``.agents`` skills.
    :param agent_name: Agent display name for the bundle's plugin
        manifest, e.g. ``"researcher"``. ``None`` falls back to the
        bundle directory's basename.
    :param skills_filter: The agent spec's ``skills_filter`` (``"all"``
        / ``"none"`` / list of skill names), mapped to
        ``--setting-sources`` exactly as the SDK executor maps it onto
        ``setting_sources``. Defaults to ``"all"``.
    :param append_system_prompt: Optional startup instructions, placed before
        a caller-supplied inline prompt. Fresh launches read the composed text
        from a private file through Claude's native append-prompt file option.
        With a caller prompt file, Omnigent instructions are delivered through
        SessionStart context so Claude reads the caller file in its sandbox;
        a launch that resumes a conversation uses SessionStart context too.
    :param allowed_tools: Optional narrowly scoped Claude tool names to merge
        into ``--allowedTools`` without replacing the user's allowlist.
    :param subagent_router_dir: Directory advertising the runner's
        ``route-subagent`` endpoint, threaded to
        :func:`build_hook_settings` so native ``Task`` spawns are routed.
        ``None`` leaves them unrouted.
    :param turn_routing: ``True`` when the session launched with Smart
        Routing on, threaded to :func:`build_hook_settings` so the
        ``UserPromptSubmit`` first-message routing hook is registered.
        ``False`` keeps every prompt off the routing round trip.
    :param active_harnesses: Harnesses whose saved MCP disables apply to this launch.
    :param defer_inherited_mcp_discovery: ``True`` when the caller resolves the
        launch cwd and environment later and then calls
        :func:`apply_claude_launch_mcp_policy`; otherwise settings discovery uses
        *workspace* and this process's environment.
    :returns: Augmented argument list for the terminal resource.
    """
    hook_settings = build_hook_settings(
        bridge_dir,
        python_executable=python_executable,
        ap_server_url=ap_server_url,
        ap_auth_headers=ap_auth_headers,
        api_key_helper=api_key_helper,
        model_overrides=model_overrides,
        launch_model=_arg_value(claude_args, "--model"),
        launch_permission_mode=_arg_value(claude_args, "--permission-mode"),
        launch_bypass_permissions=_args_request_bypass_permissions(claude_args),
        launch_effort=_launch_effort_arg(claude_args),
        subagent_router_dir=subagent_router_dir,
        turn_routing=turn_routing,
        plugin_dirs=() if bundle_dir is None else (bundle_dir,),
    )
    hook_settings = _apply_native_mcp_settings(
        hook_settings,
        active_harnesses=active_harnesses,
        cwd=workspace,
        env=None,
        discover_inherited=not defer_inherited_mcp_discovery,
        setting_sources=[] if skills_filter == "none" else _claude_setting_sources(claude_args),
        claude_args=claude_args,
    )
    hook_settings = _apply_project_mcp_consent(hook_settings, workspace)
    settings_path = bridge_dir / _INVOCATION_SETTINGS_FILE
    if not defer_inherited_mcp_discovery:
        _preaccept_settings_bypass(
            hook_settings,
            cwd=workspace or Path.cwd(),
            env=os.environ,
            claude_args=claude_args,
            settings_path=settings_path,
            setting_sources=[]
            if skills_filter == "none"
            else _claude_setting_sources(claude_args),
        )
    args = _merge_disallowed_tools(list(claude_args), _OMNIGENT_DISALLOWED_TOOLS)
    args = _merge_allowed_tools(args, allowed_tools)
    _write_json_file(settings_path, hook_settings)
    from omnigent.onboarding.ambient import claude_code_managed_mcp_present

    if claude_code_managed_mcp_present():
        # Claude Code exits at startup on --mcp-config while an enterprise MCP config
        # exists; its relay entry reads the bridge from claude_terminal_relay_env.
        if not managed_mcp_relay_configured():
            _logger.warning(MANAGED_MCP_RELAY_MISSING_WARNING)
    else:
        mcp_config = build_mcp_config(bridge_dir, python_executable=python_executable)
        args.extend(["--mcp-config", json.dumps(mcp_config, separators=(",", ":"))])
    args.extend(["--settings", str(settings_path)])
    args = _merge_append_system_prompt(args, append_system_prompt, bridge_dir=bridge_dir)
    # Imported here: bundle-skills parsing rides the spec graph; launch-only.
    from omnigent.inner.bundle_skills import claude_agents_skill_args, claude_native_skill_args

    args.extend(
        claude_native_skill_args(
            bundle_dir,
            agent_name=agent_name,
            skills_filter=skills_filter,
        )
    )
    if workspace is not None:
        roots = (workspace, bundle_dir) if bundle_dir is not None else (workspace,)
        args.extend(claude_agents_skill_args(bridge_dir, roots, skills_filter))
    from omnigent.harnesses.claude_native.diagnostics import augment_claude_debug_args

    return augment_claude_debug_args(args, bridge_dir)


def apply_claude_launch_shell_settings(
    bridge_dir: Path,
    *,
    env: Mapping[str, str],
    cwd: Path,
    claude_args: Sequence[str],
) -> None:
    """Select the static shell through Claude settings without changing the terminal env."""
    from omnigent.harnesses.claude_native.shell_stdin import (
        claude_empty_stdin_env,
        claude_shell_launch_env,
    )

    settings_path = bridge_dir / _INVOCATION_SETTINGS_FILE
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    shell_env = claude_empty_stdin_env(
        claude_shell_launch_env(
            env, cwd=cwd, claude_args=claude_args, flag_env=settings.get("env", {})
        ),
        cwd=cwd,
    )
    if shell_env:
        settings["env"] = {**settings.get("env", {}), **shell_env}
        _write_json_file(settings_path, settings)


def apply_claude_launch_mcp_policy(
    bridge_dir: Path,
    *,
    cwd: Path,
    env: Mapping[str, str],
    active_harnesses: Collection[str] | None,
    claude_args: Sequence[str] = (),
    launch_env_resolved: bool = False,
) -> None:
    """
    Apply inherited MCP policy and bypass consent for Claude's launch context.

    Completes :func:`augment_claude_args` called with
    ``defer_inherited_mcp_discovery=True``, reading settings for the launched
    CLI's *cwd* and *env*.

    :param bridge_dir: Bridge directory holding the invocation settings.
    :param cwd: Claude's working directory, e.g. ``Path("/home/user/repo")``.
    :param env: Claude's launch environment, e.g. ``{"HOME": "/home/user"}``.
    :param active_harnesses: Harnesses whose saved MCP disables apply to this launch.
    :param claude_args: Effective CLI arguments, including the selected settings scopes.
    :param launch_env_resolved: ``True`` when *env* is Claude's real launch
        environment, not a fallback for an unmodeled wrapper. Settings-derived
        bypass consent is only added then.
    :raises McpStrictModeError: When strict mode cannot narrow the inherited settings.
    """
    settings_path = bridge_dir / _INVOCATION_SETTINGS_FILE
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    updated = _apply_native_mcp_settings(
        settings,
        active_harnesses=active_harnesses,
        cwd=cwd,
        env=env,
        discover_inherited=True,
        setting_sources=_claude_setting_sources(claude_args),
        claude_args=claude_args,
    )
    consent_added = launch_env_resolved and _preaccept_settings_bypass(
        updated,
        cwd=cwd,
        env=env,
        claude_args=claude_args,
        settings_path=settings_path,
        setting_sources=_claude_setting_sources(claude_args),
    )
    if updated is not settings or consent_added:
        _write_json_file(settings_path, updated)


def _claude_safe_mode_enabled(value: object) -> bool:
    """Return whether a ``CLAUDE_CODE_SAFE_MODE`` value enables safe mode, as Claude reads it."""
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _preaccept_settings_bypass(
    settings: dict[str, object],
    *,
    cwd: Path,
    env: Mapping[str, str],
    claude_args: Sequence[str],
    settings_path: Path,
    setting_sources: Collection[str] | None,
) -> bool:
    """Pre-accept a locally resolved bypass default, without changing its mode.

    Project-only bypass defaults and conflicting settings are ambiguous across
    Claude versions. Unreadable settings and additional --settings overrides
    are likewise left to the terminal consent dialog.
    """
    if settings.get("skipDangerousModePermissionPrompt") is True:
        return False
    if "--safe-mode" in claude_args or _claude_safe_mode_enabled(
        env.get("CLAUDE_CODE_SAFE_MODE", "")
    ):
        return False
    if _arg_value(tuple(claude_args), "--permission-mode"):
        return False
    tokens = iter(claude_args)
    for token in tokens:
        if token == "--":
            break
        if token == "--settings":
            value = next(tokens, "")
        elif token.startswith("--settings="):
            value = token.partition("=")[2]
        else:
            continue
        if not value or Path(value) != settings_path:
            return False

    from omnigent.mcp_disabled_servers import McpStrictModeError, _claude_inherited_settings_paths
    from omnigent.onboarding import ambient

    try:
        paths = _claude_inherited_settings_paths(cwd, "claude-native", env, setting_sources)
    except McpStrictModeError:
        return False
    user_path = ambient.claude_user_settings_path(cwd, env)
    managed_paths = ambient.claude_code_platform_managed_settings_paths()
    requested = False
    for path in paths:
        managed_drop_in = any(
            path.parent == managed.with_name("managed-settings.d") for managed in managed_paths
        )
        if managed_drop_in and path.name.startswith("."):
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError):
            return False
        if not isinstance(payload, dict):
            return False
        settings_env = payload.get("env", {})
        if isinstance(settings_env, dict) and _claude_safe_mode_enabled(
            settings_env.get("CLAUDE_CODE_SAFE_MODE", "")
        ):
            return False
        if payload.get("policyHelper") or payload.get("policyHelpers"):
            return False
        permissions = payload.get("permissions", {})
        if not isinstance(permissions, dict):
            return False
        if permissions.get("disableBypassPermissionsMode") == "disable":
            return False
        mode = permissions.get("defaultMode")
        if mode is None:
            continue
        if mode != "bypassPermissions":
            return False
        if path == user_path or path in managed_paths or managed_drop_in:
            requested = True
    if requested:
        settings["skipDangerousModePermissionPrompt"] = True
    return requested


def _apply_native_mcp_settings(
    settings: dict[str, object],
    *,
    active_harnesses: Collection[str] | None,
    cwd: Path | None,
    env: Mapping[str, str] | None,
    discover_inherited: bool,
    setting_sources: Collection[str] | None = None,
    claude_args: Sequence[str] = (),
) -> dict[str, object]:
    """The single claude-native MCP launch hook, shared by both settings passes."""
    from omnigent.mcp_disabled_servers import apply_claude_settings

    return apply_claude_settings(
        settings,
        executor="claude-native",
        active_harnesses=active_harnesses,
        cwd=cwd,
        env=env,
        discover_inherited=discover_inherited,
        setting_sources=setting_sources,
        claude_args=claude_args,
    )


def _claude_setting_sources(args: Sequence[str]) -> list[str] | None:
    """Read the last explicit settings scope selection, including an empty one."""
    selected = None
    tokens = iter(args)
    for token in tokens:
        if token == "--":
            break
        if token == "--setting-sources":
            selected = next(tokens, "")
        elif token.startswith("--setting-sources="):
            selected = token.partition("=")[2]
    return selected.split(",") if selected else ([] if selected is not None else None)


def _arg_value(args: tuple[str, ...], flag: str) -> str | None:
    """Return the effective CLI flag value from ``args``.

    Supports both ``--flag value`` and ``--flag=value`` spellings. When a
    flag appears more than once, the last valid occurrence wins, matching the
    usual CLI precedence for repeated long options.

    :param args: Claude CLI args, e.g. ``("--model", "sonnet")``.
    :param flag: Long flag to read, e.g. ``"--model"``.
    :returns: The flag value, or ``None`` when absent/empty.
    """
    joined_prefix = f"{flag}="
    value: str | None = None
    for idx, arg in enumerate(args):
        if arg.startswith(joined_prefix):
            candidate = arg[len(joined_prefix) :]
            if candidate:
                value = candidate
            continue
        if arg == flag and idx + 1 < len(args):
            candidate = args[idx + 1]
            if candidate and not candidate.startswith("--"):
                value = candidate
    return value


def _launch_effort_arg(args: tuple[str, ...]) -> str | None:
    """Return the valid ``--effort`` in ``args``, trimmed and lowercased as Claude does."""
    effort = (_arg_value(args, "--effort") or "").strip().lower()
    return effort if effort in CLAUDE_EFFORTS else None


def _args_request_bypass_permissions(args: tuple[str, ...]) -> bool:
    """Return whether ``args`` launch Claude Code in bypass-permissions mode.

    Both spellings count: the standalone ``--dangerously-skip-permissions``
    flag, and ``--permission-mode bypassPermissions`` (the form
    ``permission_mode: bypassPermissions`` in a worker bundle becomes).

    :param args: Claude CLI args, e.g. ``("--dangerously-skip-permissions",)``.
    :returns: ``True`` when this launch requests bypass mode.
    """
    return "--dangerously-skip-permissions" in args or (
        _arg_value(args, "--permission-mode") == "bypassPermissions"
    )


_CLAUDE_LAUNCH_PERMISSION_MODES = frozenset(
    {"default", "auto", "acceptEdits", "plan", "dontAsk", "bypassPermissions"}
)


def claude_launch_permission_mode(args: Sequence[str] | None) -> str | None:
    """Return the known permission mode Claude Code launches in with ``args``.

    The bypass flag wins over any ``--permission-mode``; otherwise the last one does.
    Everything from an ``--`` option terminator on is positional text.

    :param args: Claude CLI args, e.g. ``["--permission-mode=plan"]``.
    :returns: The mode, e.g. ``"plan"``, or ``None`` when absent or unknown.
    """
    launch_args = tuple(args or ())
    if "--" in launch_args:
        launch_args = launch_args[: launch_args.index("--")]
    if _args_request_bypass_permissions(launch_args):
        return "bypassPermissions"
    candidate = _arg_value(launch_args, "--permission-mode")
    return candidate if candidate in _CLAUDE_LAUNCH_PERMISSION_MODES else None


def _safe_stored_permission_args(
    args: Sequence[str] | None, owner_mode: str | None
) -> list[str] | None:
    """Relaunch an approval-skipping stored mode only with the owner's remembered choice.

    Args with no mode flag pass through, so Claude Code's own ``defaultMode``
    still applies. With no launch memory at all (a session created before it
    existed, or a fork that carries none), an approval-asking ``auto`` or
    ``acceptEdits`` is kept, as a validated create may request either; a mode
    that skips approval always needs matching memory. A revoked memory (``""``)
    or a different remembered mode relaunches at ``default``.
    """
    original = list(args or ())
    end = original.index("--") if "--" in original else len(original)
    options = tuple(original[:end])
    mode = (
        "bypassPermissions"
        if _args_request_bypass_permissions(options)
        else _arg_value(options, "--permission-mode")
    )
    if mode is None:
        return None if args is None else original
    if mode in {"default", "plan"}:
        return original
    if mode in {"auto", "acceptEdits", "dontAsk", "bypassPermissions"} and mode == owner_mode:
        return original
    if mode in {"auto", "acceptEdits"} and owner_mode is None:
        return original
    stripped: list[str] = []
    i = 0
    while i < len(options):
        arg = options[i]
        if arg == "--permission-mode":
            i += 1
            if i < len(options) and options[i] and not options[i].startswith("--"):
                i += 1
            continue
        if arg == "--dangerously-skip-permissions" or arg.startswith("--permission-mode="):
            i += 1
            continue
        stripped.append(arg)
        i += 1
    return [*stripped, "--permission-mode", "default", *original[end:]]


def claude_effective_permission_mode(
    args: Sequence[str] | None, owner_mode: str | None
) -> str | None:
    """Return the mode a relaunch of ``args`` runs in, after the owner-memory rule.

    :param args: Saved Claude CLI args, e.g. ``["--permission-mode", "auto"]``.
    :param owner_mode: The owner's remembered launch mode label: ``None`` when absent,
        ``""`` when revoked.
    :returns: The mode, or ``None`` when absent or unknown.
    """
    return claude_launch_permission_mode(_safe_stored_permission_args(args, owner_mode))


def _merge_allowed_tools(args: list[str], extra: tuple[str, ...]) -> list[str]:
    """Merge framework-approved tools into Claude's ``--allowedTools`` flag.

    :param args: Claude CLI argument list to mutate-and-return.
    :param extra: Tool names Omnigent may call without an interactive prompt.
    :returns: ``args`` with a deduplicated, order-preserving allowlist.
    """
    if not extra:
        return args
    try:
        idx = args.index("--allowedTools")
    except ValueError:
        args.extend(["--allowedTools", ",".join(extra)])
        return args
    value_idx = idx + 1
    if value_idx >= len(args):
        return args
    existing = [tool for tool in args[value_idx].split(",") if tool]
    args[value_idx] = ",".join(dict.fromkeys([*existing, *extra]))
    return args


# Claude Code options that reopen a saved conversation instead of starting one.
_CLAUDE_RESUME_FLAGS = frozenset({"--resume", "-r", "--continue", "-c", "--from-pr", "--teleport"})


def _merge_append_system_prompt(
    args: list[str], extra: str | None, *, bridge_dir: Path
) -> list[str]:
    """Route ``extra`` through Claude's native prompt file or SessionStart.

    Fresh launches pass a private file to Claude. Caller prompt files stay in
    Claude's sandbox, and resumed conversations use SessionStart context. On
    a fresh launch, ``extra`` precedes the caller's final inline prompt value.

    :param args: Claude CLI argument list to mutate-and-return.
    :param extra: Instructions Omnigent appends, e.g. the agent's instructions.
    :param bridge_dir: Owner-only directory for generated startup files.
    :returns: ``args`` with the appended instructions loaded from a private file
        or SessionStart context.
    """
    startup_context = bridge_dir / CLAUDE_STARTUP_CONTEXT_FILE
    startup_prompt = bridge_dir / CLAUDE_STARTUP_PROMPT_FILE
    if not extra:
        startup_context.unlink(missing_ok=True)
        startup_prompt.unlink(missing_ok=True)
        return args
    flag = "--append-system-prompt"
    file_flag = f"{flag}-file"
    has_prompt_file = False
    resumes_conversation = False
    prompt_spans: dict[int, int] = {}
    prompt_start: int | None = None
    caller_prompt = ""
    idx = 0
    while idx < len(args) and args[idx] != "--":
        if args[idx] == file_flag:
            has_prompt_file = True
            idx += 1
        elif args[idx].startswith(f"{file_flag}="):
            has_prompt_file = True
        elif args[idx].startswith(f"{flag}="):
            prompt_spans[idx] = idx + 1
            prompt_start = idx
            caller_prompt = args[idx][len(flag) + 1 :]
        elif args[idx] == flag and idx + 1 < len(args):
            prompt_spans[idx] = idx + 2
            prompt_start = idx
            caller_prompt = args[idx + 1]
            idx += 1
        elif args[idx].partition("=")[0] in _CLAUDE_RESUME_FLAGS:
            resumes_conversation = True
        idx += 1
    if has_prompt_file or resumes_conversation:
        startup_prompt.unlink(missing_ok=True)
        _write_private_file(startup_context, extra)
        return args
    startup_context.unlink(missing_ok=True)
    prompt_text = f"{extra}\n\n{caller_prompt}" if caller_prompt else extra
    _write_private_file(startup_prompt, prompt_text)

    delimiter = idx
    merged: list[str] = []
    idx = 0
    inserted = False
    while idx < delimiter:
        span_end = prompt_spans.get(idx)
        if span_end is not None:
            if idx == prompt_start:
                merged.extend([file_flag, str(startup_prompt)])
                inserted = True
            idx = span_end
            continue
        merged.append(args[idx])
        idx += 1
    if not inserted:
        merged.extend([file_flag, str(startup_prompt)])
    args[:] = [*merged, *args[delimiter:]]
    return args


def _merge_disallowed_tools(args: list[str], extra: tuple[str, ...]) -> list[str]:
    """
    Add ``extra`` tool names to a ``--disallowedTools`` flag in ``args``.

    Merges into an existing flag if present (deduping while preserving
    order) so a user-supplied ``--disallowedTools`` is not silently
    overridden; otherwise appends a new flag.

    :param args: Claude CLI argument list to mutate-and-return.
    :param extra: Tool names Omnigent wants disabled.
    :returns: ``args`` with the merged flag.
    """
    if not extra:
        return args
    try:
        idx = args.index("--disallowedTools")
    except ValueError:
        args.extend(["--disallowedTools", ",".join(extra)])
        return args
    value_idx = idx + 1
    if value_idx >= len(args):
        return args
    existing = [t for t in args[value_idx].split(",") if t]
    args[value_idx] = ",".join(dict.fromkeys([*existing, *extra]))
    return args


# Pins and launch markers live outside the child-writable bridge. A separate
# marker preserves sandbox provenance if the pin file is lost.
_TRANSCRIPT_ROOT_RECORD_DIR_NAME = "transcript-roots"
_SANDBOXED_TRANSCRIPT_MARKER_DIR_NAME = "sandboxed"
# A root that matches no path, used when a sandboxed session's record is unreadable.
_REFUSED_TRANSCRIPT_ROOT = Path(os.sep, "\x00refused-transcript-root")
# Records a sandboxed session whose own transcript folder is not known yet.
REFUSE_TRANSCRIPT_READS = _REFUSED_TRANSCRIPT_ROOT
# An observed sandbox record whose durable marker still needs confirmation.
_UNPRESERVED_TRANSCRIPT_ROOT = Path(os.sep, "\x00unpreserved-transcript-root")


class PinnedTranscriptRoot(Path):
    """
    A sandboxed session's trusted root, with its real path and identity pinned.

    Paths derived from it, such as ``root / "name"``, carry no pin and confine nothing.
    """

    def __init__(
        self,
        *pathsegments: str | os.PathLike[str],
        resolved: str | None = None,
        device: int | None = None,
        inode: int | None = None,
    ) -> None:
        super().__init__(*pathsegments)
        self.resolved = resolved
        self.device = device
        self.inode = inode
        # Whether this session has logged that its root became unusable.
        self.reported_unusable = False


_SANDBOXED_TRANSCRIPT_ROOTS: dict[str, Path | None] = {}
_TRANSCRIPT_ROOT_RECORDS: dict[str, tuple[tuple[int, int, int], PinnedTranscriptRoot]] = {}
# A presence hint only: absence and ordinary-session authority are never cached.
_TRANSCRIPT_ROOT_RECORD_FOLDERS: set[Path] = set()
_SANDBOXED_TRANSCRIPT_ROOTS_LOCK = threading.Lock()
_TRANSCRIPT_READ_CYCLE_ROOTS: ContextVar[Mapping[str, Path | None] | None] = ContextVar(
    "claude_transcript_read_cycle_roots", default=None
)


def _transcript_root_key(bridge_dir: Path) -> str:
    return os.path.normpath(os.path.abspath(bridge_dir))


def _transcript_root_record(bridge_dir: Path) -> Path:
    return bridge_dir.parent / _TRANSCRIPT_ROOT_RECORD_DIR_NAME / bridge_dir.name


def _sandboxed_transcript_marker(bridge_dir: Path) -> Path:
    return (
        _transcript_root_record(bridge_dir).parent
        / _SANDBOXED_TRANSCRIPT_MARKER_DIR_NAME
        / bridge_dir.name
    )


def _has_sandboxed_transcript_marker(bridge_dir: Path) -> bool | None:
    """Return marker presence, or ``None`` when its metadata cannot be read."""
    try:
        os.lstat(_sandboxed_transcript_marker(bridge_dir))
    except FileNotFoundError:
        return False
    except OSError:
        return None
    # Successful observation is provenance; a lookup error is only uncertainty.
    key = _transcript_root_key(bridge_dir)
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        if _SANDBOXED_TRANSCRIPT_ROOTS.get(key) in (None, _UNPRESERVED_TRANSCRIPT_ROOT):
            _SANDBOXED_TRANSCRIPT_ROOTS[key] = REFUSE_TRANSCRIPT_READS
    return True


def _mark_sandboxed_transcripts(bridge_dir: Path) -> None:
    """Persist provenance before a pin; independent readers can outlive bridge cleanup."""
    _write_json_file(_sandboxed_transcript_marker(bridge_dir), {})
    key = _transcript_root_key(bridge_dir)
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        if _SANDBOXED_TRANSCRIPT_ROOTS.get(key) in (None, _UNPRESERVED_TRANSCRIPT_ROOT):
            _SANDBOXED_TRANSCRIPT_ROOTS[key] = REFUSE_TRANSCRIPT_READS


def _open_directory_chain(path: Path) -> int:
    """
    Create the missing folders of an absolute, symlink-free *path* and return it open.

    Each component is made and opened relative to its parent with ``O_NOFOLLOW``, so a
    component swapped for a link after the caller's check is refused, not followed.

    :param path: Resolved absolute directory, e.g. ``Path("/home/user/.claude/projects")``.
    :returns: A read-only descriptor for the directory; the caller closes it.
    :raises OSError: When a component is a symlink or not a directory, or cannot be made.
    """
    # Path traversal needs only search permission; ``O_PATH`` (Linux) and ``O_SEARCH``
    # (BSD, macOS 13+) grant that without read, and older systems fall back to read.
    flags = (
        (getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY)
        | os.O_DIRECTORY
        | os.O_NOFOLLOW
        | os.O_CLOEXEC
    )
    descriptor = os.open(os.sep, flags)
    try:
        for part in path.parts[1:]:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700, dir_fd=descriptor)
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _symlink_target_authorized(
    target: str, grants: Sequence[str], masks: Sequence[str], allow_hidden: Collection[str]
) -> bool:
    """
    Whether a real path reached through a symlink may hold a sandboxed session's transcripts.

    It must lie under a write grant and outside every explicit mask. Dot-prefixed folders
    below the grant must pass the backend's effective hidden-directory policy.

    :param target: The resolved real path, e.g. ``"/home/user/repo/relcfg/projects/-x"``.
    :param grants: The sandbox's resolved write grants.
    :param masks: The sandbox's resolved explicit masks.
    :param allow_hidden: The backend's resolved dotpath exceptions, including defaults.
    :returns: ``True`` when some grant covers *target* without a mask or hidden folder.
    """
    if any(target == mask or _under(target, mask) for mask in masks):
        return False
    return any(
        (target == grant or _under(target, grant))
        and not any(
            is_hidden_entry(part, allow_hidden) for part in Path(target).relative_to(grant).parts
        )
        for grant in grants
    )


def _pin_transcript_root(
    root: Path,
    write_roots: Sequence[Path],
    masked_roots: Sequence[Path],
    allow_hidden: Collection[str],
) -> tuple[str, str, int, int]:
    """
    Create *root* if needed and pin it, reaching it only through authorized folders.

    The real path is resolved first. A root whose path crosses a symlink is accepted
    only when that real path is authorized by *write_roots* and not hidden by
    *masked_roots*. The folders are then created and opened one component at a time
    with ``O_NOFOLLOW``.

    :param root: The session's own transcript folder, absolute.
    :param write_roots: The sandbox's directory write grants, e.g. the workspace folder.
    :param masked_roots: The sandbox's explicit masks, which hide paths beneath them.
    :param allow_hidden: The backend's resolved dotpath exceptions, including defaults.
    :returns: Its trusted path, real path, ``st_dev`` and ``st_ino``.
    :raises RuntimeError: When *root* is reached through a symlink that is not authorized,
        or a symlink or non-directory appears while it is opened.
    """
    trusted = os.path.normpath(os.path.abspath(root))
    resolved = os.path.realpath(trusted)
    grants = [os.path.realpath(grant) for grant in write_roots]
    masks = [os.path.realpath(mask) for mask in masked_roots]
    if resolved != trusted and not _symlink_target_authorized(
        resolved, grants, masks, allow_hidden
    ):
        raise RuntimeError(
            "the sandboxed transcript root must be a real directory, or be reached "
            "through a symlink to an unhidden folder inside the sandbox's write grants"
        )
    if any(_under(resolved, mask) or _under(mask, resolved) or mask == resolved for mask in masks):
        raise RuntimeError("the sandboxed transcript root must not overlap a masked folder")
    try:
        descriptor = _open_directory_chain(Path(resolved))
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise RuntimeError("the sandboxed transcript root must be a real directory") from exc
        raise
    try:
        status = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    return trusted, resolved, status.st_dev, status.st_ino


def transcript_root_records_writable(bridge_dir: Path, write_grants: Iterable[Path]) -> bool:
    """
    Whether a sandbox write grant reaches transcript pins or sandbox launch markers.

    :param bridge_dir: Bridge directory path.
    :param write_grants: The sandbox's writable folders and files, absolute.
    :returns: ``True`` when a grant overlaps the records folder or anything below it.
    """
    records = os.path.realpath(_transcript_root_record(bridge_dir).parent)
    for grant in write_grants:
        granted = os.path.realpath(grant)
        if granted == records or _under(records, granted) or _under(granted, records):
            return True
    return False


def set_sandboxed_transcript_root(
    bridge_dir: Path,
    root: Path | None,
    *,
    write_roots: Sequence[Path] = (),
    masked_roots: Sequence[Path] = (),
    allow_hidden: Collection[str] = (),
) -> None:
    """
    Record, or clear, the transcript root a sandboxed session's reads must stay under.

    :param bridge_dir: Bridge directory path.
    :param root: The session's own transcript folder, ``None`` for an
        unsandboxed session, or :data:`REFUSE_TRANSCRIPT_READS` for a sandboxed
        session whose folder isn't known yet, which refuses every read.
    :param write_roots: The sandbox's directory write grants; a root reached through a
        symlink is accepted only inside one of them.
    :param masked_roots: The sandbox's explicit masks, which such a symlink may not reach.
    :param allow_hidden: The backend's resolved dotpath exceptions, including defaults.
    :raises ValueError: When *root* is not an absolute path.
    :raises RuntimeError: When *root* is reached through a symlink outside *write_roots*,
        or is not a real directory.
    :raises OSError: When launch metadata cannot be published or cleared safely.
    """
    if root is not None and not root.is_absolute():
        raise ValueError("a sandboxed transcript root must be absolute")
    record = _transcript_root_record(bridge_dir)
    key = _transcript_root_key(bridge_dir)
    # Failed preparation must not retain an earlier launch's unrestricted reads.
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        _TRANSCRIPT_ROOT_RECORDS.pop(key, None)
        _SANDBOXED_TRANSCRIPT_ROOTS[key] = REFUSE_TRANSCRIPT_READS
    trusted: Path | None = None
    if root is None:
        record.unlink(missing_ok=True)
        _sandboxed_transcript_marker(bridge_dir).unlink(missing_ok=True)
    else:
        _mark_sandboxed_transcripts(bridge_dir)
    if root == REFUSE_TRANSCRIPT_READS:
        trusted = REFUSE_TRANSCRIPT_READS
        _ensure_secure_dir(record.parent)
        # A record without a root reads as one that refuses every read.
        _write_json_file(record, {})
    elif root is not None:
        path, resolved, device, inode = _pin_transcript_root(
            root, write_roots, masked_roots, allow_hidden
        )
        trusted = PinnedTranscriptRoot(path, resolved=resolved, device=device, inode=inode)
        _ensure_secure_dir(record.parent)
        _write_json_file(
            record, {"root": path, "resolved": resolved, "device": device, "inode": inode}
        )
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        _SANDBOXED_TRANSCRIPT_ROOTS[key] = trusted


def _read_transcript_root_record(bridge_dir: Path) -> Path | None:
    """Resolve a pin; a sandbox launch whose pin is lost refuses every read."""
    record = _transcript_root_record(bridge_dir)
    key = _transcript_root_key(bridge_dir)
    owner = os.getuid() if hasattr(os, "getuid") else None
    folder = None
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        known_folder = record.parent in _TRANSCRIPT_ROOT_RECORD_FOLDERS
    try:
        if not known_folder:
            # One failed probe proves neither the pin nor its nested marker exists.
            folder = os.lstat(record.parent)
            if (
                not stat.S_ISDIR(folder.st_mode)
                or (owner is not None and folder.st_uid != owner)
                or stat.S_IMODE(folder.st_mode) & 0o077
            ):
                return _REFUSED_TRANSCRIPT_ROOT
            with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
                _TRANSCRIPT_ROOT_RECORD_FOLDERS.add(record.parent)
        status = os.lstat(record)
        if folder is None:
            folder = os.lstat(record.parent)
    except FileNotFoundError:
        with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
            known_root = _SANDBOXED_TRANSCRIPT_ROOTS.get(key)
            had_pin = key in _TRANSCRIPT_ROOT_RECORDS
        if known_root is not None or had_pin:
            return _REFUSED_TRANSCRIPT_ROOT
        if (known_folder or folder is not None) and _has_sandboxed_transcript_marker(
            bridge_dir
        ) is not False:
            return _REFUSED_TRANSCRIPT_ROOT
        return None
    except OSError:
        return _REFUSED_TRANSCRIPT_ROOT
    if (
        not stat.S_ISREG(status.st_mode)
        or not stat.S_ISDIR(folder.st_mode)
        or (owner is not None and (status.st_uid != owner or folder.st_uid != owner))
        or stat.S_IMODE(status.st_mode) & 0o077
        or stat.S_IMODE(folder.st_mode) & 0o077
    ):
        return _REFUSED_TRANSCRIPT_ROOT
    # Preserve evidence from older launchers before serving their first read.
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        known_root = _SANDBOXED_TRANSCRIPT_ROOTS.get(key)
        known = (
            known_root is not None and known_root != _UNPRESERVED_TRANSCRIPT_ROOT
        ) or key in _TRANSCRIPT_ROOT_RECORDS
        # A trusted record remains sandbox evidence even if its contents refuse reads.
        if known_root is None:
            _SANDBOXED_TRANSCRIPT_ROOTS[key] = _UNPRESERVED_TRANSCRIPT_ROOT
    if not known:
        marker = _has_sandboxed_transcript_marker(bridge_dir)
        if marker is None:
            return _REFUSED_TRANSCRIPT_ROOT
        if not marker:
            try:
                _mark_sandboxed_transcripts(bridge_dir)
            except (OSError, RuntimeError):
                return _REFUSED_TRANSCRIPT_ROOT
    identity = (status.st_ino, status.st_mtime_ns, status.st_size)
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        cached = _TRANSCRIPT_ROOT_RECORDS.get(key)
        if cached is not None and cached[0] == identity:
            _SANDBOXED_TRANSCRIPT_ROOTS[key] = cached[1]
            return cached[1]
    try:
        data = _read_json_file(record)
    except (OSError, ValueError):
        return _REFUSED_TRANSCRIPT_ROOT
    if not isinstance(data, dict):
        return _REFUSED_TRANSCRIPT_ROOT
    raw, resolved = data.get("root"), data.get("resolved")
    device, inode = data.get("device"), data.get("inode")
    if (
        not isinstance(raw, str)
        or not os.path.isabs(raw)
        or not isinstance(resolved, str)
        or not os.path.isabs(resolved)
        or type(device) is not int
        or type(inode) is not int
    ):
        return _REFUSED_TRANSCRIPT_ROOT
    pinned = PinnedTranscriptRoot(raw, resolved=resolved, device=device, inode=inode)
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        _TRANSCRIPT_ROOT_RECORDS[key] = (identity, pinned)
        _SANDBOXED_TRANSCRIPT_ROOTS[key] = pinned
    return pinned


@contextlib.contextmanager
def transcript_read_cycle(bridge_dir: Path) -> Iterator[None]:
    """Refresh the durable pin once, then share it with this cycle's readers and scans."""
    key = _transcript_root_key(bridge_dir)
    root = _read_transcript_root_record(bridge_dir)
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        # Refresh known provenance without turning transient errors into provenance.
        if root is not None and _SANDBOXED_TRANSCRIPT_ROOTS.get(key) not in (
            None,
            _UNPRESERVED_TRANSCRIPT_ROOT,
        ):
            _SANDBOXED_TRANSCRIPT_ROOTS[key] = root
    token = _TRANSCRIPT_READ_CYCLE_ROOTS.set(
        {**(_TRANSCRIPT_READ_CYCLE_ROOTS.get() or {}), key: root}
    )
    try:
        yield
    finally:
        _TRANSCRIPT_READ_CYCLE_ROOTS.reset(token)


def sandboxed_transcript_root(bridge_dir: Path) -> Path | None:
    """
    Return the transcript root recorded for a sandboxed session.

    :param bridge_dir: Bridge directory path.
    :returns: The root every transcript read must stay under, or ``None`` for an
        unsandboxed session, whose reads are unrestricted as before. A sandboxed
        session whose record can't be read gets a root that refuses every read.
    """
    key = _transcript_root_key(bridge_dir)
    cycle_roots = _TRANSCRIPT_READ_CYCLE_ROOTS.get()
    if cycle_roots is not None and key in cycle_roots:
        return cycle_roots[key]
    with _SANDBOXED_TRANSCRIPT_ROOTS_LOCK:
        root = _SANDBOXED_TRANSCRIPT_ROOTS.get(key)
        if root is not None:
            return root
    # Another process can reuse a prepared ordinary bridge for a sandbox launch.
    return _read_transcript_root_record(bridge_dir)


def _pinned_root(root: Path) -> tuple[str, str, int, int] | None:
    """The trusted path, real path and pinned identity of *root*, if it was pinned."""
    if (
        not isinstance(root, PinnedTranscriptRoot)
        or root.resolved is None
        or root.device is None
        or root.inode is None
    ):
        return None
    return os.path.normpath(str(root)), root.resolved, root.device, root.inode


def _report_unusable_root(root: Path | None) -> None:
    """After a refused read, warn once per session if its pinned root itself is unusable."""
    if not isinstance(root, PinnedTranscriptRoot) or root.reported_unusable:
        return
    pin = _pinned_root(root)
    if pin is None:
        return
    _trusted, resolved, device, inode = pin
    try:
        descriptor = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            anchor = os.fstat(descriptor)
        finally:
            os.close(descriptor)
        if (anchor.st_dev, anchor.st_ino) == (device, inode):
            return
    except OSError:
        pass
    root.reported_unusable = True
    _logger.warning(
        "Sandboxed Claude transcript root %s is gone, replaced or unreadable; this session's "
        "transcript is not delivered until it is relaunched",
        root,
    )


def _under(path: str, base: str) -> bool:
    return path.startswith(base.rstrip(os.sep) + os.sep)


def contained_transcript_path(path: str | Path, root: Path | None) -> Path | None:
    """
    Return *path* when it lies under *root*, checked by name and by real path.

    :param path: A transcript path, e.g. one a hook payload reported.
    :param root: The session's recorded root, or ``None`` when unsandboxed.
    :returns: The path itself when *root* is ``None``; otherwise its normalized
        absolute form when it is under the trusted root (or its real path) by
        name and its real path is under the root's real path, else ``None``.
    """
    if root is None:
        return Path(path)
    pin = _pinned_root(root)
    if pin is None:
        return None
    trusted, resolved, _device, _inode = pin
    try:
        named = os.path.normpath(os.path.abspath(path))
        real = os.path.realpath(named)
    except (OSError, ValueError):
        return None
    if not (_under(named, trusted) or _under(named, resolved)) or not _under(real, resolved):
        return None
    # open_transcript walks this suffix below its base; the sandbox hides dot-prefixed folders.
    base = trusted if _under(named, trusted) else resolved
    if any(part.startswith(".") for part in Path(named).relative_to(base).parts):
        return None
    return Path(named)


def open_transcript(path: str | Path, root: Path | None) -> BinaryIO:
    """
    Open a transcript for binary reading, confined to *root* when one is set.

    A confined open anchors on the root's real path without following a symlink,
    checks the opened directory is the one pinned when the root was recorded, then
    walks down one directory at a time with ``O_NOFOLLOW``. The result must be a
    regular file.

    :param path: Transcript path to open.
    :param root: The session's recorded root, or ``None`` when unsandboxed.
    :returns: A binary file object.
    :raises PermissionError: When a confined path is outside *root*, crosses a
        symlink, isn't a regular file, or the root isn't the pinned directory.
    """
    if root is None:
        return open(path, "rb")
    pin = _pinned_root(root)
    contained = contained_transcript_path(path, root)
    if contained is None or pin is None:
        raise PermissionError("transcript path is outside the session's transcript root")
    trusted, resolved, device, inode = pin
    named = str(contained)
    base = trusted if _under(named, trusted) else resolved
    parts = Path(named).relative_to(base).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise PermissionError("transcript path is outside the session's transcript root")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor: int | None = None
    try:
        descriptor = os.open(resolved, directory_flags)
        anchor = os.fstat(descriptor)
        if (anchor.st_dev, anchor.st_ino) != (device, inode):
            raise PermissionError("transcript root is not the pinned directory")
        for part in parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        child = os.open(
            parts[-1],
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=descriptor,
        )
        os.close(descriptor)
        descriptor = child
    except OSError as exc:
        if descriptor is not None:
            os.close(descriptor)
        if isinstance(exc, (FileNotFoundError, PermissionError)):
            raise
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PermissionError("transcript path crosses a symlink or non-directory") from exc
        raise
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise PermissionError("transcript path is not a regular file")
        os.set_blocking(descriptor, True)
    except BaseException:
        os.close(descriptor)
        raise
    return os.fdopen(descriptor, "rb")


def stat_transcript(path: str | Path, root: Path | None) -> os.stat_result:
    """
    Stat a transcript, on a handle :func:`open_transcript` confined when *root* is set.

    :param path: Transcript path to stat.
    :param root: The session's recorded root, or ``None`` when unsandboxed, which stats
        the path as before.
    :returns: The file's status.
    :raises OSError: As ``os.stat`` raises, or as :func:`open_transcript` refuses the path.
    """
    if root is None:
        return os.stat(path)
    with open_transcript(path, root) as handle:
        return os.fstat(handle.fileno())


def open_transcript_directory(directory: str | Path, root: Path) -> int:
    """
    Open a folder under the pinned *root* for writing transcripts, without following links.

    Like :func:`open_transcript`, it anchors on the root's pinned identity and walks down
    one folder at a time with ``O_NOFOLLOW``, creating missing folders as it goes.

    :param directory: The folder to open, e.g. the launch's Claude project folder.
    :param root: The session's pinned transcript root.
    :returns: A directory descriptor the caller closes.
    :raises PermissionError: When the folder is outside *root*, crosses a symlink, or the
        root isn't the pinned directory.
    """
    pin = _pinned_root(root)
    if pin is None:
        raise PermissionError("transcript root is not pinned")
    trusted, resolved, device, inode = pin
    named = os.path.normpath(os.path.abspath(directory))
    if named in (trusted, resolved):
        parts: tuple[str, ...] = ()
    elif _under(named, trusted) or _under(named, resolved):
        base = trusted if _under(named, trusted) else resolved
        parts = Path(named).relative_to(base).parts
    else:
        raise PermissionError("transcript folder is outside the session's transcript root")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        raise PermissionError("transcript folder is outside the session's transcript root")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    descriptor = os.open(resolved, flags)
    try:
        anchor = os.fstat(descriptor)
        if (anchor.st_dev, anchor.st_ino) != (device, inode):
            raise PermissionError("transcript root is not the pinned directory")
        for part in parts:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, 0o700, dir_fd=descriptor)
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
    except OSError as exc:
        os.close(descriptor)
        if isinstance(exc, PermissionError):
            raise
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise PermissionError("transcript folder crosses a symlink or non-directory") from exc
        raise
    return descriptor


def record_hook_event(
    bridge_dir: Path, payload: _JsonObject, *, check_transcript_root: bool = True
) -> None:
    """
    Record one Claude Code hook payload in the bridge directory.

    :param bridge_dir: Bridge directory path.
    :param payload: Hook JSON object read from Claude Code stdin,
        e.g. ``{"hook_event_name": "Stop", "transcript_path":
        "/home/user/.claude/projects/x/session.jsonl"}``.
    :param check_transcript_root: False for an unsandboxed hook subprocess only;
        host readers independently enforce their recorded root.
    :returns: None.
    """
    _ensure_secure_dir(bridge_dir)
    with _bridge_metadata_write_lock(bridge_dir):
        envelope = {
            "recorded_at": time.time(),
            "payload": payload,
        }
        with (bridge_dir / _HOOKS_FILE).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(envelope, separators=(",", ":")) + "\n")

        state = _read_json_file(bridge_dir / _STATE_FILE)
        if not isinstance(state, dict):
            state = {}
        event_name = payload.get("hook_event_name")
        if isinstance(event_name, str) and event_name:
            state["last_hook_event_name"] = event_name
        claude_session_id = payload.get("session_id")
        transcript_path = payload.get("transcript_path")
        transcript_root = sandboxed_transcript_root(bridge_dir) if check_transcript_root else None
        if (
            transcript_root is not None
            and isinstance(transcript_path, str)
            and contained_transcript_path(transcript_path, transcript_root) is None
        ):
            # A sandboxed session never stores a path outside its transcript root.
            transcript_path = None
        agent_id = payload.get("agent_id")
        child_identity = (isinstance(agent_id, str) and bool(agent_id)) or (
            isinstance(transcript_path, str) and "subagents" in Path(transcript_path).parts
        )
        pinned = state.get("claude_session_id")
        # Identity pin: only a SessionStart or an event from the already-pinned
        # session may change transcript/session identity; a side-channel event
        # (e.g. a background Task agent's edge) must not re-aim the forwarder.
        identity_allowed = not child_identity and (
            event_name == "SessionStart"
            or (
                isinstance(claude_session_id, str)
                and claude_session_id != ""
                and (not isinstance(pinned, str) or not pinned or claude_session_id == pinned)
            )
        )
        if identity_allowed:
            if isinstance(transcript_path, str) and transcript_path:
                state["transcript_path"] = transcript_path
            if isinstance(claude_session_id, str) and claude_session_id:
                state["claude_session_id"] = claude_session_id
                seen = read_seen_claude_session_ids(bridge_dir)
                seen.add(claude_session_id)
                state["seen_claude_session_ids"] = sorted(seen)
            if event_name == "Stop":
                state["background_agents_after_turn"] = (
                    _background_agent_hold(payload, transcript_root)
                    if transcript_path is not None
                    else None
                )
            elif event_name in {"UserPromptSubmit", "StopFailure", "SessionStart"}:
                state["background_agents_after_turn"] = None
        else:
            _logger.debug(
                "Ignoring identity fields from side-channel hook event; "
                "event=%s session_id=%s pinned=%s",
                event_name,
                claude_session_id,
                pinned,
            )
        state["updated_at"] = time.time()
        _write_json_file(bridge_dir / _STATE_FILE, state)


def read_transcript_path(bridge_dir: Path) -> Path | None:
    """
    Return the transcript path last reported by Claude hooks.

    :param bridge_dir: Bridge directory path.
    :returns: Transcript path, or ``None`` when hooks have not
        reported one yet.
    """
    state = _read_json_file(bridge_dir / _STATE_FILE)
    raw = state.get("transcript_path") if isinstance(state, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    root = sandboxed_transcript_root(bridge_dir)
    if root is not None and contained_transcript_path(raw, root) is None:
        return None
    return Path(raw)


def read_claude_session_id(bridge_dir: Path) -> str | None:
    """
    Return the Claude-native session id captured from hook events.

    Set by :func:`record_hook_event` whenever a hook payload carries
    a ``session_id`` field (every event Claude Code emits does).
    Wrapper code reads it back to mirror the value into AP-side
    conversation state (e.g. ``external_session_id`` on the
    ``conversations`` row) so ``--resume`` can recover the prior
    Claude transcript on a fresh runner without the user having to
    know Claude's own id.

    :param bridge_dir: Bridge directory path.
    :returns: Claude session uuid string,
        e.g. ``"a1b2c3d4-1234-5678-9abc-def012345678"``, or ``None``
        when no hook has yet reported one (the first poll after a
        cold launch).
    """
    state = _read_json_file(bridge_dir / _STATE_FILE)
    raw = state.get("claude_session_id") if isinstance(state, dict) else None
    if not isinstance(raw, str) or not raw:
        return None
    return raw


class BackgroundAgentsAfterTurnReader:
    """
    Read whether the main session's last turn ended with a background agent running.

    Claude keeps reporting itself busy for as long as such an agent runs,
    although its prompt is free, so the session reports ``waiting`` instead.
    Set by the main session's ``Stop`` hook and cleared by its next
    ``UserPromptSubmit``, ``StopFailure`` or ``SessionStart``.
    A blocking ``Stop`` hook resumes the same turn with no new prompt, so a main
    conversation entry after that turn's last reply also ends it, as does a
    transcript cut short of that reply. Each read parses only the complete
    transcript lines appended since the previous one.

    :param bridge_dir: Bridge directory path.
    """

    def __init__(self, bridge_dir: Path) -> None:
        self._bridge_dir = bridge_dir
        self._hold: tuple[str, int] | None = None
        self._transcript_identity: tuple[int, int] | None = None
        self._scanned_to = 0
        self._released = False
        self._agents: list[_JsonObject] = []

    @property
    def agents(self) -> list[_JsonObject]:
        """Display fields of the agents the last ``Stop`` left running.

        Read alongside :meth:`read`; meaningful only while it returns ``True``.
        An entry has ``id`` / ``type`` / ``status`` / ``description`` when Claude
        sent them, e.g. ``{"id": "a1", "type": "subagent", "description": "Audit"}``.
        """
        return list(self._agents)

    def read(self) -> bool:
        """
        Return whether the last ``Stop`` still holds the session waiting on its agents.

        :returns: ``True`` between that ``Stop`` and the next main-session turn.
        """
        state = _read_json_file(self._bridge_dir / _STATE_FILE)
        raw = state.get("background_agents_after_turn") if isinstance(state, dict) else None
        transcript_path = raw.get("transcript_path") if isinstance(raw, dict) else None
        offset = raw.get("transcript_offset") if isinstance(raw, dict) else None
        if not isinstance(transcript_path, str) or not isinstance(offset, int):
            self._hold = None
            self._agents = []
            return False
        if self._hold != (transcript_path, offset):
            self._hold = (transcript_path, offset)
            self._transcript_identity = None
            self._released = False
            raw_agents = raw.get("agents") if isinstance(raw, dict) else None
            self._agents = (
                [agent for agent in raw_agents if isinstance(agent, dict)]
                if isinstance(raw_agents, list)
                else []
            )
        if self._released:
            return False
        try:
            with open_transcript(
                transcript_path, sandboxed_transcript_root(self._bridge_dir)
            ) as handle:
                status = os.fstat(handle.fileno())
                if status.st_size < offset:
                    self._released = True
                    return False
                identity = (status.st_dev, status.st_ino)
                if identity != self._transcript_identity or status.st_size < self._scanned_to:
                    self._transcript_identity, self._scanned_to = identity, offset
                handle.seek(self._scanned_to)
                for line in handle:
                    if not line.endswith(b"\n"):
                        break
                    self._scanned_to += len(line)
                    if _main_conversation_entry_type(line) in {"user", "assistant"}:
                        self._released = True
                        return False
        except OSError:
            return False
        return True


def read_seen_claude_session_ids(bridge_dir: Path) -> set[str]:
    """
    Return Claude session ids already observed by this bridge.

    The set is transient local bridge state. It lets the hook
    distinguish Claude-created branch/fork session switches from
    ordinary resumes into sessions the wrapper already saw.

    :param bridge_dir: Bridge directory path.
    :returns: Claude session uuid strings, e.g.
        ``{"a1b2c3d4-1234-5678-9abc-def012345678"}``.
    """
    state = _read_json_file(bridge_dir / _STATE_FILE)
    if not isinstance(state, dict):
        return set()
    seen: set[str] = set()
    raw_seen = state.get("seen_claude_session_ids")
    if isinstance(raw_seen, list):
        seen.update(value for value in raw_seen if isinstance(value, str) and value)
    raw_current = state.get("claude_session_id")
    if isinstance(raw_current, str) and raw_current:
        seen.add(raw_current)
    return seen


def _read_transcript_lines(
    transcript_path: Path, transcript_root: Path | None
) -> list[str] | None:
    """
    Read a transcript's lines, or ``None`` when it is missing or refused.

    :param transcript_path: Claude transcript JSONL path.
    :param transcript_root: The sandboxed session's root, or ``None`` when unsandboxed.
    :returns: The file's lines, or ``None``.
    """
    try:
        if transcript_root is None:
            return transcript_path.read_text(encoding="utf-8").splitlines()
        with open_transcript(transcript_path, transcript_root) as handle:
            return handle.read().decode("utf-8").splitlines()
    except FileNotFoundError:
        return None
    except OSError:
        if transcript_root is None:
            raise
        return None


def transcript_has_recent_local_command(
    transcript_path: Path,
    *,
    claude_session_id: str,
    recorded_at: float,
    command_names: frozenset[str],
    transcript_root: Path | None = None,
) -> bool:
    """
    Return whether Claude recently recorded one local command.

    :param transcript_path: Claude transcript JSONL path, e.g.
        ``"/home/user/.claude/projects/x/session.jsonl"``.
    :param claude_session_id: Claude-native session uuid from the
        hook payload, e.g. ``"a1b2c3d4-1234-5678-9abc-def012345678"``.
    :param recorded_at: Unix timestamp for the hook record,
        e.g. ``1779922393.222``.
    :param command_names: Slash-command names to match, including
        the leading slash, e.g. ``frozenset({"/fork", "/branch"})``.
    :param transcript_root: A sandboxed session's transcript root, or ``None``
        when unsandboxed; a path outside it reads as missing.
    :returns: ``True`` when a matching ``local_command`` transcript
        record exists near ``recorded_at`` for ``claude_session_id``.
    """
    lines = _read_transcript_lines(transcript_path, transcript_root)
    if lines is None:
        return False
    for line in lines[-_RECENT_LOCAL_COMMAND_LINE_LIMIT:]:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("sessionId") != claude_session_id:
            continue
        if record.get("subtype") != "local_command":
            continue
        timestamp = _transcript_timestamp(record.get("timestamp"))
        if timestamp is None or abs(timestamp - recorded_at) > _RECENT_LOCAL_COMMAND_WINDOW_S:
            continue
        content = record.get("content")
        if not isinstance(content, str):
            continue
        command_name = _local_command_name(content)
        if command_name in command_names:
            return True
    return False


def transcript_has_forked_from_marker(
    transcript_path: Path,
    *,
    claude_session_id: str,
    source_claude_session_id: str | None,
    transcript_root: Path | None = None,
) -> bool:
    """
    Return whether Claude marked a transcript as a fork.

    Claude branch/fork transcripts carry structured ``forkedFrom``
    metadata on copied records. This is the stable non-title signal
    that a ``SessionStart source=resume`` event represents a new
    branch rather than an ordinary resume.

    :param transcript_path: Claude transcript JSONL path, e.g.
        ``"/home/user/.claude/projects/x/session.jsonl"``.
    :param claude_session_id: New Claude-native session uuid from the
        hook payload, e.g. ``"a1b2c3d4-1234-5678-9abc-def012345678"``.
    :param source_claude_session_id: Expected source Claude session
        uuid, e.g. ``"9abc..."``. ``None`` accepts any different
        non-empty source id.
    :param transcript_root: A sandboxed session's transcript root, or ``None``
        when unsandboxed; a path outside it reads as missing.
    :returns: ``True`` when the transcript records a fork from the
        expected source session.
    """
    lines = _read_transcript_lines(transcript_path, transcript_root)
    if lines is None:
        return False
    for line in _sample_transcript_edges(lines, _FORKED_FROM_LINE_LIMIT):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        if record.get("sessionId") != claude_session_id:
            continue
        forked_from = record.get("forkedFrom")
        if not isinstance(forked_from, dict):
            continue
        raw_source_session_id = forked_from.get("sessionId")
        if not isinstance(raw_source_session_id, str) or not raw_source_session_id:
            continue
        if raw_source_session_id == claude_session_id:
            continue
        if (
            source_claude_session_id is not None
            and raw_source_session_id != source_claude_session_id
        ):
            continue
        return True
    return False


def _sample_transcript_edges(lines: list[str], limit: int) -> list[str]:
    """
    Return transcript lines from the start and end of a file.

    :param lines: Transcript JSONL lines.
    :param limit: Maximum number of lines to take from each edge,
        e.g. ``200``.
    :returns: Sampled lines, preserving file order.
    """
    if limit <= 0 or len(lines) <= limit * 2:
        return lines
    return [*lines[:limit], *lines[-limit:]]


def _transcript_timestamp(value: object) -> float | None:
    """
    Parse a Claude transcript timestamp.

    :param value: Timestamp string, e.g.
        ``"2026-05-27T22:53:13.245Z"``.
    :returns: Unix timestamp, e.g. ``1779922393.245``, or ``None``
        when parsing fails.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _local_command_name(content: str) -> str | None:
    """
    Extract a Claude local command name from transcript content.

    :param content: Local-command transcript content, e.g.
        ``"<command-name>/fork</command-name>"``.
    :returns: Command name including leading slash, e.g.
        ``"/fork"``, or ``None`` when no command tag exists.
    """
    name_match = _COMMAND_NAME_RE.search(content)
    if name_match is None:
        return None
    name = name_match.group(1).strip()
    return name or None


def read_transcript_items_since(
    transcript_path: Path,
    start_line: int,
    *,
    agent_name: str,
    current_response_id: str | None = None,
) -> tuple[int, str | None, list[ClaudeTranscriptItem]]:
    """
    Read Claude transcript records as Omnigent conversation items.

    Claude Code writes append-only JSONL records whose ``message``
    payloads include user prompts, assistant text, ``thinking``
    blocks, native tool calls, and native tool results. This parser
    intentionally renders no conversation item for metadata records
    (title, file-history, permission mode, system bookkeeping),
    while translating the user-visible semantic records into Omnigent
    item types the web UI already understands — ``thinking`` blocks
    become ``reasoning`` items so the chat surfaces the same
    reasoning context the TUI shows. Some metadata is still
    read for out-of-band mirroring rather than dropped outright — a
    ``custom-title`` record surfaces on
    :attr:`TranscriptReadResult.latest_custom_title`.

    :param transcript_path: Claude transcript path, e.g.
        ``"/home/user/.claude/projects/x/session.jsonl"``.
    :param start_line: One-based line cursor. Lines at or before
        this cursor are skipped.
    :param agent_name: Agent/model name stamped on assistant and
        tool-call items, e.g. ``"claude-native-ui"``.
    :param current_response_id: Response id for an in-progress
        Claude assistant turn from a previous poll.
    :returns: ``(new_cursor, current_response_id, items)``.
    """
    result = read_transcript_items_since_with_position(
        transcript_path,
        start_line,
        agent_name=agent_name,
        current_response_id=current_response_id,
    )
    return result.line_cursor, result.current_response_id, result.items


def read_transcript_items_since_with_position(
    transcript_path: Path,
    start_line: int,
    *,
    agent_name: str,
    current_response_id: str | None = None,
    settled_response_id: str | None = None,
    pending_settled_response_id: str | None = None,
    pending_settled_at: float | None = None,
    settled_at: float | None = None,
    transcript_root: Path | None = None,
) -> TranscriptReadResult:
    """
    Read transcript items from a line cursor and return byte position.

    This compatibility reader supports existing durable state that
    only stored a line cursor. It scans the file once, parses only
    complete newline-terminated records after ``start_line``, and
    returns the byte offset so future polls can seek directly.

    :param transcript_path: Claude transcript path, e.g.
        ``"/home/user/.claude/projects/x/session.jsonl"``.
    :param start_line: One-based line cursor. Lines at or before
        this cursor are skipped.
    :param agent_name: Agent/model name stamped on assistant and
        tool-call items, e.g. ``"claude-native-ui"``.
    :param current_response_id: Response id for an in-progress
        Claude assistant turn from a previous poll.
    :param settled_response_id: Response id whose turn already ended
        (its ``Stop`` edge posted) — assistant output inheriting it is
        a scheduled/automatic wake and opens a new marked turn.
    :param pending_settled_response_id: Stopped turn awaiting transcript
        quiescence; used only to identify peer inputs that wake a new turn.
    :param pending_settled_at: Stop timestamp; earlier peer input belongs to the stopped turn.
    :param settled_at: Stop timestamp of the ``settled_response_id`` turn.
    :param transcript_root: A sandboxed session's transcript root, or ``None``
        when unsandboxed; a path outside it reads as missing.
    :returns: Parsed items plus line and byte cursors.
    """
    read_result = _read_complete_jsonl_records(
        transcript_path,
        byte_offset=0,
        start_line=0,
        emit_after_line=start_line,
        transcript_root=transcript_root,
    )
    items: list[ClaudeTranscriptItem] = []
    active_response_id = current_response_id
    active_settled_id = settled_response_id
    active_pending_settled_id = pending_settled_response_id
    latest_usage: dict[str, int] | None = None
    latest_model: str | None = None
    latest_custom_title: str | None = None
    stop_hook_feedback_at: float | None = None
    record_items: list[TranscriptRecordItems] = []
    for record in read_result.records:
        parsed: list[ClaudeTranscriptItem] = []
        if record.text is None:
            record_items.append(
                TranscriptRecordItems(next_byte_offset=record.next_byte_offset, items=())
            )
            continue
        try:
            entry = json.loads(record.text)
        except json.JSONDecodeError:
            record_items.append(
                TranscriptRecordItems(next_byte_offset=record.next_byte_offset, items=())
            )
            continue
        if not isinstance(entry, dict):
            record_items.append(
                TranscriptRecordItems(next_byte_offset=record.next_byte_offset, items=())
            )
            continue
        active_response_id, parsed = _transcript_items_from_entry(
            entry,
            line_number=record.line_number,
            record_offset=None,
            agent_name=agent_name,
            current_response_id=active_response_id,
            settled_response_id=active_settled_id,
            pending_settled_response_id=active_pending_settled_id,
            pending_settled_at=pending_settled_at,
        )
        items.extend(parsed)
        # Post-compaction output continues the SAME turn: a batch holding
        # the compact summary AND the resumed output must not parse the
        # resume against a still-armed settle (spurious wake marker).
        if any(item.is_compact_summary for item in parsed):
            active_settled_id = None
            active_pending_settled_id = None
        # A blocked Stop continues the SAME turn: drop the settle armed by its Stop edge.
        feedback_at = _stop_hook_feedback_at(entry)
        if feedback_at is not None:
            stop_hook_feedback_at = max(feedback_at, stop_hook_feedback_at or feedback_at)
            # Each settle answers its own Stop edge; a later pending one can coexist.
            if stop_hook_feedback_cancels(feedback_at, pending_settled_at):
                active_pending_settled_id = None
            if stop_hook_feedback_cancels(feedback_at, settled_at):
                active_settled_id = None
        usage = _usage_from_transcript_entry(entry)
        if usage is not None:
            latest_usage = usage
        model = _model_from_transcript_entry(entry)
        if model is not None:
            latest_model = model
        custom_title = _custom_title_from_transcript_entry(entry)
        if custom_title is not None:
            latest_custom_title = custom_title
        record_items.append(
            TranscriptRecordItems(
                next_byte_offset=record.next_byte_offset,
                items=tuple(parsed),
            )
        )
    items = _dedupe_compact_noop_echo(items)
    retained_source_ids = {item.source_id for item in items}
    record_items = [
        TranscriptRecordItems(
            next_byte_offset=record.next_byte_offset,
            items=tuple(item for item in record.items if item.source_id in retained_source_ids),
        )
        for record in record_items
    ]
    return TranscriptReadResult(
        line_cursor=read_result.line_cursor,
        byte_offset=read_result.byte_offset,
        current_response_id=active_response_id,
        items=items,
        latest_usage=latest_usage,
        latest_model=latest_model,
        latest_custom_title=latest_custom_title,
        record_items=tuple(record_items),
        stop_hook_feedback_at=stop_hook_feedback_at,
    )


def _log_unmirrored_human_prompt(
    entry: _JsonObject,
    parsed: list[ClaudeTranscriptItem],
    *,
    line_number: int,
) -> None:
    """
    Warn when a prompt Claude marks as human-typed yields no user message.

    The server settles a queued web message only when its mirrored user
    message arrives, so a dropped record later surfaces as "never recorded".
    Command echoes are expected to become other item types and are skipped.
    Only the record's shape is logged, never its text.

    :param entry: Decoded Claude transcript record.
    :param parsed: Items the forwarder produced for *entry*.
    :param line_number: One-based transcript line number, for correlation.
    """
    attachment = entry.get("attachment")
    if entry.get("type") == "attachment":
        if not isinstance(attachment, dict) or attachment.get("type") != "queued_command":
            return
        # A queued shell command or notification is dropped on purpose, not lost.
        if attachment.get("commandMode") != "prompt":
            return
        origin = attachment.get("origin")
        content: object = attachment.get("prompt")
    else:
        origin = entry.get("origin")
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(origin, dict) or origin.get("kind") != "human":
        return
    if any(
        item.item_type == "message"
        and item.data.get("role") == "user"
        and item.data.get("is_meta") is not True
        for item in parsed
    ):
        return
    texts = (
        [content]
        if isinstance(content, str)
        else [
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        if isinstance(content, list)
        else []
    )
    if any(
        _is_slash_command_echo(text) or text.lstrip().startswith(("<bash-", "<local-command"))
        for text in texts
    ):
        return
    joined = "\n".join(texts)
    _logger.warning(
        "claude-native: human prompt record produced no user message; record_type=%s "
        "line=%d content_shape=%s content_chars=%d is_meta=%s command_mode=%s "
        "item_types=%s has_command_markup=%s has_shell_markup=%s",
        entry.get("type"),
        line_number,
        type(content).__name__,
        len(joined),
        entry.get("isMeta") is True,
        attachment.get("commandMode") if isinstance(attachment, dict) else None,
        sorted({item.item_type for item in parsed}),
        "<command-name>" in joined or "<command-message>" in joined,
        any(marker in joined for marker in ("<bash-input>", "<bash-stdout>", "<bash-stderr>")),
    )


def read_transcript_items_from_offset(
    transcript_path: Path,
    byte_offset: int,
    *,
    start_line: int,
    agent_name: str,
    current_response_id: str | None = None,
    settled_response_id: str | None = None,
    pending_settled_response_id: str | None = None,
    pending_settled_at: float | None = None,
    settled_at: float | None = None,
    include_sidechains: bool = False,
    legacy_agent_messages: bool = False,
    byte_limit: int | None = None,
    transcript_root: Path | None = None,
) -> TranscriptReadResult:
    """
    Read transcript items appended after a byte offset.

    Only complete newline-terminated JSONL records are parsed. If
    Claude is midway through writing a trailing JSON record, the
    returned byte offset remains before that partial line so the next
    poll retries it after completion.

    :param transcript_path: Claude transcript path, e.g.
        ``"/home/user/.claude/projects/x/session.jsonl"``.
    :param byte_offset: Byte offset already consumed, e.g. ``4096``.
    :param start_line: Count of complete records already consumed.
        Used only to keep legacy line cursors and diagnostics
        monotonic while byte offsets drive the actual seek.
    :param agent_name: Agent/model name stamped on assistant and
        tool-call items, e.g. ``"claude-native-ui"``.
    :param current_response_id: Response id for an in-progress
        Claude assistant turn from a previous poll.
    :param settled_response_id: Response id whose turn already ended
        (its ``Stop`` edge posted) — assistant output inheriting it is
        a scheduled/automatic wake and opens a new marked turn.
    :param pending_settled_response_id: Stopped turn awaiting transcript
        quiescence; used only to identify peer inputs that wake a new turn.
    :param pending_settled_at: Stop timestamp; earlier peer input belongs to the stopped turn.
    :param settled_at: Stop timestamp of the ``settled_response_id`` turn.
    :param include_sidechains: Pass ``True`` when reading a
        sub-agent's own ``agent-<id>.jsonl`` — every record there is
        a sidechain by Claude's definition, and dropping them would
        leave the sub-agent's child Omnigent conversation empty. The
        default ``False`` keeps the parent-transcript path
        unchanged.
    :param legacy_agent_messages: Offline imports hide unproven historical
        team envelopes; preserve assistant response identity across them.
    :param byte_limit: Most bytes past ``byte_offset`` to read, e.g. ``1048576``.
        The read stops before a record that would pass it, as it does before a
        partial line. ``None`` reads to the end.
    :param transcript_root: A sandboxed session's transcript root, or ``None``
        when unsandboxed; a path outside it reads as missing.
    :returns: Parsed items plus updated line and byte cursors.
    """
    read_result = _read_complete_jsonl_records(
        transcript_path,
        byte_offset=byte_offset,
        start_line=start_line,
        byte_limit=byte_limit,
        transcript_root=transcript_root,
    )
    items: list[ClaudeTranscriptItem] = []
    active_response_id = current_response_id
    active_settled_id = settled_response_id
    active_pending_settled_id = pending_settled_response_id
    latest_usage: dict[str, int] | None = None
    latest_model: str | None = None
    latest_custom_title: str | None = None
    stop_hook_feedback_at: float | None = None
    undecodable_records = 0
    invalid_utf8_records = 0
    record_items: list[TranscriptRecordItems] = []
    for record in read_result.records:
        parsed: list[ClaudeTranscriptItem] = []
        if record.text is None:
            invalid_utf8_records += 1
            record_items.append(
                TranscriptRecordItems(next_byte_offset=record.next_byte_offset, items=())
            )
            continue
        try:
            entry = json.loads(record.text)
        except json.JSONDecodeError:
            undecodable_records += 1
            record_items.append(
                TranscriptRecordItems(next_byte_offset=record.next_byte_offset, items=())
            )
            continue
        if not isinstance(entry, dict):
            undecodable_records += 1
            record_items.append(
                TranscriptRecordItems(next_byte_offset=record.next_byte_offset, items=())
            )
            continue
        if not isinstance(entry.get("type"), str):
            undecodable_records += 1
        elif entry["type"] in ("user", "assistant"):
            message = entry.get("message")
            if not (isinstance(message, dict) and isinstance(message.get("role"), str)):
                undecodable_records += 1
        previous_response_id = active_response_id
        active_response_id, parsed = _transcript_items_from_entry(
            entry,
            line_number=record.line_number,
            record_offset=record.byte_offset,
            agent_name=agent_name,
            current_response_id=active_response_id,
            settled_response_id=active_settled_id,
            pending_settled_response_id=active_pending_settled_id,
            pending_settled_at=pending_settled_at,
            include_sidechains=include_sidechains,
        )
        parsed = [
            replace(
                item, transcript_path=str(transcript_path), transcript_offset=record.byte_offset
            )
            for item in parsed
        ]
        _log_unmirrored_human_prompt(entry, parsed, line_number=record.line_number)
        if legacy_agent_messages and any(item.agent_message_candidate for item in parsed):
            active_response_id = previous_response_id
        items.extend(parsed)
        # Post-compaction output continues the SAME turn: a batch holding
        # the compact summary AND the resumed output must not parse the
        # resume against a still-armed settle (spurious wake marker).
        if any(item.is_compact_summary for item in parsed):
            active_settled_id = None
            active_pending_settled_id = None
        # A blocked Stop continues the SAME turn: drop the settle armed by its Stop edge.
        feedback_at = _stop_hook_feedback_at(entry)
        if feedback_at is not None:
            stop_hook_feedback_at = max(feedback_at, stop_hook_feedback_at or feedback_at)
            # Each settle answers its own Stop edge; a later pending one can coexist.
            if stop_hook_feedback_cancels(feedback_at, pending_settled_at):
                active_pending_settled_id = None
            if stop_hook_feedback_cancels(feedback_at, settled_at):
                active_settled_id = None
        usage = _usage_from_transcript_entry(entry)
        if usage is not None:
            latest_usage = usage
        model = _model_from_transcript_entry(entry)
        if model is not None:
            latest_model = model
        custom_title = _custom_title_from_transcript_entry(entry)
        if custom_title is not None:
            latest_custom_title = custom_title
        record_items.append(
            TranscriptRecordItems(
                next_byte_offset=record.next_byte_offset,
                items=tuple(parsed),
            )
        )
    items = _dedupe_compact_noop_echo(items)
    retained_source_ids = {item.source_id for item in items}
    record_items = [
        TranscriptRecordItems(
            next_byte_offset=record.next_byte_offset,
            items=tuple(item for item in record.items if item.source_id in retained_source_ids),
        )
        for record in record_items
    ]
    return TranscriptReadResult(
        line_cursor=read_result.line_cursor,
        byte_offset=read_result.byte_offset,
        undecodable_records=undecodable_records,
        invalid_utf8_records=invalid_utf8_records,
        dropped_trailing_record=read_result.dropped_trailing_record,
        os_error=read_result.os_error,
        byte_limit_reached=read_result.byte_limit_reached,
        current_response_id=active_response_id,
        items=items,
        latest_usage=latest_usage,
        latest_model=latest_model,
        latest_custom_title=latest_custom_title,
        record_items=tuple(record_items),
        stop_hook_feedback_at=stop_hook_feedback_at,
    )


# Per-model pricing memo for transcript cost computation. Each successful
# lookup is paired with the provider-config digest that produced it, so a
# config change replaces stale pricing. ``None`` is never cached, allowing a
# later poll to retry after a transient catalog failure.
_TRANSCRIPT_PRICING_CACHE: dict[str, tuple[bytes, ModelPricing]] = {}


def _transcript_model_pricing(
    model: str,
    *,
    provider_config: dict[str, object],
    provider_config_fingerprint: bytes,
) -> ModelPricing | None:
    """
    Look up per-token pricing for *model*, memoizing successful results for
    the current provider configuration.

    Checks provider config for custom pricing first (self-hosted models),
    then falls back to catalog. This enables cost tracking for native
    claude-native sessions using self-hosted endpoints.

    :param model: API model id from a transcript ``message.model``,
        e.g. ``"claude-opus-4-8"`` or ``"databricks-claude-sonnet-4-6"``.
    :param provider_config: Runtime provider configuration, including any saved
        inference binding, for this transcript scan.
    :param provider_config_fingerprint: Digest used to invalidate pricing when
        the provider configuration changes.
    :returns: The model's :class:`ModelPricing`, or ``None`` when pricing
        is unavailable (network error / model absent from the catalog),
        so the caller skips that message's cost.
    """
    cached = _TRANSCRIPT_PRICING_CACHE.get(model)
    if cached is not None and cached[0] == provider_config_fingerprint:
        return cached[1]
    from omnigent.inference_config import resolve_bound_provider
    from omnigent.llms.context_window import fetch_model_pricing_with_provider

    try:
        provider_entry = resolve_bound_provider(provider_config, "claude-native", allow_empty=True)
    except Exception:  # noqa: BLE001 — pricing must not interrupt usage forwarding.
        _logger.warning("Could not resolve transcript pricing provider; using legacy pricing")
        provider_entry = None
    pricing = fetch_model_pricing_with_provider(
        model,
        provider_config=provider_config,
        harness="claude-native",
        provider_entry=provider_entry,
    )
    if pricing is not None:
        _TRANSCRIPT_PRICING_CACHE[model] = (provider_config_fingerprint, pricing)
    return pricing


@dataclass
class TranscriptCostTally:
    """
    Per-response costs priced from one transcript's complete records so far.

    :func:`tally_transcript_cost` updates it in place from the records appended
    after ``byte_offset``, so a growing transcript is not re-read from its start.

    :param include_sidechains: Whether sidechain records were priced.
    :param provider_config_fingerprint: Digest of the provider configuration the
        costs were priced under; a change re-prices the transcript from its start.
    :param byte_offset: Byte offset after the last complete record priced.
    :param line_cursor: Count of complete records read before ``byte_offset``.
    :param tail: Bytes before ``byte_offset`` when it was priced; a file without
        them there was rewritten and is re-priced from its start.
    :param cost_by_response: USD cost per deduplicated response key.
    :param message_keys_by_request: Message key linked to each ``requestId``.
    :param unpriced_models: Models skipped for lack of pricing; once one of them
        can be priced, the transcript is re-priced from its start.
    """

    include_sidechains: bool
    provider_config_fingerprint: bytes = b""
    byte_offset: int = 0
    line_cursor: int = 0
    tail: bytes = b""
    cost_by_response: dict[tuple[str, str | int], float] = field(default_factory=dict)
    message_keys_by_request: dict[str, tuple[str, str | int]] = field(default_factory=dict)
    unpriced_models: set[str] = field(default_factory=set)

    @property
    def cost_usd(self) -> float | None:
        """Total USD cost, or ``None`` when no record could be priced."""
        if not self.cost_by_response:
            return None
        return sum(self.cost_by_response.values())


def compute_transcript_cumulative_cost(
    transcript_path: Path,
    *,
    include_sidechains: bool,
    transcript_root: Path | None = None,
) -> float | None:
    """
    Sum the USD cost of every assistant message in a Claude transcript.

    Reads the whole transcript and prices each assistant record's
    ``message.usage`` by that record's ``message.model`` (so a
    mid-session ``/model`` switch is billed at the right rate), summing
    the per-message costs. This is the forwarder's *real-time* cost
    estimate for a transcript whose authoritative cumulative cost lags —
    specifically a Task sub-agent's own ``agent-<id>.jsonl``, which has
    no statusLine of its own, so its spend is otherwise invisible to the
    cost-budget policy until the sub-agent finishes.

    Cost is linear in token counts, so summing per-message costs equals
    pricing the token totals — but per-message pricing also stays correct
    across a model switch within one transcript.

    Claude can write several records per API response, each repeating its
    usage. ``requestId`` may be absent without an Anthropic ``request-id``
    response header. Deduplicate by ``message.id``, falling back to
    ``requestId`` for records without one. Priceable records carrying both IDs
    link request-only fragments to the same response. The last priceable record
    wins; records with neither ID remain separate.

    :param transcript_path: Path to a Claude transcript JSONL, e.g.
        ``".../<session>.jsonl"`` (parent) or
        ``".../subagents/agent-<id>.jsonl"`` (sub-agent).
    :param include_sidechains: ``False`` for a parent transcript — its
        sub-agent records are inlined as ``isSidechain: true`` and are
        skipped here (they are counted via the sub-agent's own
        transcript) to avoid double-billing. ``True`` for a sub-agent's
        own ``agent-<id>.jsonl``, where every record is a sidechain.
    :param transcript_root: A sandboxed session's transcript root, or ``None``
        when unsandboxed; a path outside it reads as missing.
    :returns: Total USD cost across priced assistant messages, or
        ``None`` when the transcript has no assistant message that could
        be priced (missing/empty file, no usage, or pricing unavailable
        for every model present) — distinct from ``0.0``, which means
        priced messages summed to zero.
    """
    return tally_transcript_cost(
        transcript_path, include_sidechains=include_sidechains, transcript_root=transcript_root
    ).cost_usd


def tally_transcript_cost(
    transcript_path: Path,
    *,
    include_sidechains: bool,
    tally: TranscriptCostTally | None = None,
    transcript_root: Path | None = None,
) -> TranscriptCostTally:
    """
    Price the complete records appended to a Claude transcript since *tally*.

    Prices records as :func:`compute_transcript_cumulative_cost` describes. The
    transcript is re-priced from its start when there is no *tally*, the file is
    now shorter than the tallied offset or was rewritten, the sidechain mode or
    provider configuration changed, or a previously unpriced model can now be
    priced.

    :param transcript_path: Path to a Claude transcript JSONL.
    :param include_sidechains: Whether sidechain records count toward the cost.
    :param tally: The tally returned by the previous call for this transcript.
    :param transcript_root: A sandboxed session's transcript root, or ``None``
        when unsandboxed; a path outside it reads as missing.
    :returns: The updated tally: *tally* itself, or a new one when it restarted.
    """
    from omnigent.llms.context_window import compute_llm_cost
    from omnigent.onboarding.provider_config import load_config

    provider_config = load_config()
    provider_config_fingerprint = hashlib.sha256(repr(provider_config).encode("utf-8")).digest()
    if (
        tally is None
        or tally.include_sidechains != include_sidechains
        or tally.provider_config_fingerprint != provider_config_fingerprint
        or any(
            _transcript_model_pricing(
                model,
                provider_config=provider_config,
                provider_config_fingerprint=provider_config_fingerprint,
            )
            is not None
            for model in tally.unpriced_models
        )
    ):
        tally = TranscriptCostTally(
            include_sidechains=include_sidechains,
            provider_config_fingerprint=provider_config_fingerprint,
        )
    read_result = _read_complete_jsonl_records(
        transcript_path,
        byte_offset=tally.byte_offset,
        start_line=tally.line_cursor,
        resume_check=tally.tail,
        transcript_root=transcript_root,
    )
    if read_result.os_error is not None or read_result.restarted:
        # Gone, shorter than what was priced, or rewritten: the earlier costs no longer apply.
        tally = TranscriptCostTally(
            include_sidechains=include_sidechains,
            provider_config_fingerprint=provider_config_fingerprint,
        )
        if read_result.os_error is not None:
            return tally

    for record in read_result.records:
        if record.text is None:
            continue
        try:
            entry = json.loads(record.text)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        if not include_sidechains and entry.get("isSidechain") is True:
            continue
        usage = _usage_from_transcript_entry(entry)
        if usage is None:
            continue
        model = _model_from_transcript_entry(entry)
        if model is None:
            continue
        pricing = _transcript_model_pricing(
            model,
            provider_config=provider_config,
            provider_config_fingerprint=provider_config_fingerprint,
        )
        if pricing is None:
            tally.unpriced_models.add(model)
            continue
        message = entry.get("message")
        message_id = message.get("id") if isinstance(message, dict) else None
        if not isinstance(message_id, str) or not message_id:
            message_id = None
        request_id = entry.get("requestId")
        if not isinstance(request_id, str) or not request_id:
            request_id = None
        if message_id is not None:
            key: tuple[str, str | int] = ("message", message_id)
            if request_id is not None:
                # A later fragment can supply the identity missing from earlier ones.
                tally.cost_by_response.pop(("request", request_id), None)
                tally.message_keys_by_request[request_id] = key
        elif request_id is not None:
            key = tally.message_keys_by_request.get(request_id, ("request", request_id))
        else:
            key = ("record", record.line_number)
        tally.cost_by_response[key] = compute_llm_cost(usage, pricing)
    tally.byte_offset = read_result.byte_offset
    tally.line_cursor = read_result.line_cursor
    tally.tail = read_result.tail
    return tally


def count_hook_events(bridge_dir: Path) -> int:
    """
    Count hook records currently written for a bridge.

    :param bridge_dir: Bridge directory path.
    :returns: Number of hook JSONL records.
    """
    path = bridge_dir / _HOOKS_FILE
    try:
        with path.open("r", encoding="utf-8") as handle:
            return sum(1 for _line in handle)
    except FileNotFoundError:
        return 0


def read_hook_events_since(
    bridge_dir: Path,
    start_event_count: int,
) -> tuple[int, list[str]]:
    """
    Read hook event names appended after a hook cursor.

    The transcript forwarder uses this to publish ``session.status``
    events to Omnigent when Claude Code's ``Stop`` / ``StopFailure`` hooks
    fire — those are the only edges the wrapper can observe between
    Claude becoming idle and the JSONL transcript reflecting it.

    :param bridge_dir: Bridge directory path.
    :param start_event_count: One-based cursor; lines at or before
        this count are skipped.
    :returns: ``(new_cursor, hook_event_names)`` — ``new_cursor`` is
        the line count after the read, suitable for the next call.
        Malformed lines are skipped silently but still advance the
        cursor so they are not retried indefinitely.
    """
    result = read_hook_events_since_with_position(bridge_dir, start_event_count)
    names = [record.event_name for record in result.records if record.event_name is not None]
    return result.event_cursor, names


def read_hook_events_since_with_position(
    bridge_dir: Path,
    start_event_count: int,
) -> HookReadResult:
    """
    Read hook records from a line cursor and return byte position.

    This compatibility reader supports existing durable state that
    only stored a hook line cursor. It scans once, returns complete
    records after ``start_event_count``, and reports the byte offset
    so future polls can seek directly.

    :param bridge_dir: Bridge directory path.
    :param start_event_count: One-based cursor; lines at or before
        this count are skipped.
    :returns: Complete hook records plus updated line and byte cursors.
    """
    read_result = _read_complete_jsonl_records(
        bridge_dir / _HOOKS_FILE,
        byte_offset=0,
        start_line=0,
        emit_after_line=start_event_count,
    )
    transcript_root = sandboxed_transcript_root(bridge_dir)
    records = [
        _hook_record_from_jsonl_record(record, transcript_root) for record in read_result.records
    ]
    return HookReadResult(
        event_cursor=read_result.line_cursor,
        byte_offset=read_result.byte_offset,
        records=records,
    )


def read_hook_events_from_offset(
    bridge_dir: Path,
    byte_offset: int,
    *,
    start_event_count: int,
) -> HookReadResult:
    """
    Read hook records appended after a byte offset.

    Only complete newline-terminated JSONL records are returned. A
    partial trailing hook record leaves the byte offset unchanged so
    the next poll retries it after Claude finishes the write.

    :param bridge_dir: Bridge directory path.
    :param byte_offset: Byte offset already consumed, e.g. ``1024``.
    :param start_event_count: Count of complete hook records already
        consumed. Used to keep the legacy cursor monotonic while byte
        offsets drive the actual seek.
    :returns: Complete hook records plus updated line and byte cursors.
    """
    read_result = _read_complete_jsonl_records(
        bridge_dir / _HOOKS_FILE,
        byte_offset=byte_offset,
        start_line=start_event_count,
    )
    transcript_root = sandboxed_transcript_root(bridge_dir)
    records = [
        _hook_record_from_jsonl_record(record, transcript_root) for record in read_result.records
    ]
    return HookReadResult(
        event_cursor=read_result.line_cursor,
        byte_offset=read_result.byte_offset,
        records=records,
    )


def stop_hook_seen_since(bridge_dir: Path, start_event_count: int) -> bool:
    """
    Return whether Claude reported a stop event after a hook cursor.

    Only counts stop events from the parent Claude process. A foreign
    native session, ``agent_id``, or ``subagents/`` transcript identifies
    a child whose completion must not end the parent's turn.

    :param bridge_dir: Bridge directory path.
    :param start_event_count: Hook record count captured before a
        message is injected into the Claude terminal.
    :returns: ``True`` once a parent-process ``Stop`` or
        ``StopFailure`` hook has been recorded after the cursor.
    """
    path = bridge_dir / _HOOKS_FILE
    parent_session_ids = read_seen_claude_session_ids(bridge_dir)
    try:
        with path.open("r", encoding="utf-8") as handle:
            for index, line in enumerate(handle, start=1):
                if index <= start_event_count:
                    continue
                try:
                    envelope = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = envelope.get("payload") if isinstance(envelope, dict) else None
                event_name = payload.get("hook_event_name") if isinstance(payload, dict) else None
                if event_name in {"Stop", "StopFailure"} and isinstance(payload, dict):
                    native_session_id = payload.get("session_id")
                    if (
                        parent_session_ids
                        and isinstance(native_session_id, str)
                        and native_session_id
                        and native_session_id not in parent_session_ids
                    ):
                        continue
                    transcript_path = payload.get("transcript_path")
                    if isinstance(transcript_path, str) and "/subagents/" in transcript_path:
                        continue
                    if payload.get("agent_id"):
                        continue
                    return True
    except FileNotFoundError:
        return False
    return False


# Terminal per-task ``status`` values in a ``Stop`` hook's ``background_tasks``
# array. Claude Code retains finished/stopped shells in that array rather than
# reaping them (claude-code issues #67895, #59456, #14049), so counting the raw
# length would over-count and leave the "N background tasks still running"
# indicator stuck after a shell exited. We exclude these known terminal states
# and count everything else as live — unknown/absent statuses count as running
# so a payload variant can never UNDER-count and re-hide a genuinely running
# shell (the bug this whole feature fixes). ``"running"`` / ``"completed"`` /
# ``"failed"`` are the documented values (CHANGELOG v2.1.145+); ``"stopped"`` /
# ``"killed"`` appear in the codebase/issues but are not formally documented.
_TERMINAL_BACKGROUND_TASK_STATUSES: frozenset[str] = frozenset(
    {"completed", "failed", "stopped", "killed"}
)

# Bound the forwarded detail so a pathological hook payload can't bloat the
# status event: at most this many shells, each string field clamped in length.
_BACKGROUND_TASK_FORWARD_LIMIT = 100
_BACKGROUND_TASK_FIELD_MAX_CHARS = 512
_BACKGROUND_TASK_FIELDS: tuple[str, ...] = ("id", "type", "status", "description", "command")
_BACKGROUND_AGENT_TASK_TYPES: frozenset[str] = frozenset({"agent", "local_agent", "subagent"})
_TURN_END_SCAN_BYTES = 256 * 1024


def _is_background_shell(raw: object) -> bool:
    """Return whether a Claude background-task entry belongs in the shell tally."""
    if not isinstance(raw, dict):
        return True
    return raw.get("type") not in _BACKGROUND_AGENT_TASK_TYPES


def _background_agent_hold(
    payload: _JsonObject, transcript_root: Path | None = None
) -> _JsonObject | None:
    """Where the turn's last reply ends at a ``Stop`` that left an agent running, if one did.

    The hold also keeps the running agents' display fields, so the session can
    say what it is still waiting on.
    """
    raw_tasks = payload.get("background_tasks")
    transcript_path = payload.get("transcript_path")
    if not isinstance(raw_tasks, list) or not isinstance(transcript_path, str):
        return None
    running = [
        task
        for task in raw_tasks
        if isinstance(task, dict)
        and task.get("type") in _BACKGROUND_AGENT_TASK_TYPES
        and task.get("status") not in _TERMINAL_BACKGROUND_TASK_STATUSES
    ]
    if not running:
        return None
    offset = _offset_after_last_main_reply(transcript_path, transcript_root)
    if offset is None:
        return None
    agents = [
        detail
        for task in running[:_BACKGROUND_TASK_FORWARD_LIMIT]
        if (detail := _normalize_background_task(task)) is not None
    ]
    return {"transcript_path": transcript_path, "transcript_offset": offset, "agents": agents}


def _offset_after_last_main_reply(
    transcript_path: str, transcript_root: Path | None = None
) -> int | None:
    """Byte offset just past the transcript's last main ``assistant`` entry, if near the end.

    Claude runs ``Stop`` hooks in parallel and may already have appended a blocking
    hook's feedback, so the file size at ``Stop`` is not the turn's end.
    """
    try:
        with open_transcript(transcript_path, transcript_root) as handle:
            start = max(0, handle.seek(0, os.SEEK_END) - _TURN_END_SCAN_BYTES)
            handle.seek(start)
            tail = handle.read()
    except OSError:
        return None
    position, found = start, None
    for line in tail.splitlines(keepends=True):
        position += len(line)
        if line.endswith(b"\n") and _main_conversation_entry_type(line) == "assistant":
            found = position
    return found


def _main_conversation_entry_type(line: bytes) -> str | None:
    try:
        entry = json.loads(line)
    except ValueError:
        return None
    if not isinstance(entry, dict) or entry.get("isSidechain"):
        return None
    entry_type = entry.get("type")
    return entry_type if isinstance(entry_type, str) else None


def _normalize_background_task(raw: object) -> _JsonObject | None:
    """
    Pick the display fields off one raw ``background_tasks`` entry.

    Keeps only the string fields the UI renders (see
    :data:`_BACKGROUND_TASK_FIELDS`), each clamped to
    :data:`_BACKGROUND_TASK_FIELD_MAX_CHARS`. Non-dict entries and entries
    with no usable field return ``None`` so callers can drop them — the count
    still includes them, but there is nothing to show.

    :param raw: One element of the hook payload's ``background_tasks`` array.
    :returns: A trimmed field dict, or ``None`` when nothing usable remains.
    """
    if not isinstance(raw, dict):
        return None
    out: _JsonObject = {}
    for key in _BACKGROUND_TASK_FIELDS:
        value = raw.get(key)
        if isinstance(value, str) and value:
            out[key] = value[:_BACKGROUND_TASK_FIELD_MAX_CHARS]
    return out or None


def _background_task_summary(raw: object) -> str:
    """Bound both work and output; never log task descriptions, commands or ids."""
    if type(raw) is not list:
        return "absent" if raw is None else "malformed"
    counts: dict[str, int] = {}
    for task in raw[:100]:
        values = []
        for key, allowed in (
            (
                "type",
                r"shell|local_bash|agent|local_agent|subagent|teammate|remote_agent|cloud_session|workflow"
                r"|cloud session|monitor|MCP task|dream|auto-mode scan|memory import",
            ),
            ("status", r"running|pending|waiting|in_progress|completed|failed|stopped|killed"),
        ):
            value = task.get(key) if type(task) is dict else None
            known = type(value) is str and len(value) < 32 and re.fullmatch(allowed, value)
            values.append(value if known else "other")
        group = ":".join(values)
        counts[group] = counts.get(group, 0) + 1
    return (
        f"counts={dict(sorted(counts.items())[:12])} capped={len(raw) > 100 or len(counts) > 12}"
    )


def _hook_record_from_jsonl_record(
    record: _JsonlRecord, transcript_root: Path | None = None
) -> ClaudeHookRecord:
    """
    Convert one complete hook JSONL line into a hook record.

    :param record: Complete JSONL record read from ``hooks.jsonl``.
    :param transcript_root: A sandboxed session's transcript root. A recorded
        path outside it is dropped, as if the hook had reported none.
    :returns: Hook record with an event name when present. Malformed
        complete lines return ``event_name=None`` so callers can
        still advance durable cursors past them.
    """
    event_name: str | None = None
    try:
        envelope = json.loads(record.text) if record.text is not None else None
    except json.JSONDecodeError:
        envelope = None
    payload = envelope.get("payload") if isinstance(envelope, dict) else None
    raw_event_name = payload.get("hook_event_name") if isinstance(payload, dict) else None
    if isinstance(raw_event_name, str) and raw_event_name:
        event_name = raw_event_name
    raw_source = payload.get("source") if isinstance(payload, dict) else None
    raw_model = (
        payload.get("model")
        if event_name == "SessionStart" and isinstance(payload, dict)
        else None
    )
    raw_recorded_at = envelope.get("recorded_at") if isinstance(envelope, dict) else None
    raw_claude_session_id = payload.get("session_id") if isinstance(payload, dict) else None
    raw_transcript_path = payload.get("transcript_path") if isinstance(payload, dict) else None
    if (
        transcript_root is not None
        and isinstance(raw_transcript_path, str)
        and contained_transcript_path(raw_transcript_path, transcript_root) is None
    ):
        raw_transcript_path = None
    raw_agent_id = payload.get("agent_id") if isinstance(payload, dict) else None
    raw_previous_claude_session_id = (
        payload.get("omnigent_previous_claude_session_id") if isinstance(payload, dict) else None
    )
    raw_claude_session_was_seen = (
        payload.get("omnigent_claude_session_was_seen") if isinstance(payload, dict) else None
    )
    raw_clear_rotated_to = (
        payload.get("omnigent_clear_rotated_to") if isinstance(payload, dict) else None
    )
    raw_fork_detected = (
        payload.get("omnigent_fork_detected") if isinstance(payload, dict) else None
    )
    raw_fork_rotated_to = (
        payload.get("omnigent_fork_rotated_to") if isinstance(payload, dict) else None
    )
    # Extract todos from PostToolUse/TodoWrite hook payloads. Claude Code
    # fires this hook after every TodoWrite call with ``tool_input.todos``
    # containing the updated list. Other PostToolUse events have no todos.
    todos: list[_JsonObject] | None = None
    task_id: str | None = None
    task_subject: str | None = None
    task_status: str | None = None
    if event_name == "PostToolUse" and isinstance(payload, dict):
        raw_tool_name = payload.get("tool_name")
        if raw_tool_name == "TodoWrite":
            raw_tool_input = payload.get("tool_input")
            if isinstance(raw_tool_input, dict):
                raw_todos = raw_tool_input.get("todos")
                if isinstance(raw_todos, list):
                    todos = [t for t in raw_todos if isinstance(t, dict)]
        elif raw_tool_name == "TaskUpdate":
            raw_tool_input = payload.get("tool_input")
            if isinstance(raw_tool_input, dict):
                raw_task_id = raw_tool_input.get("taskId")
                raw_task_status = raw_tool_input.get("status")
                if isinstance(raw_task_id, str) and raw_task_id:
                    task_id = raw_task_id
                if isinstance(raw_task_status, str) and raw_task_status:
                    task_status = raw_task_status
    elif event_name == "TaskCreated" and isinstance(payload, dict):
        raw_task_id = payload.get("task_id")
        raw_task_subject = payload.get("task_subject")
        if isinstance(raw_task_id, str) and raw_task_id:
            task_id = raw_task_id
        if isinstance(raw_task_subject, str) and raw_task_subject:
            task_subject = raw_task_subject
        task_status = "pending"
    elif event_name == "TaskCompleted" and isinstance(payload, dict):
        raw_task_id = payload.get("task_id")
        if isinstance(raw_task_id, str) and raw_task_id:
            task_id = raw_task_id
        task_status = "completed"
    background_task_count = 0
    background_tasks: list[_JsonObject] | None = None
    background_task_summary = "absent"
    if event_name == "Stop" and isinstance(payload, dict):
        raw_bg = payload.get("background_tasks")
        with contextlib.suppress(Exception):
            background_task_summary = _background_task_summary(raw_bg)
        if isinstance(raw_bg, list):
            # Keep only shells still running: Claude Code leaves finished
            # shells in the array (see _TERMINAL_BACKGROUND_TASK_STATUSES), so a
            # raw len() over-counts and pins the indicator after they exit. An
            # unknown/absent status counts as running so a payload variant can
            # never re-hide a genuinely running shell.
            running = [
                task
                for task in raw_bg
                if _is_background_shell(task)
                and not (
                    isinstance(task, dict)
                    and task.get("status") in _TERMINAL_BACKGROUND_TASK_STATUSES
                )
            ]
            background_task_count = len(running)
            # Detail for the UI. Non-dict / field-less entries drop out here
            # but still count above, so the tally can't under-count.
            details = [
                detail
                for task in running[:_BACKGROUND_TASK_FORWARD_LIMIT]
                if (detail := _normalize_background_task(task)) is not None
            ]
            background_tasks = details or None
    failure_category: str | None = None
    failure_message: str | None = None
    failure_context: FailureContext | None = None
    completion_output: str | None = None
    if event_name == "Stop" and isinstance(payload, dict):
        raw_output = payload.get("last_assistant_message")
        if isinstance(raw_output, str):
            completion_output = raw_output
    if event_name == "StopFailure" and isinstance(payload, dict):
        failure_category = _bounded_hook_text(payload.get("error"), _FAILURE_CATEGORY_MAX_CHARS)
        # ``error_details`` is the purpose-built API error field; ``last_assistant_message``
        # can hold prior-turn prose when the failure fires before any new output.
        raw_details = _bounded_hook_text(payload.get("error_details"), _FAILURE_MESSAGE_MAX_CHARS)
        original_details = payload.get("error_details")
        failure_context = claude_failure_context(
            payload,
            error_text=original_details if isinstance(original_details, str) else None,
        )
        failure_message = (
            _display_text(raw_details, is_api_error=True) if raw_details is not None else None
        )
    return ClaudeHookRecord(
        event_cursor=record.line_number,
        byte_offset=record.next_byte_offset,
        event_name=event_name,
        completion_anchor=(
            payload["omnigent_completion_anchor"]
            if isinstance(payload, dict)
            and type(payload.get("omnigent_completion_anchor")) is int
            and payload["omnigent_completion_anchor"] >= 0
            and not payload.get("stop_hook_active")
            and payload.get("decision") != "block"
            else None
        ),
        recorded_at=raw_recorded_at
        if isinstance(raw_recorded_at, (int, float)) and not isinstance(raw_recorded_at, bool)
        else None,
        source=raw_source if isinstance(raw_source, str) and raw_source else None,
        model=raw_model.strip() if isinstance(raw_model, str) and raw_model.strip() else None,
        claude_session_id=(
            raw_claude_session_id
            if isinstance(raw_claude_session_id, str) and raw_claude_session_id
            else None
        ),
        transcript_path=(
            Path(raw_transcript_path)
            if isinstance(raw_transcript_path, str) and raw_transcript_path
            else None
        ),
        agent_id=raw_agent_id if isinstance(raw_agent_id, str) and raw_agent_id else None,
        previous_claude_session_id=(
            raw_previous_claude_session_id
            if isinstance(raw_previous_claude_session_id, str) and raw_previous_claude_session_id
            else None
        ),
        claude_session_was_seen=(
            raw_claude_session_was_seen if isinstance(raw_claude_session_was_seen, bool) else None
        ),
        clear_rotated_to=(
            raw_clear_rotated_to
            if isinstance(raw_clear_rotated_to, str) and raw_clear_rotated_to
            else None
        ),
        fork_detected=raw_fork_detected is True,
        fork_rotated_to=(
            raw_fork_rotated_to
            if isinstance(raw_fork_rotated_to, str) and raw_fork_rotated_to
            else None
        ),
        todos=todos,
        task_id=task_id,
        task_subject=task_subject,
        task_status=task_status,
        background_task_count=background_task_count,
        background_tasks=background_tasks,
        background_task_summary=background_task_summary,
        failure_category=failure_category,
        failure_message=failure_message,
        failure_context=failure_context,
        completion_output=completion_output,
    )


# Bounds on ``StopFailure`` text copied into the failed status edge.
_FAILURE_CATEGORY_MAX_CHARS = 100
_FAILURE_MESSAGE_MAX_CHARS = 4000


def _bounded_hook_text(value: object, max_chars: int) -> str | None:
    """
    Return a stripped, length-bounded hook string field.

    :param value: Raw payload value, e.g. ``"rate_limit"``.
    :param max_chars: Maximum characters kept, e.g. ``100``.
    :returns: The trimmed text, or ``None`` when absent, blank, or not a string.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:max_chars] if text else None


def _read_complete_jsonl_records(
    path: Path,
    *,
    byte_offset: int,
    start_line: int,
    emit_after_line: int | None = None,
    byte_limit: int | None = None,
    resume_check: bytes | None = None,
    transcript_root: Path | None = None,
) -> _JsonlReadResult:
    """
    Read complete newline-terminated records from a JSONL file.

    The reader seeks to ``byte_offset`` and stops before a trailing
    partial line. That partial line's bytes are retried by the next
    poll after the writer appends its newline.

    :param path: JSONL file path.
    :param byte_offset: Byte offset where reading should begin,
        e.g. ``4096``.
    :param start_line: Count of complete records before
        ``byte_offset``, e.g. ``12``.
    :param emit_after_line: When provided, complete records at or
        before this line number are counted for cursor migration but
        not decoded or stored.
    :param byte_limit: When provided, the read stops before a record
        that would take it more than this many bytes past where it
        began, e.g. ``1048576``.
    :param resume_check: When provided, the bytes expected just before
        ``byte_offset``: the previous result's ``tail``, or ``b""`` at
        offset 0. A file without them there was rewritten and is read from
        its start. The returned ``tail`` is cut from the bytes this read
        parsed, so a rewrite of them at any later time fails the next check.
    :param transcript_root: A sandboxed session's transcript root. When set,
        a path outside it, or a symlinked final component, reads as missing.
    :returns: Complete records plus updated line and byte cursors.
    """
    if byte_offset < 0:
        raise ValueError(f"byte_offset must be non-negative, got {byte_offset}")
    if start_line < 0:
        raise ValueError(f"start_line must be non-negative, got {start_line}")
    records: list[_JsonlRecord] = []
    dropped_trailing_record = False
    byte_limit_reached = False
    restarted = False
    tail = b""
    cursor = start_line
    position = byte_offset
    try:
        with (
            path.open("rb") if transcript_root is None else open_transcript(path, transcript_root)
        ) as handle:
            handle.seek(0, os.SEEK_END)
            file_size = handle.tell()
            if byte_offset > file_size or (
                resume_check
                and _bytes_before(handle, byte_offset, len(resume_check)) != resume_check
            ):
                restarted = True
                handle.seek(0)
                cursor = 0
                position = 0
            else:
                handle.seek(byte_offset)
                tail = resume_check or b""
            limit_end = None if byte_limit is None else position + byte_limit
            while True:
                record_start = position
                if limit_end is None:
                    raw = handle.readline()
                else:
                    # One byte more than is left shows whether the record would pass the limit.
                    left = limit_end - position
                    raw = handle.readline(left + 1)
                    if len(raw) > left:
                        byte_limit_reached = True
                        break
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    dropped_trailing_record = True
                    break
                position = handle.tell()
                cursor += 1
                if resume_check is not None:
                    tail = (tail + raw[-_JSONL_RESUME_CHECK_BYTES:])[-_JSONL_RESUME_CHECK_BYTES:]
                if emit_after_line is not None and cursor <= emit_after_line:
                    continue
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    text = None
                records.append(
                    _JsonlRecord(
                        line_number=cursor,
                        byte_offset=record_start,
                        next_byte_offset=position,
                        text=text,
                    )
                )
    except FileNotFoundError as exc:
        _report_unusable_root(transcript_root)
        return _JsonlReadResult(
            line_cursor=start_line,
            byte_offset=byte_offset,
            records=[],
            os_error=exc,
        )
    except OSError as exc:
        if transcript_root is None:
            raise
        # A confined read that fails for any reason reads as missing.
        _report_unusable_root(transcript_root)
        return _JsonlReadResult(
            line_cursor=start_line, byte_offset=byte_offset, records=[], os_error=exc
        )
    return _JsonlReadResult(
        line_cursor=cursor,
        byte_offset=position,
        records=records,
        dropped_trailing_record=dropped_trailing_record,
        byte_limit_reached=byte_limit_reached,
        restarted=restarted,
        tail=tail,
    )


def _bytes_before(handle: BinaryIO, byte_offset: int, count: int) -> bytes:
    """Read up to *count* bytes ending at *byte_offset*, fewer near the file's start."""
    start = max(0, byte_offset - count)
    handle.seek(start)
    return handle.read(byte_offset - start)


def write_tmux_target(
    bridge_dir: Path,
    *,
    socket_path: Path,
    tmux_target: str,
    pid: int | None = None,
) -> None:
    """
    Advertise the tmux socket + target for the Claude terminal.

    The runner calls this after launching the ``claude/main`` terminal
    so the harness can shell out to ``tmux send-keys`` against the
    same private socket the terminal was launched on.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :param socket_path: Absolute path to the terminal's private tmux
        socket, e.g. ``Path("/tmp/.../tmux.sock")``.
    :param tmux_target: tmux pane target string, e.g. ``"claude:0.0"``.
    :param pid: Optional Claude process pid, recorded for diagnostics.
    :returns: None.
    """
    _ensure_secure_dir(bridge_dir)
    payload: _JsonObject = {
        "socket_path": str(socket_path),
        "tmux_target": tmux_target,
        "updated_at": time.time(),
    }
    if pid is not None:
        payload["pid"] = pid
    _write_json_file(bridge_dir / _TMUX_FILE, payload)


@delivery_diagnostics.trace_delivery(
    session_id_reader=read_active_session_id, cancelled_error=ClaudeInjectionCancelled
)
@_serialize_bridge_injection
def inject_user_message(
    bridge_dir: Path,
    *,
    content: str,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> None:
    r"""
    Deliver a user message into the Claude terminal via tmux send-keys.

    Before typing, this waits for two readiness conditions: the runner
    advertising ``tmux.json``, then Claude Code's input box rendering
    (see :func:`_wait_for_claude_prompt_ready`). The second gate closes
    a race on freshly-created sessions where the first message would
    otherwise be typed into a still-booting TUI and silently dropped.
    Between the two, anything the person left occupying the composer
    from the embedded terminal — a ctrl+r history search, a rewind
    dialog, a ``/config`` panel, ``!`` shell mode — is dismissed with
    Escape, or cleared when it is a typed shell command (see
    :func:`_restore_occupied_input`), so the message reclaims the input box
    instead of being typed into that surface.

    Delivered as one bracketed paste via ``tmux load-buffer`` (from a
    temp file) + ``paste-buffer -p`` so interior newlines ride as raw CR
    inside the paste markers and Claude Code's TUI keeps multi-line
    input as data rather than submitting on each newline
    (anthropics/claude-code#52126). A message ending in ``\`` gets a
    trailing newline inside the paste — otherwise ``\`` + the submit
    ``Enter`` reads as a line-continuation and the message sits unsent.
    No other message gets one: Claude Code collapses a paste holding
    three or more line breaks into a ``[Pasted text #N +X lines]``
    placeholder. ``Enter`` is a separate tmux call. The file-based buffer
    path (not ``send-keys`` argv) matters: tmux caps a single
    client→server command at ~16KB, so a large message — e.g. a PR diff
    in a sub-agent dispatch — failed with "command too long".

    The submit is **verified, not fire-and-forget**: Claude Code
    coalesces rapid stdin bursts into a paste, so an Enter that lands
    while the TUI is still consuming the paste is folded in as a
    newline and the draft sits unsent. This helper first polls
    ``capture-pane`` until the draft is visible in the input box (the
    paste was committed), sends Enter, then polls that the draft left
    the box — re-sending Enter while it hasn't — and raises if the
    message never submits.

    A message leading with an *unknown* slash command passes through
    unescaped on the guess that it names a skill. When Claude Code
    rejects that guess ("Unknown command: /<name>") it drops the whole
    message without calling the model, so after such a submit the pane
    is watched briefly for the rejection and the message is re-delivered
    escaped (space prefix) as plain user text — the message is never
    silently swallowed. A recognized skill prints no rejection and runs
    exactly as before. Such a command's arguments are pasted after its
    ``/name `` has rendered: pasted together, arguments that collapse into
    the placeholder take the command with them as plain text.

    :param bridge_dir: Bridge directory path.
    :param content: User text from the Omnigent web UI. Must be non-empty.
    :param timeout_s: Seconds to wait for each readiness gate
        (``tmux.json`` advertised, then prompt rendered), e.g. ``30.0``.
        The prompt-rendered gate extends past this budget while the
        terminal's process is verifiably alive but still booting (see
        :func:`_wait_for_claude_prompt_ready`), so a slow host connect
        delivers the message late instead of dropping it.
    :returns: None.
    :raises RuntimeError: If the tmux target is not advertised in time,
        if Claude's input prompt never renders, if a ``tmux send-keys``
        invocation fails, or if the draft never leaves the input box
        after repeated submit Enters (message not delivered).
    :raises ClaudeInputBoxOccupied: If the input box stays in shell mode or the
        prompt-history search after the reclaim; nothing was typed.
    """
    delivery_diagnostics.set_stage("waiting_for_tmux")
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    delivery_diagnostics.set_stage("restoring_input")
    # A surface left occupying the composer swallows everything typed
    # below — and hides the input box, wedging the readiness gate — so
    # reclaim the input box before waiting on it.
    surface = _restore_occupied_input(
        info["socket_path"], info["tmux_target"], bridge_dir=bridge_dir
    )
    if surface is not None and surface != _OVERLAY_SURFACE:
        # An overlay may be launcher output the readiness gate waits through; a
        # box held in another mode never frees itself, and timing out reaps the pane.
        raise ClaudeInputBoxOccupied(
            f"Claude Code's input box is occupied by {surface}, so the message was not "
            "delivered. Open the terminal, dismiss it, then resend your message.",
            surface=surface,
        )
    # tmux.json only means the tmux session exists; Claude Code's input
    # box mounts a few seconds later. Block until the prompt renders so
    # the first message isn't typed into a still-booting TUI and dropped.
    delivery_diagnostics.set_stage("waiting_for_prompt")
    _wait_for_claude_prompt_ready(
        info["socket_path"],
        info["tmux_target"],
        timeout_s=timeout_s,
        bridge_dir=bridge_dir,
    )
    # Escape unsupported slash commands (e.g. ``/help``, ``/exit``) so the
    # Claude Code TUI treats them as user text instead of invoking a state
    # that Omnigent cannot drive. Allowed commands (``/clear``,
    # ``/model``, ``/fork``, skills, etc.) pass through unchanged.
    injected_text = _escape_unsupported_slash_command(content)
    needle = _submit_needle(content)
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    # A leading ``/name`` that is neither allowed nor known-dropped passes
    # through on the assumption it is a skill. Claude Code is the only
    # authority on that guess: when it does NOT recognize the name it
    # rejects the whole message ("Unknown command: /<name>") without ever
    # calling the model, silently swallowing the user's text. Baseline the
    # rejection count before submitting so a stale rejection already in
    # scrollback (same name, earlier message) cannot masquerade as this
    # message's rejection.
    unknown_name = _passthrough_slash_command_name(content)
    rejection_needle: str | None = None
    rejection_baseline = 0
    if unknown_name is not None:
        rejection_needle = f"{_UNKNOWN_COMMAND_REJECTION_PREFIX}/{unknown_name}"
        rejection_baseline = _count_unknown_command_rejections(
            _capture_pane(socket_path, tmux_target), rejection_needle
        )
    # A skill's long or multi-line arguments would collapse the whole draft into
    # plain text, so its ``/name `` is pasted first. The needle includes the start
    # of the arguments, so the command alone in the box doesn't match it.
    command_lead = ""
    submit_needle = needle
    if (parts := _skill_command_paste_parts(injected_text)) is not None:
        command_lead, command_args = parts
        injected_text = command_lead + command_args
        submit_needle = command_lead + _submit_needle(command_args)
    _paste_and_submit(
        bridge_dir,
        socket_path,
        tmux_target,
        text=injected_text,
        needle=submit_needle,
        command_lead=command_lead,
    )
    if rejection_needle is None:
        return
    if not _unknown_command_rejection_appeared(
        socket_path,
        tmux_target,
        needle=rejection_needle,
        baseline=rejection_baseline,
    ):
        # No rejection: Claude Code accepted the command (a real skill or
        # custom command) and the turn is underway.
        return
    # Claude Code dropped the message. Re-deliver it escaped so the text
    # reaches the model as a regular user message instead of vanishing.
    _logger.info(
        "claude-native: Claude Code rejected unknown command /%s; "
        "re-delivering the message escaped as plain text",
        unknown_name,
    )
    _paste_and_submit(
        bridge_dir,
        socket_path,
        tmux_target,
        text=_escape_slash_command_text(content),
        needle=needle,
    )


def _paste_and_submit(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    text: str,
    needle: str,
    command_lead: str = "",
) -> None:
    r"""
    Deliver *text* into Claude's input box as one paste plus a verified Enter.

    The delivery core of :func:`inject_user_message` (see its docstring for
    the full hazard notes): clear any leftover draft, bracketed-paste the
    payload via ``load-buffer`` + ``paste-buffer -p``, wait for the draft to
    visibly commit, submit, and verify the draft left the box — re-sending
    Enter while it verifiably hasn't.

    :param bridge_dir: Bridge directory path (hosts the paste temp file).
    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param text: Exact text to paste (already escaped as needed).
    :param needle: Draft marker from :func:`_submit_needle`; empty skips
        draft-visibility verification (blind submit).
    :param command_lead: Leading ``/name `` of *text* to paste on its own
        first (see :func:`_skill_command_paste_parts`), e.g.
        ``"/setup-project "``; *needle* must then include the start of the
        arguments. Empty pastes *text* at once.
    :returns: None.
    :raises ClaudeUserPromptPending: If a question or permission prompt is
        pending before the submit Enter; the message was not sent.
    :raises ClaudeComposerNotCleared: If a draft left in the input box could
        not be cleared first; the message was not sent.
    :raises RuntimeError: If a ``tmux`` invocation fails, if the draft
        never leaves the input box after repeated submit Enters, or if a
        prompt appears after the submit Enter.
    """
    delivery_diagnostics.start_attempt()
    delivery_diagnostics.set_stage("checking_pending_prompt")
    if has_pending_user_prompt(bridge_dir):
        raise ClaudeUserPromptPending(
            "Answer the pending Claude question or permission request before sending a message.",
            nothing_typed=True,
        )
    delivery_diagnostics.set_stage("encoding")
    # Trailing line breaks add nothing before the submit Enter, and a third CR
    # collapses the paste into a placeholder.
    payload = _paste_payload_bytes(text).rstrip(b"\r")
    if not payload:
        raise RuntimeError(
            "The message has no text to paste into Claude Code (only line breaks or "
            "control characters). The message was not delivered."
        )
    if payload.endswith(b"\\"):
        # Append a CR only when a trailing backslash would consume the submit Enter.
        payload += b"\r"
    tail_needle = _submit_tail_needle(text) if needle else ""
    delivery_diagnostics.set_stage("pasting")
    # Clear stale text first, or the paste lands inside the person's draft and
    # Enter submits both together.
    _clear_composer(socket_path, tmux_target, bridge_dir=bridge_dir)
    transcript_before_paste = _capture_pane(socket_path, tmux_target)
    draft_seen, pane, polls, empty_captures, paste_wait_started = _paste_draft(
        bridge_dir,
        socket_path,
        tmux_target,
        payload=payload,
        command_lead=command_lead,
        needle=needle,
        tail_needle=tail_needle,
    )
    box = _composer_box(pane)
    # A TUI that submits the paste itself leaves an empty box and a new transcript line.
    submitted_by_paste = bool(needle) and (
        pane.count(needle) > transcript_before_paste.count(needle)
    )
    if (
        not draft_seen
        and not submitted_by_paste
        and (box is None or (box.framed and "".join(box.rows).strip() == _CLAUDE_PROMPT_GLYPH))
    ):
        # A resuming TUI can drop the paste, then remount an empty composer
        # before the draft wait ends. Recover once before sending any Enter.
        delivery_diagnostics.set_stage("waiting_for_composer")
        _wait_for_claude_prompt_ready(
            socket_path,
            tmux_target,
            timeout_s=_TMUX_READY_TIMEOUT_S,
            bridge_dir=bridge_dir,
            extend_for_slow_boot=False,
        )
        _clear_composer(socket_path, tmux_target, bridge_dir=bridge_dir)
        draft_seen, pane, polls, empty_captures, paste_wait_started = _paste_draft(
            bridge_dir,
            socket_path,
            tmux_target,
            payload=payload,
            command_lead=command_lead,
            needle=needle,
            tail_needle=tail_needle,
        )
    delivery_diagnostics.record_draft(
        pane=pane,
        needle=needle,
        prompt_glyph=_CLAUDE_PROMPT_GLYPH,
        draft_seen=draft_seen,
        start=paste_wait_started,
        polls=polls,
        empty_captures=empty_captures,
    )
    delivery_diagnostics.record_submit_composer(pane=pane, box_reader=_composer_box, baseline=True)
    time.sleep(_PASTE_SETTLE_S)
    delivery_diagnostics.set_stage("checking_pending_prompt")
    if has_pending_user_prompt(bridge_dir):
        raise ClaudeUserPromptPending(
            "Claude is waiting for an explicit answer; message not sent."
        )
    delivery_diagnostics.set_stage("submitting")
    transcript_path = read_transcript_path(bridge_dir)
    native_session_id = read_claude_session_id(bridge_dir)
    submit_boundary = (
        capture_submit_boundary(
            transcript_path,
            native_session_id,
            **(
                {"transcript_root": root}
                if (root := sandboxed_transcript_root(bridge_dir)) is not None
                else {}
            ),
        )
        if transcript_path is not None and native_session_id is not None
        else None
    )
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
    delivery_diagnostics.record_details(submit_sent=True)
    if not draft_seen:
        delivery_diagnostics.record_details(verification="unverified")
        # The draft was never observed, so its absence proves nothing —
        # verification would trivially "pass". Submit blind as before.
        return
    # Verify the submit took: a successful Enter clears the input box.
    # If the draft is still sitting there the Enter was swallowed into
    # the paste burst as a newline — re-send it (the retry lands well
    # after the burst, so it submits). Each Enter only fires while the
    # draft is verifiably still present, so a retry can never hit an
    # empty prompt or a permission dialog of the started turn.
    delivery_diagnostics.set_stage("verifying_submit")
    try:
        accepted = _verify_submit_accepted(
            socket_path,
            tmux_target,
            needle=needle,
            tail_needle=tail_needle,
            what="submitted message",
            bridge_dir=bridge_dir,
            submit_boundary=submit_boundary,
            submitted_text=text,
        )
    except ClaudeUserPromptPending as exc:
        # The Enter already went out, so the prompt may belong to this message's own turn.
        raise RuntimeError(
            "Claude is waiting for an explicit answer after the message was submitted; "
            "it may already have been delivered."
        ) from exc
    if accepted:
        return
    raise ClaudeMessageNotAccepted(
        f"Claude Code did not accept the submitted message within {_SUBMIT_VERIFY_TIMEOUT_S}s "
        "(the draft is still in the input box). The message was not delivered."
    )


def _paste_draft(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    payload: bytes,
    command_lead: str,
    needle: str,
    tail_needle: str,
) -> tuple[bool, str, int, int, float]:
    """
    Paste the draft, sending a skill command's ``/name `` and its arguments separately.

    The arguments go in only once the command shows in the box, so the two
    pastes can't arrive as one that collapses into a placeholder. When the
    command, or then its arguments, doesn't show within the paste budget,
    the box is cleared and the whole draft pasted at once as before. A box
    that may hold only the command is never submitted, which would run the
    skill without its arguments.

    :param bridge_dir: Bridge directory whose temp paste file is written here.
    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string.
    :param payload: Encoded paste bytes of the whole draft.
    :param command_lead: Leading ``/name `` of the draft to paste first, e.g.
        ``"/setup-project "``; empty pastes *payload* at once.
    :param needle: Marker for the whole draft, e.g. ``"/setup-project Triage"``.
    :param tail_needle: End-of-draft marker from :func:`_submit_tail_needle`; the
        arguments' wait skips it when the command alone contains it.
    :returns: The last paste's :func:`_paste_and_await_draft` result.
    :raises ClaudeComposerNotCleared: If a split draft that didn't show could
        not be cleared; nothing more was pasted.
    :raises RuntimeError: If a ``tmux`` invocation fails.
    """
    if command_lead:
        lead_payload = _paste_payload_bytes(command_lead)
        lead_seen = _paste_and_await_draft(
            bridge_dir,
            socket_path,
            tmux_target,
            payload=lead_payload,
            needle=command_lead.strip(),
        )[0]
        delivery_diagnostics.record_details(command_lead_seen=lead_seen)
        if lead_seen:
            # A tail found in the command already showing can't tell the arguments arrived.
            arguments_tail = tail_needle
            if _comparable_draft_text(tail_needle) in _comparable_draft_text(command_lead):
                arguments_tail = ""
            arguments = _paste_and_await_draft(
                bridge_dir,
                socket_path,
                tmux_target,
                payload=payload.removeprefix(lead_payload),
                needle=needle,
                tail_needle=arguments_tail,
            )
            delivery_diagnostics.record_details(command_arguments_seen=arguments[0])
            if arguments[0]:
                return arguments
        _clear_composer(socket_path, tmux_target, bridge_dir=bridge_dir)
    return _paste_and_await_draft(
        bridge_dir,
        socket_path,
        tmux_target,
        payload=payload,
        needle=needle,
        tail_needle=tail_needle,
    )


def _paste_and_await_draft(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    payload: bytes,
    needle: str,
    tail_needle: str = "",
) -> tuple[bool, str, int, int, float]:
    """
    Paste *payload* into the composer, then poll until its draft shows or the paste budget ends.

    :param bridge_dir: Bridge directory whose temp paste file is written here.
    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string.
    :param payload: Encoded paste bytes, including any backslash-protecting CR.
    :param needle: Draft marker from :func:`_submit_needle`.
    :param tail_needle: End-of-draft marker from :func:`_submit_tail_needle`.
    :returns: ``(draft_seen, last_pane, polls, empty_captures, wait_started)``.
    :raises RuntimeError: If a ``tmux`` invocation fails.
    """
    # Use a tmux buffer, not ``send-keys`` argv: tmux caps a client→server
    # command at ~16KB. ``load-buffer`` avoids the cap; ``paste-buffer -p``
    # keeps interior CRs as data, not submits (anthropics/claude-code#52126).
    paste_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=bridge_dir, prefix="paste_", suffix=".bin", delete=False
        ) as paste_file:
            paste_path = paste_file.name
            paste_file.write(payload)
        _run_tmux(socket_path, "load-buffer", "-b", "omnigent-paste", paste_path)
        _run_tmux(
            socket_path,
            "paste-buffer",
            "-p",  # bracketed-paste markers — the TUI keeps newlines as data
            "-d",  # drop the buffer after pasting (no stale copies server-side)
            "-b",
            "omnigent-paste",
            "-t",
            tmux_target,
        )
        delivery_diagnostics.record_details(paste_sent=True)
    finally:
        if paste_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(paste_path)
    # Wait until the TUI has visibly committed the paste into its input box
    # before submitting. An Enter that races a paste burst becomes a newline
    # inside the draft instead of a submit. Best-effort: a draft that never
    # becomes identifiable falls through after the timeout.
    delivery_diagnostics.set_stage("waiting_for_draft")
    draft_seen = False
    pane = ""
    polls = 0
    empty_captures = 0
    wait_started = time.monotonic()
    deadline = wait_started + _PASTE_COMMIT_TIMEOUT_S
    while time.monotonic() < deadline:
        pane = _capture_pane(socket_path, tmux_target)
        polls += 1
        empty_captures += not pane.strip()
        if _draft_in_input_box(pane, needle, tail_needle=tail_needle):
            draft_seen = True
            break
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
    return draft_seen, pane, polls, empty_captures, wait_started


def _verify_submit_accepted(
    socket_path: str,
    tmux_target: str,
    *,
    needle: str,
    what: str,
    tail_needle: str = "",
    bridge_dir: Path | None = None,
    submit_boundary: SubmitBoundary | None = None,
    submitted_text: str | None = None,
) -> bool:
    """
    Wait for a submitted draft to leave the input box, re-sending Enter.

    A transiently unresponsive TUI (a CPU-starved host, a long paste
    burst) can take tens of seconds to process the submit while the
    committed draft sits visibly in the box. Failing at a short fixed
    window turned that recoverable slowness into a failed turn with the
    message dropped, so this wait out-lasts realistic starvation: a
    warning is logged once at :data:`_SUBMIT_SLOW_ACCEPT_WARN_S`, the
    Enter retries back off exponentially (each retry into a stalled TUI
    queues in the pty and replays on recovery, so fewer is safer), and
    only after :data:`_SUBMIT_VERIFY_TIMEOUT_S` does the caller fail.

    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param needle: Draft marker from :func:`_submit_needle`.
    :param what: Label for log lines, e.g. ``"submitted message"``.
    :param tail_needle: End-of-draft marker from :func:`_submit_tail_needle`.
    :param bridge_dir: Bridge whose pending questions protect submit retries.
    :param submit_boundary: Native transcript boundary captured before Enter.
    :param submitted_text: Full submitted text; a marker alone cannot identify a refusal.
    :returns: ``True`` when the draft left the input box (accepted),
        ``False`` when it is still there after the full window.
    :raises ClaudeSubmitBlockedUnconfirmed: A fresh matching refusal appeared;
        ownership of the web input remains unconfirmed.
    :raises RuntimeError: Pane capture remains unavailable after submitting;
        delivery cannot be confirmed safely.
    """
    start = time.monotonic()
    last_enter = start
    retry_interval = _SUBMIT_RETRY_INTERVAL_S
    warned = False
    retries = 0
    polls = 0
    pane = ""
    while time.monotonic() - start < _SUBMIT_VERIFY_TIMEOUT_S:
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
        pane = _capture_pane(socket_path, tmux_target)
        polls += 1
        delivery_diagnostics.record_submit_composer(pane=pane, box_reader=_composer_box)
        if (
            bridge_dir is not None
            and submit_boundary is not None
            and submitted_text is not None
            and _fresh_matching_hook_block(bridge_dir, submit_boundary, submitted_text)
        ):
            delivery_diagnostics.record_verification(
                draft_still_present=_draft_in_input_box(pane, needle, tail_needle=tail_needle),
                pane=pane,
                needle=needle,
                prompt_glyph=_CLAUDE_PROMPT_GLYPH,
                start=start,
                retries=retries,
                polls=polls,
            )
            delivery_diagnostics.record_details(verification="hook_block_unowned")
            raise ClaudeSubmitBlockedUnconfirmed(
                "A hook blocked a matching prompt in Claude's terminal. Web message delivery "
                "could not be confirmed; inspect the terminal before retrying."
            )
        # An empty capture can be a repaint or failed tmux read. It proves
        # neither that the draft cleared nor that another Enter is safe.
        if not pane.strip():
            continue
        if not _draft_in_input_box(pane, needle, tail_needle=tail_needle):
            delivery_diagnostics.record_verification(
                draft_still_present=False,
                pane=pane,
                needle=needle,
                prompt_glyph=_CLAUDE_PROMPT_GLYPH,
                start=start,
                retries=retries,
                polls=polls,
            )
            if warned:
                _logger.info(
                    "claude-native: %s accepted after %.1fs of an unresponsive TUI",
                    what,
                    time.monotonic() - start,
                )
            return True
        now = time.monotonic()
        if not warned and now - start >= _SUBMIT_SLOW_ACCEPT_WARN_S:
            warned = True
            _logger.warning(
                "claude-native: %s not accepted after %.0fs (the draft is "
                "still in the input box); retrying for up to %.0fs",
                what,
                _SUBMIT_SLOW_ACCEPT_WARN_S,
                _SUBMIT_VERIFY_TIMEOUT_S,
            )
        if now - last_enter >= retry_interval:
            _raise_if_user_prompt_pending(bridge_dir, pane)
            _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
            retries += 1
            delivery_diagnostics.record_details(retries=retries)
            last_enter = now
            retry_interval = min(retry_interval * 2, _SUBMIT_RETRY_MAX_INTERVAL_S)
    delivery_diagnostics.record_verification(
        draft_still_present=_draft_in_input_box(pane, needle, tail_needle=tail_needle),
        pane=pane,
        needle=needle,
        prompt_glyph=_CLAUDE_PROMPT_GLYPH,
        start=start,
        retries=retries,
        polls=polls,
    )
    if not pane.strip():
        raise RuntimeError(
            f"Claude Code {what} delivery could not be confirmed within "
            f"{_SUBMIT_VERIFY_TIMEOUT_S}s because terminal capture is unavailable. "
            "Inspect the terminal before retrying; the message may already have been delivered."
        )
    return False


def _fresh_matching_hook_block(
    bridge_dir: Path, boundary: SubmitBoundary, submitted_text: str
) -> bool:
    """A matching refusal prevents retries; it never establishes input ownership."""
    if read_claude_session_id(bridge_dir) != boundary.native_session_id:
        return False
    path = read_transcript_path(bridge_dir)
    try:
        if path is None or path.resolve() != boundary.path:
            return False
    except (OSError, ValueError, RuntimeError):
        return False
    return has_matching_hook_refusal(
        boundary, submitted_text, normalize_prompt=_unwrap_pasted_content_markers
    )


def _count_unknown_command_rejections(pane: str, needle: str) -> int:
    """
    Count rejections of one command name in a captured pane.

    Claude Code's TUI reflows the rejection at the pane width — on a
    narrow pane "Unknown command:" and the ``/<name>`` land on separate
    lines (a long name can even hard-wrap mid-word) — so the match must
    ignore line structure and whitespace entirely: composer rows (any line
    carrying the prompt glyph — the live draft and transcript echoes of
    submitted messages both render behind it) are dropped so a user
    message merely *containing* the rejection words cannot count, then the
    rest is collapsed to a whitespace-free string and searched for the
    equally collapsed needle.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :param needle: The exact rejection text, e.g.
        ``"Unknown command: /my-cmd"``.
    :returns: Number of rejections for this name currently visible.
    """
    lines = [line for line in pane.splitlines() if _CLAUDE_PROMPT_GLYPH not in line]
    collapsed = "".join("".join(line.split()) for line in lines)
    target = "".join(needle.split())
    if not target:
        return 0
    return collapsed.count(target)


def _unknown_command_rejection_appeared(
    socket_path: str,
    tmux_target: str,
    *,
    needle: str,
    baseline: int,
) -> bool:
    """
    Watch the pane for a fresh "Unknown command" rejection of *needle*.

    Claude Code prints the rejection within about a second of the submit
    when it does not recognize the leading slash command; a recognized
    skill starts its turn and never prints one, so the watch lapses. A
    fresh rejection means the count of rejection lines rose above
    *baseline* — a stale rejection of the same name already in scrollback
    keeps the count at the baseline and does not count. (If new output
    scrolls a stale occurrence off while the fresh one prints, the count
    stays flat and the miss degrades to the pre-watch behavior.)

    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param needle: The exact rejection text to look for, e.g.
        ``"Unknown command: /my-cmd"``.
    :param baseline: Rejection-line count captured before the submit.
    :returns: ``True`` when a fresh rejection appeared within
        :data:`_UNKNOWN_COMMAND_WATCH_TIMEOUT_S`.
    """
    deadline = time.monotonic() + _UNKNOWN_COMMAND_WATCH_TIMEOUT_S
    while time.monotonic() < deadline:
        pane = _capture_pane(socket_path, tmux_target)
        if _count_unknown_command_rejections(pane, needle) > baseline:
            return True
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
    return False


def inject_interrupt(
    bridge_dir: Path,
    *,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> None:
    """
    Send an Escape keystroke into the Claude terminal via tmux send-keys.

    Claude Code's TUI cancels an in-flight response on a single
    ``Escape``. The harness's ``run_turn`` for ``claude-native``
    returns immediately after the tmux paste (the long-running work
    happens inside the ``claude`` binary in the pane, not the
    harness), so the scaffold's interrupt path can't reach it — this
    helper is the analog of :func:`inject_user_message` for the AP
    web stop button / Escape keybind.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :param timeout_s: Seconds to wait for ``tmux.json`` to be
        advertised by the runner, e.g. ``30.0``.
    :returns: None.
    :raises RuntimeError: If the tmux target is not advertised in
        time, or if the ``tmux send-keys`` invocation fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    # No ``-l``: tmux must interpret ``Escape`` as a key name.
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], "Escape")


def inject_run_in_background(
    bridge_dir: Path,
    *,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> None:
    """
    Send Ctrl+B into the Claude terminal so its running tasks move to the background.

    Claude Code binds Ctrl+B to ``task:background`` while a shell command or
    sub-agent runs in the foreground, and ignores it otherwise. Omnigent's
    tmux has no prefix key, so the pane receives a single Ctrl+B, the same
    keystroke a person types in the terminal view.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :param timeout_s: Seconds to wait for ``tmux.json`` to be
        advertised by the runner, e.g. ``1.0``.
    :returns: None.
    :raises RuntimeError: If the tmux target is not advertised in
        time, or if the ``tmux send-keys`` invocation fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    # No ``-l``: tmux must interpret ``C-b`` as the Ctrl+B key, not literal text.
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], "C-b")


def kill_session(
    bridge_dir: Path,
    *,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
    expected_close: bool = False,
) -> None:
    """
    Forcefully terminate the Claude tmux session via ``kill-session``.

    Claude-native sessions run the ``claude`` binary inside a tmux
    session on a per-session socket (see
    :class:`omnigent.inner.terminal.TerminalInstance`). The only way
    a user can end such a session today is to re-attach to the tmux in
    their terminal and exit from inside it. This helper is the analog
    of that manual exit for the Omnigent web UI's "Stop session" affordance:
    it kills the tmux session outright, which terminates ``claude`` and
    everything in the pane.

    Unlike :func:`inject_interrupt` (which sends a single ``Escape`` to
    cancel an in-flight response but leaves the session alive), this is
    a hard stop. Once the pane is gone the wrapper's reconnect loop
    observes the terminal resource disappear and tears the session
    down through its normal end-of-session path, so no transcript items
    are synthesized here.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :param timeout_s: Seconds to wait for ``tmux.json`` to be
        advertised by the runner, e.g. ``30.0``. A short value is
        appropriate for the UI path — a missing ``tmux.json`` means
        there is no live session to kill.
    :param expected_close: ``True`` when Omnigent ends the pane to fail a
        turn itself (a delivery timeout). The runner then reads the exit
        as expected instead of a terminal crash; see
        :func:`pane_closed_by_omnigent`.
    :returns: None.
    :raises RuntimeError: If the tmux target is not advertised in
        time, or if ``tmux kill-session`` fails for an unexpected reason.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    private_dir = Path(info["socket_path"]).parent
    markers = [private_dir / _OMNIGENT_KILL_FILE]
    if expected_close:
        markers.append(private_dir / _EXPECTED_CLOSE_FILE)
    for marker in markers:
        with contextlib.suppress(OSError):
            marker.touch()
    try:
        _run_tmux(
            info["socket_path"],
            "kill-session",
            "-t",
            info["tmux_target"],
            allow_missing_target=True,
        )
    except RuntimeError:
        for marker in markers:
            marker.unlink(missing_ok=True)
        raise


def pane_closed_by_omnigent(private_dir: Path) -> bool:
    """
    Return whether Omnigent itself killed the Claude pane in *private_dir*.

    :param private_dir: The terminal instance's private dir, which holds its
        tmux socket, e.g. ``/tmp/omnigent-terminal-abc/``.
    :returns: ``True`` when :func:`kill_session` was asked for an expected
        close and the kill did not fail.
    """
    return (private_dir / _EXPECTED_CLOSE_FILE).exists()


def pane_killed_by_omnigent(private_dir: Path) -> bool:
    """
    Return whether Omnigent itself killed the Claude pane in *private_dir*.

    :param private_dir: The terminal instance's private dir, which holds its
        tmux socket, e.g. ``/tmp/omnigent-terminal-abc/``.
    :returns: ``True`` when :func:`kill_session` ran for this pane (a stop or a
        reap) and the kill did not fail.
    """
    return (private_dir / _OMNIGENT_KILL_FILE).exists()


@_serialize_bridge_injection
def wait_for_input_ready(
    bridge_dir: Path,
    *,
    ready_timeout_s: float,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> None:
    """
    Block until Claude's input box can take keystrokes, within a hard budget.

    For a caller that reads state off the booted pane before it types, such
    as the statusLine model a switch is judged against: a snapshot taken
    while the TUI is still booting is empty or left over from an earlier run.
    It runs the same reclaim-then-wait step :func:`inject_slash_command`
    does, so a surface the person left over the composer is dismissed rather
    than waited out.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :param ready_timeout_s: Hard cap, in seconds, on the wait, e.g. ``9.0``.
        There is no slow-boot extension, so a terminal that is still booting
        when it lapses fails the wait.
    :param timeout_s: Seconds to wait for ``tmux.json``, e.g. ``1.0``.
    :returns: None.
    :raises RuntimeError: If the tmux target is not advertised in time, if the
        input box does not render within *ready_timeout_s*
        (:class:`ClaudePromptTimeout`), or if a dialog, input mode (shell mode,
        the prompt-history search), sign-in prompt or pending question holds
        the terminal.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _reclaim_and_wait_for_prompt(
        bridge_dir,
        info["socket_path"],
        info["tmux_target"],
        timeout_s=_TMUX_READY_TIMEOUT_S,
        ready_timeout_s=ready_timeout_s,
    )


@_serialize_bridge_injection
def inject_slash_command(
    bridge_dir: Path,
    *,
    command: str,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
    auto_confirm: bool = False,
    confirm_hint: str | None = None,
    ready_timeout_s: float | None = None,
    before_input: Callable[[], None] | None = None,
) -> None:
    """
    Type a Claude Code slash command into the tmux pane and submit it.

    The input surface is reclaimed and the composer waited for before anything
    is typed (see :func:`_reclaim_and_wait_for_prompt`): a booting TUI drops
    keystrokes, and a surface left over the composer would swallow them.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :param command: Single-line slash command including the leading
        ``/``, e.g. ``"/effort high"``.
    :param timeout_s: Seconds to wait for ``tmux.json``, e.g. ``30.0``. Also
        the base budget for the input box to render when *ready_timeout_s* is
        ``None``.
    :param auto_confirm: If ``True``, accept the default option of the TUI
        confirmation dialog the command pops (e.g. ``/effort`` when
        switching invalidates the prompt cache). HACK — the chat UI has no
        way to render the CLI's TUI dialog, so without this the command
        silently stalls. Assumes the default option is "accept" (true today
        for effort + model). Callers that don't trigger confirmations should
        leave this ``False``.
    :param confirm_hint: Text this command's dialog renders, e.g.
        :data:`SWITCH_MODEL_DIALOG_HINT`. Required with *auto_confirm*: the
        dialog is polled for by its own title so a late render (~1.9s on a
        session with cached history) still gets its Enter, and so the Enter
        cannot answer a dialog that is not ours.
    :param ready_timeout_s: Hard cap, in seconds, on waiting for the input box
        to render, e.g. ``9.0``. For a caller answering a request with its own
        deadline: a slow boot then fails the command in time instead of
        outliving the request. ``None`` waits like :func:`inject_user_message`
        — *timeout_s* as the base budget, extended while a live pane is still
        booting.
    :param before_input: Optional guard run after readiness and before typing.
    :raises ValueError: If *command* is empty, does not start with
        ``/``, contains a newline, or *auto_confirm* is set without a
        *confirm_hint*.
    :raises ClaudeTerminalDialog: If shell mode, the prompt-history search or a
        footer-less dialog still covers the input box after the restore, or
        the readiness gate finds a dialog holding it; no keystroke was sent.
        The person clears it from the embedded terminal and retries.
    :raises RuntimeError: If the tmux target is not advertised in
        time, if the input box never renders (:class:`ClaudePromptTimeout`),
        if a ``tmux send-keys`` invocation fails, if the typed
        command verifiably never left the input box (submit swallowed).
    """
    if not command or not command.startswith("/"):
        raise ValueError(f"slash command must start with '/'; got {command!r}")
    if "\n" in command:
        raise ValueError("slash command must be a single line")
    dialog_hint: str | None = None
    if auto_confirm:
        if not confirm_hint:
            raise ValueError("auto_confirm needs the confirm_hint its dialog renders")
        dialog_hint = confirm_hint
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    # Same reclaim-then-wait as inject_user_message: a surface left occupying
    # the composer would swallow the clearing keys and command, and a TUI that
    # has not mounted its input box yet would drop them.
    _reclaim_and_wait_for_prompt(
        bridge_dir,
        socket_path,
        tmux_target,
        timeout_s=timeout_s,
        ready_timeout_s=ready_timeout_s,
    )
    if has_pending_user_prompt(bridge_dir):
        raise ClaudeUserPromptPending(
            "Answer the pending Claude question or permission request before changing settings.",
            nothing_typed=True,
        )
    if before_input is not None:
        before_input()
    # Clear any draft the user is mid-typing; otherwise the command below
    # concatenates with their text and Enter submits
    # ``<their-draft>/effort high`` as a turn. Unlike Escape it does
    # not interrupt an in-flight generation.
    _clear_composer(socket_path, tmux_target, bridge_dir=bridge_dir)
    # ``-l`` pastes ``/`` and spaces literally; trailing Enter submits.
    _run_tmux(socket_path, "send-keys", "-l", "-t", tmux_target, command)
    # Same delivery hazards as inject_user_message: a coalesced or dropped
    # Enter leaves the command drafted while the persisted session value
    # claims it applied. Wait for the command to render, submit, verify it
    # left the box; an unidentifiable draft falls through to a blind submit.
    needle = _submit_needle(command)
    draft_seen = False
    deadline = time.monotonic() + _PASTE_COMMIT_TIMEOUT_S
    while time.monotonic() < deadline:
        pane = _capture_pane(socket_path, tmux_target)
        _raise_if_user_prompt_pending(bridge_dir, pane)
        if _draft_in_input_box(pane, needle):
            draft_seen = True
            break
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
    time.sleep(_PASTE_SETTLE_S)
    if has_pending_user_prompt(bridge_dir):
        raise ClaudeUserPromptPending(
            "Claude is waiting for an explicit answer; settings command not sent."
        )
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
    if draft_seen:
        # Retry only while the command remains drafted and no user decision
        # is pending. A dialog replacing the composer counts as submission.
        if not _verify_submit_accepted(
            socket_path,
            tmux_target,
            needle=needle,
            what="slash command",
            bridge_dir=bridge_dir,
        ):
            raise RuntimeError(
                f"Claude Code did not accept the slash command within "
                f"{_SUBMIT_VERIFY_TIMEOUT_S}s (the command is still in the "
                "input box). The command was not delivered."
            )
    if dialog_hint is not None:
        _confirm_tui_dialog(socket_path, tmux_target, hint=dialog_hint, bridge_dir=bridge_dir)


def _confirm_tui_dialog(
    socket_path: str,
    tmux_target: str,
    *,
    hint: str,
    timeout_s: float = _CONFIRM_DIALOG_TIMEOUT_S,
    bridge_dir: Path | None = None,
) -> bool:
    """
    Accept the TUI confirmation dialog titled *hint*.

    The dialog is polled for rather than slept past: a fixed 0.3s sleep dropped
    the Enter on a warm session, where the dialog takes ~1.9s to render, and
    left it open to swallow the person's next message. Polling for the
    command's own title — not for "a dialog" — is also what keeps the Enter off
    a surface that is not ours, e.g. a ``/model`` picker the person opened by
    hand or a permission prompt that rendered mid-turn.

    On timeout the Enter is still sent, so a dialog whose title drifted in a
    Claude Code release does not sit open forever wedging the pane. It is
    withheld when a question or permission request is pending, or the pane
    shows a :data:`_FOREIGN_DIALOG_HINTS` surface, whose default answer would
    commit something unasked-for.

    The same load that renders the dialog late can also swallow the confirm
    Enter outright (the TUI drops keystrokes mid-repaint), so a matched-hint
    Enter is verified: while the dialog verifiably remains on screen it is
    re-sent, spaced by :data:`_CONFIRM_DIALOG_RETRY_INTERVAL_S`. An empty
    capture is a torn read under that very repaint — it means "unknown", not
    "dialog gone", so it never ends the retry.

    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param hint: Text the dialog renders, e.g.
        :data:`SWITCH_MODEL_DIALOG_HINT`.
    :param timeout_s: Seconds to watch for the dialog, e.g. ``4.0``.
    :param bridge_dir: Bridge whose live permission hooks protect confirmation.
    :returns: ``True`` when the dialog was seen and confirmed, ``False`` when
        the watch timed out.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        pane = _capture_pane(socket_path, tmux_target)
        _raise_if_user_prompt_pending(bridge_dir, pane)
        if hint in pane:
            _confirm_and_verify_dialog_closed(
                socket_path, tmux_target, hint=hint, bridge_dir=bridge_dir
            )
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
    foreign = next((text for text in _FOREIGN_DIALOG_HINTS if text in pane), None)
    if foreign is not None:
        _logger.warning(
            "claude-native: %r never rendered and the pane shows another surface "
            "(%r); withholding the confirm Enter",
            hint,
            foreign,
        )
        return False
    if bridge_dir is not None and has_pending_user_prompt(bridge_dir):
        raise ClaudeUserPromptPending(
            "Claude is waiting for an explicit answer; settings dialog not confirmed."
        )
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
    return False


def _permission_mode_from_pane(pane: str) -> str | None:
    """
    Read Claude Code's current permission mode off a captured pane.

    The footer (``⏵⏵ auto mode on``, ``⏸ plan mode on``, ...) always sits
    below the input box's closing rule, so the scan starts there rather than
    at a fixed offset from the bottom: the footer's height scales with
    concurrent subagents, which a fixed window cannot bound (the same reason
    :func:`_claude_prompt_rendered` anchors on :func:`_is_box_rule`). Anchoring
    also excludes transcript text structurally — a mode name Claude echoed
    while *discussing* modes sits above the box and can't be misread as live.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The ``--permission-mode`` value for the rendered footer,
        e.g. ``"auto"``, or ``None`` when no footer is visible (the
        pane is mid-repaint, or the mode is one with no footer).
    """
    for line in _permission_footer_rows(pane):
        match = _PERMISSION_MODE_ROW_RE.match(line)
        if match is not None:
            return _PERMISSION_MODE_BY_FOOTER[match.group("footer")]
    return None


def _permission_footer_rows(pane: str) -> Iterator[str]:
    """Yield only the rows below Claude's live input box."""
    lines = [line for line in pane.splitlines() if line.strip()]
    rules = _composer_frame_rule_indices(lines)
    # The live input box is drawn from column 0; an indented frame is model text.
    if any(_box_rule_start(lines[idx]) != 0 for idx in rules):
        return
    if len(rules) >= 2:
        opening, closing = rules[-2], rules[-1]
        if closing <= opening + 1 or lines[opening + 1][:1] not in _COMPOSER_MODE_GLYPHS:
            return
    elif len(rules) == 1:
        if _scrolled_draft_rows(lines, rules) is None:
            return
        closing = rules[0]
    else:
        return
    for line in lines[closing + 1 :]:
        if _is_box_rule(line):
            break
        yield line


# Claude Code's spinner row while it retries a request, its error cut to the pane
# width with "…". Transcript text is indented, so it never starts at column 0.
_API_RETRY_ROW_RE = re.compile(
    r"^✻ (?P<error>\S.*?) · Retrying in [^·]+"
    r" · attempt (?P<attempt>\d+)/(?P<max_retries>\d+)\s*$"
)
_API_RETRY_STATUS_RE = re.compile(r"^(?P<status>[1-5]\d\d)\b")


@dataclass(frozen=True)
class ApiRetry:
    """
    Claude Code's visible retry of a failed API request.

    :param status: HTTP status leading the error text, e.g. ``403``, or
        ``None`` when the row shows no status (Claude's generic "API error").
    :param error: The error text as rendered, possibly cut with ``"…"``.
    :param attempt: The attempt the row reports, e.g. ``3``.
    :param max_retries: Claude Code's retry limit, e.g. ``10``.
    """

    status: int | None
    error: str
    attempt: int
    max_retries: int


def _api_retry_from_pane(pane: str) -> ApiRetry | None:
    """
    Read Claude Code's API retry row off a captured pane.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The retry the pane shows, or ``None`` when no request is
        being retried.
    """
    for line in reversed(pane.splitlines()):
        row = _API_RETRY_ROW_RE.match(line)
        if row is None:
            continue
        error = row.group("error")
        status = _API_RETRY_STATUS_RE.match(error)
        return ApiRetry(
            status=int(status.group("status")) if status else None,
            error=error,
            attempt=int(row.group("attempt")),
            max_retries=int(row.group("max_retries")),
        )
    return None


# ── /btw side-chat overlay ─────────────────────────────────────────
# Claude Code's ``/btw`` ("by the way") opens an in-TUI overlay that
# answers a side question without ever persisting it — not to the
# transcript JSONL, the message-deltas file, or any hook. The rendered
# pane is the only place the answer exists, so the forwarder scrapes it
# from there (read-only) to mirror the exchange into the managed web UI.
#
# The overlay draws a ``▔`` top border, the ``/btw <question>`` line(s)
# (4-space indent; prior side turns stack above the current one), a
# blank, the answer (6-space indent), a blank, and a footer pinned to the
# pane's bottom. The answer is rendered atomically once generation
# finishes — it does not stream chunk-by-chunk into the pane.
_BTW_OVERLAY_BORDER_GLYPH = "▔"
# Whitespace is removed from footer hints because terminal wraps can split words.
_BTW_FOOTER_CLOSE_HINT = "Esctoclose"
# The footer opens with a scroll hint for one turn, or a history hint once side
# turns stack: "←/→ to switch" in older Claude Code, "⇧←/→ to browse" in 2.1.283.
_BTW_FOOTER_SHIFT_GLYPH = "⇧"
_BTW_FOOTER_HISTORY_HINTS = ("←/→toswitch", "←/→tobrowse")
# A settled overlay's footer offers copy + fork; while the answer is
# still generating the footer carries neither and a ``✻ Answering…`` line
# shows in the region. Both conditions gate "the exchange is complete".
_BTW_FOOTER_COMPLETE_HINTS = ("ctocopy", "ftofork")
_BTW_ANSWERING_HINT = "Answering"
_BTW_QUESTION_PREFIX = "/btw"
# Read-only capture cannot tell a complete tall answer from one the pane
# clipped (both end in a blank + footer), so an overlay whose border→footer
# span reaches this many rows is flagged possibly-truncated. This
# over-flags long *complete* answers, which is acceptable for the
# best-effort relay (the note points the reader at the terminal).
_BTW_TRUNCATION_MIN_SPAN_ROWS = 12
# Claude Code 2.1.318 caps the answer so the overlay leaves this many pane rows
# for the rest of its screen, but keeps at least 5 answer rows. A short pane
# therefore clips below the span above; an overlay reaching the cap is flagged.
_BTW_PANE_CHROME_ROWS = 5


@dataclass(frozen=True)
class BtwOverlay:
    """
    A completed Claude Code ``/btw`` side-chat exchange scraped from the pane.

    :param question: The ``/btw <question>`` line as typed, e.g.
        ``"/btw is this backward compatible?"``, or ``None`` when the
        question scrolled out of the visible overlay (a long answer).
    :param answer: The visible answer text, dedented and stripped.
    :param truncated: True when the overlay likely clipped a longer
        answer (best-effort heuristic; see
        :data:`_BTW_TRUNCATION_MIN_SPAN_ROWS` and :data:`_BTW_PANE_CHROME_ROWS`).
    """

    question: str | None
    answer: str
    truncated: bool


@dataclass(frozen=True)
class PaneSignals:
    """
    The poll-time signals scraped from a single Claude pane capture.

    Bundled so the forwarder reads the pane ONCE per poll and parses every
    footer-derived signal from that one ``capture-pane`` subprocess, instead
    of spawning a separate capture per signal.

    :param permission_mode: The ``--permission-mode`` footer value, e.g.
        ``"auto"``, or ``None`` when no mode footer is visible.
    :param btw_overlay: A settled ``/btw`` side-chat overlay, or ``None``
        when none is shown / it is still generating.
    :param api_retry: The API request retry Claude Code shows, or ``None``.
    :param decision_dialog: Whether a decision dialog has replaced the input
        box, hiding the mode footer while the mode itself is unchanged.
    """

    permission_mode: str | None = None
    btw_overlay: BtwOverlay | None = None
    api_retry: ApiRetry | None = None
    decision_dialog: bool = False


def _btw_overlay_parts(pane: str) -> tuple[list[str], str] | None:
    """Separate the side-chat body from its whitespace-free navigation footer."""
    lines = pane.splitlines()
    footer_idx = next(
        (
            index
            for index in range(len(lines) - 1, -1, -1)
            if lines[index]
            .lstrip()
            .lstrip(_BTW_FOOTER_SHIFT_GLYPH)
            .lstrip()
            .startswith(("↑/↓", "←/→"))
        ),
        None,
    )
    if footer_idx is None:
        return None
    footer = "".join("".join(lines[footer_idx:]).split()).lstrip(_BTW_FOOTER_SHIFT_GLYPH)
    if not footer.startswith(("↑/↓toscroll", *_BTW_FOOTER_HISTORY_HINTS)) or not footer.endswith(
        _BTW_FOOTER_CLOSE_HINT
    ):
        return None
    border_idx = next(
        (
            index
            for index in range(footer_idx - 1, -1, -1)
            if _BTW_OVERLAY_BORDER_GLYPH in lines[index]
        ),
        None,
    )
    if border_idx is None:
        return None
    return lines[border_idx + 1 : footer_idx], footer


def _btw_overlay_from_pane(pane: str) -> BtwOverlay | None:
    """
    Parse a *completed* ``/btw`` side-chat overlay from a captured pane.

    Returns ``None`` when no overlay is visible, the answer is still
    generating (completion gate unmet), or no answer text is present — so
    a caller only ever relays a settled exchange.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The parsed overlay, or ``None``.
    """
    parts = _btw_overlay_parts(pane)
    if parts is None:
        return None
    region, footer = parts
    if not all(hint in footer for hint in _BTW_FOOTER_COMPLETE_HINTS):
        return None
    # A ``✻ Answering…`` line means the (current) exchange is still in
    # flight even though a completed footer is on screen — bail.
    if any(_BTW_ANSWERING_HINT in line for line in region):
        return None
    # The current turn's question is the LAST ``/btw`` line; earlier side
    # turns stack above it. Its answer is everything after it.
    question_idx = next(
        (
            i
            for i in range(len(region) - 1, -1, -1)
            if region[i].lstrip().startswith(_BTW_QUESTION_PREFIX)
        ),
        None,
    )
    if question_idx is None:
        question = None
        answer_lines = region
    else:
        question = region[question_idx].strip()
        answer_lines = region[question_idx + 1 :]
    answer = _dedent_overlay_lines(answer_lines)
    if not answer:
        return None
    truncated = (
        len(region) + 1 >= _BTW_TRUNCATION_MIN_SPAN_ROWS
        # The border and the footer's first row bracket the region.
        or len(region) + 2 + _BTW_PANE_CHROME_ROWS >= len(pane.splitlines())
    )
    return BtwOverlay(question=question, answer=answer, truncated=truncated)


def _btw_overlay_present(pane: str) -> bool:
    """
    Report whether a ``/btw`` overlay is currently on screen.

    Broader than :func:`_btw_overlay_from_pane` (which only matches a
    *settled* exchange): this also matches a multi-turn overlay and one
    still generating, since dismissing should work in any of those states.
    It is deliberately specific to the ``/btw`` footer so
    :func:`dismiss_btw_overlay` never spends an Escape on a bare composer
    (where Escape would cancel an in-flight turn).

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: True when the ``/btw`` overlay is visible.
    """
    parts = _btw_overlay_parts(pane)
    if parts is None:
        return False
    region, footer = parts
    # The /btw footer offers copy+fork (single, settled), history (multi-turn),
    # or the region shows the answering spinner (still generating). Requiring
    # one of these keeps a model picker / confirm dialog (other "Esc to close"
    # surfaces) from matching.
    if all(hint in footer for hint in _BTW_FOOTER_COMPLETE_HINTS):
        return True
    if any(hint in footer for hint in _BTW_FOOTER_HISTORY_HINTS):
        return True
    return any(_BTW_ANSWERING_HINT in line for line in region)


def _dedent_overlay_lines(overlay_lines: list[str]) -> str:
    """
    Strip the common leading indent from captured overlay lines.

    Mirrors :func:`textwrap.dedent` without the import, preserving the
    answer's relative indentation (nested lists, code) while removing the
    overlay's fixed left margin and any trailing pad from ``capture-pane``.

    :param overlay_lines: Raw pane lines of the answer region.
    :returns: The dedented, stripped text.
    """
    non_blank = [line for line in overlay_lines if line.strip()]
    indent = min((len(line) - len(line.lstrip(" ")) for line in non_blank), default=0)
    return "\n".join(
        line[indent:].rstrip() if line.strip() else "" for line in overlay_lines
    ).strip()


def _read_settled_permission_mode(
    socket_path: str,
    tmux_target: str,
    *,
    previous: str | None = None,
) -> str | None:
    """
    Poll the pane until its permission-mode footer settles.

    A shift+tab repaints the footer asynchronously, so an immediate
    capture can read nothing — or, worse, still read the PREVIOUS mode
    and make the cycler believe the keystroke did nothing. Passing
    *previous* waits for the footer to actually change.

    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param previous: Mode read before the keystroke that prompted this
        read, e.g. ``"plan"``. The pane keeps rendering it until the TUI
        repaints, so a read that returns it is treated as not-yet-settled
        and retried; ``None`` accepts the first mode seen (the initial
        read, where there is nothing to change from).
    :returns: The rendered mode, or ``None`` if none appeared — or the
        footer never moved off *previous* — before
        :data:`_MODE_FOOTER_SETTLE_TIMEOUT_S`, allowing for the paste hint
        on the initial read.
    """
    deadline = time.monotonic() + _MODE_FOOTER_SETTLE_TIMEOUT_S
    can_wait_for_paste = previous is None
    while True:
        pane = _capture_pane(socket_path, tmux_target)
        if auto_mode_billing_notice_visible(pane):
            _acknowledge_auto_mode_billing_notice(socket_path, tmux_target)
            pane = _capture_pane(socket_path, tmux_target)
        mode = _permission_mode_from_pane(pane)
        if mode is not None and mode != previous:
            return mode
        # Wait out the hint once, before the first key. A missing or stale
        # footer after a key still means the switch is unconfirmed.
        if (
            can_wait_for_paste
            and _PASTE_EXPAND_HINT in pane
            and any(line.strip() == _PASTE_EXPAND_HINT for line in _permission_footer_rows(pane))
        ):
            deadline += _PASTE_EXPAND_HINT_DURATION_S
            can_wait_for_paste = False
        if time.monotonic() >= deadline:
            return None
        time.sleep(_MODE_FOOTER_POLL_INTERVAL_S)


@_serialize_bridge_injection
def set_permission_mode(
    bridge_dir: Path,
    *,
    mode: str,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> str:
    """
    Switch the running Claude terminal to *mode* by cycling shift+tab.

    Claude Code has no non-interactive way to set a live session's mode
    (``--permission-mode`` is launch-only, ``/permissions`` is an interactive
    dialog, settings load at startup), so this drives the TUI's shift+tab
    cycle, reading the mode footer after each press. The cycle is walked
    rather than computed: its width varies with which optional modes are
    enabled, so a fixed press count could land on the wrong mode.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :param mode: Target ``--permission-mode`` value, one of
        :data:`CYCLEABLE_PERMISSION_MODES`, e.g. ``"auto"``.
    :param timeout_s: Seconds to wait for ``tmux.json`` to be
        advertised by the runner, e.g. ``30.0``.
    :returns: The mode now rendered in the pane (== *mode*).
    :raises ValueError: If *mode* is not cycle-reachable.
    :raises RuntimeError: If the tmux target is not advertised in time,
        a ``tmux`` invocation fails, the pane never renders a mode
        footer, or the target is not reached within
        :data:`_MODE_CYCLE_MAX_PRESSES` presses (the mode is not in
        this session's cycle).
    """
    if mode not in CYCLEABLE_PERMISSION_MODES:
        raise ValueError(
            f"permission mode {mode!r} cannot be switched on a running session; "
            f"expected one of {sorted(CYCLEABLE_PERMISSION_MODES)}"
        )
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    socket_path, tmux_target = info["socket_path"], info["tmux_target"]
    # The footer only renders once the input box is mounted; without
    # this gate a shift+tab sent mid-boot is dropped and the read below
    # reports a mode the keystroke never reached.
    _wait_for_claude_prompt_ready(socket_path, tmux_target, timeout_s=timeout_s)
    current = _read_settled_permission_mode(socket_path, tmux_target)
    if current is None:
        pane = _capture_pane(socket_path, tmux_target)
        raise RuntimeError(
            "Claude Code did not render a permission-mode footer, so its current "
            f"mode could not be read.{_format_terminal_failure_tail(pane)}"
        )
    seen = [current]
    for _ in range(_MODE_CYCLE_MAX_PRESSES):
        if current == mode:
            return current
        # No ``-l``: tmux must interpret ``BTab`` as the shift+tab key.
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "BTab")
        settled = _read_settled_permission_mode(socket_path, tmux_target, previous=current)
        if settled is None:
            raise RuntimeError(
                "Claude Code's permission-mode footer could not be read after cycling; "
                "the current mode is unknown."
            )
        current = settled
        seen.append(current)
    if current == mode:
        return current
    raise RuntimeError(
        f"Could not switch Claude Code to {mode!r} mode: cycled shift+tab "
        f"{_MODE_CYCLE_MAX_PRESSES} times and only reached {sorted(set(seen))}. "
        "The mode is not available in this session's cycle."
    )


def confirm_dialog_if_open(bridge_dir: Path, *, hint: str) -> bool:
    """
    Accept the *hint* dialog iff it is on screen RIGHT NOW; never blind-Enter.

    Loop-safe building block for watchers that outlive a single injection
    (a mid-turn ``/model`` queues in Claude's composer and pops its confirm
    dialog only when the turn settles — minutes later). Unlike
    :func:`_confirm_tui_dialog` there is no timeout fallback Enter, so
    calling this every few seconds can never type into a surface that is
    not the named dialog.

    :param bridge_dir: Bridge directory path.
    :param hint: Text the dialog renders, e.g.
        :data:`SWITCH_MODEL_DIALOG_HINT`.
    :returns: ``True`` when the dialog was on screen and confirmed.
    """
    try:
        info = _wait_for_tmux_info(bridge_dir, timeout_s=1.0)
    except (RuntimeError, OSError):
        return False
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    try:
        pane = _capture_pane(socket_path, tmux_target)
        if hint not in pane:
            return False
        _confirm_and_verify_dialog_closed(
            socket_path, tmux_target, hint=hint, bridge_dir=bridge_dir
        )
    except (RuntimeError, OSError):
        return False
    return True


def _confirm_and_verify_dialog_closed(
    socket_path: str,
    tmux_target: str,
    *,
    hint: str,
    bridge_dir: Path | None = None,
) -> None:
    """
    Press Enter on the *hint* dialog, re-pressing while it stays on screen.

    A single Enter is enough in the common case, but under a busy repaint the
    TUI can drop it — leaving the dialog parked, the composer gone, and every
    later delivery failing the readiness gate. Each retry fires only while the
    dialog is verifiably still up and no user decision is pending.
    A dialog outliving the budget is left on screen; the persisted
    session value remains the authoritative fallback.

    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param hint: Text the dialog renders, e.g.
        :data:`SWITCH_MODEL_DIALOG_HINT`.
    :param bridge_dir: Bridge whose pending questions protect confirmation retries.
    :returns: None.
    """
    if bridge_dir is not None and has_pending_user_prompt(bridge_dir):
        raise ClaudeUserPromptPending(
            "Claude is waiting for an explicit answer; settings dialog not confirmed."
        )
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
    last_enter = time.monotonic()
    deadline = last_enter + _CONFIRM_DIALOG_ACCEPT_TIMEOUT_S
    while time.monotonic() < deadline:
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
        pane = _capture_pane(socket_path, tmux_target)
        # A torn (empty) capture proves nothing — only a pane that renders
        # WITHOUT the hint shows the dialog actually closed.
        if pane.strip() and hint not in pane:
            return
        _raise_if_user_prompt_pending(bridge_dir, pane)
        if hint in pane and time.monotonic() - last_enter >= _CONFIRM_DIALOG_RETRY_INTERVAL_S:
            _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
            last_enter = time.monotonic()


def display_cost_approval_popup(
    bridge_dir: Path,
    *,
    session_id: str,
    elicitation_id: str,
    message: str,
    policy_name: str | None = None,
    python_executable: str | None = None,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
    config_file: Path | None = None,
) -> None:
    """
    Overlay a cost-budget approval modal on the Claude Code tmux pane.

    Launches :mod:`omnigent.native.native_cost_popup` inside a
    ``tmux display-popup``, so a user working in the native terminal —
    not only the web ``ApprovalCard`` — can approve/decline a cost
    checkpoint. The popup script resolves the **same** elicitation Future
    (via the same resolve endpoint the web card uses), so whichever
    surface answers first wins and the other clears. The popup reads AP
    routing (base URL + auth headers) from *config_file* so no token lands
    on the command line.

    Fire-and-forget by design: ``tmux display-popup`` blocks its tmux
    client until the popup closes, so it is spawned **detached**
    (``Popen``, not awaited) — the caller returns immediately while the
    modal lives on the attached client until the user answers.

    Claude-native resolver for the harness-agnostic
    :func:`omnigent.native.native_cost_popup.launch_cost_popup`: it reads the
    pane's tmux socket/target from this bridge's ``tmux.json`` and points
    the popup at *config_file* for Omnigent routing (base URL + auth
    headers, so no token lands on the command line), then delegates. The
    launcher pops the modal on every attached client and skips silently when
    none is attached (e.g. the Terminal tab is closed) — the web
    ``ApprovalCard`` remains the answer surface.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``. Supplies the tmux target
        (``tmux.json``); the AP-routing config comes from *config_file*.
    :param session_id: Omnigent session id that owns the elicitation, e.g.
        ``"conv_abc123"``. Used in the resolve URL the popup POSTs to.
    :param elicitation_id: Outstanding elicitation correlation id, e.g.
        ``"elicit_deadbeef"``.
    :param message: Approval reason shown in the popup, e.g.
        ``"Session cost $0.12 crossed the $0.10 checkpoint. Continue?"``.
    :param policy_name: Name of the deciding policy, rendered as the
        modal header. ``None`` falls back to a generic header.
    :param python_executable: Python used to run the popup module;
        ``None`` uses :data:`sys.executable` (the runner's interpreter,
        valid on the host the tmux server runs on).
    :param timeout_s: Seconds to wait for ``tmux.json`` to be advertised,
        e.g. ``30.0``.
    :param config_file: AP-routing config the popup reads (base URL + auth
        headers). ``None`` falls back to this bridge's ``permission_hook.json``
        — but that carries the one-shot launch token, which dies with the ~1h
        Databricks OAuth lifetime, so callers should pass a freshly-minted
        snapshot to keep a late-firing verdict POST from 401-ing.
    :returns: None.
    :raises RuntimeError: If the tmux target is not advertised within
        *timeout_s* (the pane isn't up yet); the caller treats this as a
        best-effort miss and the web card remains answerable.
    """
    from omnigent.native.native_cost_popup import launch_cost_popup

    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    launch_cost_popup(
        info["socket_path"],
        info["tmux_target"],
        config_file if config_file is not None else bridge_dir / _PERMISSION_HOOK_FILE,
        session_id=session_id,
        elicitation_id=elicitation_id,
        message=message,
        policy_name=policy_name,
        python_executable=python_executable,
    )


class ClaudeBridgeNotReady(RuntimeError):
    """The MCP control endpoint has not published its connection details yet."""


def post_tools_changed(
    bridge_dir: Path,
    *,
    timeout_s: float = TOOLS_CHANGED_READY_TIMEOUT_S,
    cancelled: threading.Event | None = None,
) -> None:
    """
    Notify Claude Code that the MCP tool list changed.

    Standard MCP ``notifications/tools/list_changed`` — the bridge's
    control endpoint (a Unix domain socket, or loopback HTTP under the
    bind-host override) trampolines the POST into the MCP stdio writer.
    Unrelated to Claude's experimental Channels.

    :param bridge_dir: Bridge directory path.
    :param timeout_s: Seconds to wait for the bridge control endpoint
        to publish itself, e.g. ``30.0``; ``0`` probes once without waiting.
    :param cancelled: Stops waiting when the notifying task is cancelled.
    :returns: None.
    :raises RuntimeError: If the bridge server is not ready, cannot
        be reached, or rejects the notification.
    """
    try:
        server = _wait_for_server_info(bridge_dir, timeout_s=timeout_s, cancelled=cancelled)
    except OSError as exc:
        # Reading the advertisement can fail for reasons other than the file
        # being absent — fd exhaustion is the one seen in the wild. Callers
        # treat this notification as best-effort and only expect RuntimeError.
        raise RuntimeError(f"failed to read the Claude native bridge server info: {exc}") from exc
    token = server.get("token")
    if not isinstance(token, str):
        raise RuntimeError("Claude native bridge server file is missing token")
    try:
        connection = _control_connection(server)
        try:
            connection.request(
                "POST",
                "/tools-changed",
                body=b"{}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
            )
            status = connection.getresponse().status
        finally:
            connection.close()
    except (OSError, HTTPException) as exc:
        raise RuntimeError(f"failed to notify Claude tool list change: {exc}") from exc
    if status >= 400:
        raise RuntimeError(f"tools-changed POST failed with HTTP {status}")


def _control_connection(server: _JsonObject) -> HTTPConnection:
    """
    Open the client side of the control endpoint *server* advertises.

    :param server: Parsed ``server.json``: a ``socket`` path, or under the
        bind-host override a ``url`` such as ``"http://127.0.0.1:28700"``.
    :returns: An unconnected connection; ``request`` connects it.
    :raises RuntimeError: If the advertisement names neither endpoint.
    """
    socket_path = server.get("socket")
    if isinstance(socket_path, str):
        return _UnixHTTPConnection(socket_path, timeout=_TOOLS_CHANGED_POST_TIMEOUT_S)
    url = server.get("url")
    if not isinstance(url, str):
        raise RuntimeError("Claude native bridge server file is missing socket/url")
    return HTTPConnection(urllib.parse.urlsplit(url).netloc, timeout=_TOOLS_CHANGED_POST_TIMEOUT_S)


class _UnixHTTPConnection(HTTPConnection):
    """
    :class:`HTTPConnection` over a Unix domain socket instead of TCP.

    :param socket_path: Path of the listening socket.
    :param timeout: Connect and read timeout in seconds.
    """

    def __init__(self, socket_path: str, *, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        """Connect to the socket path instead of resolving a TCP host."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def _run_tmux(socket_path: str, *args: str, allow_missing_target: bool = False) -> None:
    """
    Invoke ``tmux -S <socket_path> <args...>`` and raise on failure.

    A ``send-keys`` first leaves any pane mode (``copy-mode -q``, tmux
    3.1a+), so keys reach the application instead of the copy mode a
    scrolled-back pane is in. Both run in one tmux invocation, so the pane
    cannot enter a mode between the exit and the send.

    :param socket_path: Absolute path to the tmux socket the terminal
        was launched on, e.g. ``"/tmp/.../tmux.sock"``.
    :param args: Arguments after ``tmux -S <socket_path>``, e.g.
        ``("send-keys", "-l", "-t", "claude:0.0", "hello")``.
    :param allow_missing_target: Treat a confirmed missing tmux server or
        target as success.
    :returns: None.
    :raises RuntimeError: If the subprocess exits non-zero or times
        out.
    """
    import subprocess

    _check_injection_cancelled()
    operation = args[0] if args else ""
    if operation == "send-keys" and "-t" in args:
        target = args[args.index("-t") + 1]
        args = ("copy-mode", "-q", "-t", target, ";", *args)
    cmd = ["tmux", "-S", socket_path, *args]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        delivery_diagnostics.record_tmux_failure(operation, timeout_s=_TMUX_SEND_TIMEOUT_S)
        raise RuntimeError(f"tmux command timed out after {_TMUX_SEND_TIMEOUT_S}s") from exc
    except OSError as exc:
        delivery_diagnostics.record_tmux_failure(operation, os_errno=exc.errno)
        raise
    if proc.returncode != 0:
        delivery_diagnostics.record_tmux_failure(operation, returncode=proc.returncode)
        detail = proc.stderr.strip() or proc.stdout.strip() or "<no output>"
        if allow_missing_target:
            from omnigent.inner.terminal import _tmux_reports_target_gone

            if _tmux_reports_target_gone(detail):
                return
        raise RuntimeError(f"tmux command failed (rc={proc.returncode}): {detail}")


@contextlib.contextmanager
def _usable_composer_height(socket_path: str, tmux_target: str) -> Iterator[bool]:
    """Give a short pane room to render its complete input box during delivery.

    Yield whether the pane grew; callers wait for the redraw before typing.
    Restore automatic sizing so a browser resize during delivery takes effect.
    """
    import subprocess

    _check_injection_cancelled()
    try:
        proc = subprocess.run(
            [
                "tmux",
                "-S",
                socket_path,
                "display-message",
                "-p",
                "-t",
                tmux_target,
                "#{window_width} #{window_height} #{window-size}",
                ";",
                "show-options",
                "-w",
                "-v",
                "-t",
                tmux_target,
                "window-size",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
        lines = proc.stdout.splitlines()
        width, height, policy = lines[0].split()
        needs_resize = proc.returncode == 0 and int(width) > 0 and 0 < int(height) < 24
    except (subprocess.SubprocessError, OSError, ValueError, IndexError):
        yield False
        return
    if not needs_resize or policy not in {"manual", "latest", "largest", "smallest"}:
        yield False
        return

    restore_policy = (
        ("set-option", "-w", "-t", tmux_target, "window-size", policy)
        if len(lines) > 1
        else ("set-option", "-wu", "-t", tmux_target, "window-size")
    )
    try:
        _run_tmux(socket_path, "resize-window", "-t", tmux_target, "-y", "24")
        yield True
    finally:
        # A cancelled delivery still releases its temporary sizing override.
        token = _INJECTION_CANCEL_EVENT.set(None)
        try:
            # Restore dimensions for detached windows, then let attached clients resize.
            _run_tmux(
                socket_path,
                "resize-window",
                "-t",
                tmux_target,
                "-x",
                width,
                "-y",
                height,
                ";",
                *restore_policy,
                allow_missing_target=True,
            )
        except (OSError, RuntimeError):
            _logger.warning("claude-native: could not restore terminal size", exc_info=True)
        finally:
            _INJECTION_CANCEL_EVENT.reset(token)


def _capture_pane(socket_path: str, tmux_target: str, *, join_wrapped: bool = False) -> str:
    """
    Capture the current visible contents of a tmux pane.

    Unlike :func:`_run_tmux`, this returns stdout instead of raising on
    output, and never raises — a transient capture failure during boot
    should be treated as "not ready yet" by the caller, not an error.

    :param socket_path: Absolute path to the tmux socket, e.g.
        ``"/tmp/.../tmux.sock"``.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param join_wrapped: Join rows the pane wrapped at its width back into one
        line (``capture-pane -J``), so an address wider than the pane reads
        back whole.
    :returns: The pane's visible text, or ``""`` if capture failed.
    """
    import subprocess

    _check_injection_cancelled()
    args = ["tmux", "-S", socket_path, "capture-pane", "-t", tmux_target, "-p"]
    if join_wrapped:
        args.append("-J")
    try:
        proc = subprocess.run(
            args,
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


class _ClaudePaneState(NamedTuple):
    """A liveness answer for the Claude pane, with the exit status when dead."""

    alive: bool | None
    # ``True`` only when tmux affirmed ``#{pane_dead}``. A rejected query
    # also ends the wait, but it is not evidence the process exited, so it
    # must not be reported as one.
    exited: bool = False
    exit_status: str | None = None


def _claude_pane_state(socket_path: str, tmux_target: str) -> _ClaudePaneState:
    """
    Report whether the Claude pane's process is still running.

    ``keep_alive_after_exit`` retains dead panes, so read ``#{pane_dead}``
    rather than pane existence, and ``#{pane_dead_status}`` beside it so a
    dead pane's exit code comes from the same answer — a second probe at
    failure time can race the session's teardown and come back empty.

    Targets are pane IDs (``%123``) or managed single-pane sessions (``main``).
    Indexed targets are unsupported: tmux may resolve a removed pane's index
    to a surviving pane. The missing marker identifies unresolved pane IDs.

    :param socket_path: Absolute path to the tmux socket, e.g.
        ``"/tmp/.../tmux.sock"``.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :returns: A :class:`_ClaudePaneState` whose ``alive`` is ``True`` when
        tmux affirms the process is running, ``False`` when tmux affirms it
        exited or rejects the query, and ``None`` when the probe went
        unanswered or answered without a usable flag — a busy tmux server
        must not prematurely end the slow-boot wait. ``exited`` is set only
        for an affirmed ``#{pane_dead}``, with ``exit_status`` carrying the
        pane's wait-status when tmux reported one.
    """
    import subprocess

    _check_injection_cancelled()
    try:
        proc = subprocess.run(
            [
                "tmux",
                "-S",
                socket_path,
                "display-message",
                "-p",
                "-t",
                tmux_target,
                "#{?pane_id,#{pane_dead} #{pane_dead_status},missing}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.SubprocessError, OSError):
        return _ClaudePaneState(None)
    if proc.returncode != 0:
        # The target or the server is gone. That ends the wait, but tmux has
        # told us nothing about how the process finished.
        return _ClaudePaneState(False)
    fields = proc.stdout.split()
    if fields == ["missing"]:
        return _ClaudePaneState(False)
    if not fields:
        # tmux answered without saying anything about the pane.
        return _ClaudePaneState(None)
    if fields[0] == "0":
        return _ClaudePaneState(True)
    if fields[0] == "1":
        return _ClaudePaneState(
            False, exited=True, exit_status=fields[1] if len(fields) > 1 else None
        )
    return _ClaudePaneState(None)


def _request_claude_repaint(
    socket_path: str, tmux_target: str, bridge_dir: Path | None = None
) -> int:
    """
    Ask Claude Code to redraw its whole screen.

    Another process writing to the terminal Claude Code renders on (say, a
    launcher's background thread logging to the stderr they share) overwrites
    rows Claude Code's differential renderer believes are unchanged, so it
    never redraws them. Text over the input box's frame hides a live composer
    from :func:`_composer_row`, and the readiness wait would reap a healthy
    pane. ``SIGCONT`` runs Claude Code's resume handler, which drops its
    cached frame and repaints everything, as after ``fg``. A running process
    without a handler ignores it, so running processes under the pane get it:
    a launcher may run Claude Code as its child. Suspended processes stay paused.

    A launcher may also run Claude Code outside that tree: a fast launch
    pumps the pane to a pre-started worker's terminal. Claude Code's session
    registry still names its process, so that process gets the signal too.

    Targets follow :func:`_claude_pane_state`: a pane ID or a managed
    single-pane session, never a window/pane index that tmux can reinterpret.

    :param socket_path: Absolute path to the tmux socket, e.g.
        ``"/tmp/.../tmux.sock"``.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param bridge_dir: Bridge directory whose Claude session the registry
        is searched for, or ``None`` to signal only the pane's tree.
    :returns: How many processes were signalled; ``0`` when the pane's
        process could not be found.
    """
    import signal
    import subprocess

    import psutil

    from omnigent.harnesses.claude_native.status_file import session_pids

    if IS_WINDOWS:
        return 0
    _check_injection_cancelled()
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, "display-message", "-p", "-t", tmux_target, "#{pane_pid}"],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.SubprocessError, OSError):
        return 0
    fields = proc.stdout.split() if proc.returncode == 0 else []
    if not fields or not fields[0].isdigit():
        return 0
    try:
        root = psutil.Process(int(fields[0]))
        tree = [root, *root.children(recursive=True)]
    except psutil.Error:
        return 0
    claude_session_id = read_claude_session_id(bridge_dir) if bridge_dir is not None else None
    if claude_session_id is not None:
        in_tree = {process.pid for process in tree}
        for pid in session_pids(claude_session_id):
            if pid not in in_tree:
                with contextlib.suppress(psutil.Error):
                    tree.append(psutil.Process(pid))
    signalled = 0
    for process in tree:
        with contextlib.suppress(psutil.Error):
            # SIGCONT must not resume a tool the person deliberately suspended.
            if process.status() in {psutil.STATUS_STOPPED, psutil.STATUS_TRACING_STOP}:
                continue
            process.send_signal(signal.SIGCONT)
            signalled += 1
    return signalled


def claude_pane_ready(bridge_dir: Path) -> bool:
    """
    Report whether the Claude pane is showing a usable input box right now.

    "Usable" means the TUI is back at a mounted chat input with no ``/model``
    picker, confirmation dialog or other surface on top of it — the state an
    injection needs to land, and the settle signal after a model switch.

    It is also the claude-native answer to "has the blocked prompt cleared?"
    for first-message routing: a blocked ``UserPromptSubmit`` starts no turn
    and persists nothing, so there is no turn id to wait out, and a mounted
    input box with nothing on top of it is what says the replay may land.

    Never raises: an unadvertised pane or a torn capture is "not ready yet".

    :param bridge_dir: Bridge directory path.
    :returns: ``True`` when the pane renders the chat input box.
    """
    payload = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(payload, dict):
        return False
    socket_path = payload.get("socket_path")
    tmux_target = payload.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(tmux_target, str):
        return False
    pane = _capture_pane(socket_path, tmux_target)
    if _MODEL_PICKER_OPEN_HINT in pane:
        return False
    if any(text in pane for text in _CONFIRM_DIALOG_HINTS):
        return False
    return _claude_prompt_rendered(pane)


def claude_pane_text_ready(pane: str) -> bool:
    """Recognize input readiness for logging without capturing another pane."""
    if _MODEL_PICKER_OPEN_HINT in pane:
        return False
    if any(text in pane for text in _CONFIRM_DIALOG_HINTS):
        return False
    return _claude_prompt_rendered(pane)


def claude_pane_input_box_shown(pane: str) -> bool:
    """
    Return whether Claude's input box is on screen in any input mode.

    Broader than :func:`claude_pane_text_ready`: ``!`` shell mode and the
    ctrl+r prompt-history search also count, since the person is typing
    there rather than being held up by a dialog. Dialogs are told apart by the
    missing input box frame, not their titles, which a draft or reply may quote.

    :param pane: Captured pane text, e.g. the watcher's last capture.
    :returns: ``False`` when a dialog or picker replaces the input box.
    """
    return (
        not _detailed_transcript_view_shown(pane)
        and not _dialog_controls_below_composer(pane)
        and (_composer_box(pane) is not None or _history_search_overlay_shown(pane))
    )


def native_input_ready(session_id: str, instance: TerminalInstance) -> bool:
    """Provider ``input_ready_probe``: Claude's composer is on screen.

    :param session_id: Omnigent conversation id (unused; the pane is enough).
    :param instance: The live Claude terminal.
    :returns: Whether the watcher's last captured pane shows the prompt.
    """
    del session_id
    # The watcher already captured this live pane; no extra tmux query.
    return claude_pane_text_ready(instance.last_pane_text() or "")


def _decision_dialog_region(pane: str) -> str:
    """Return the rows a bottom-docked decision dialog occupies."""
    lines = [line for line in pane.splitlines() if line.strip()]
    rules = [i for i, line in enumerate(lines) if _is_box_rule(line)]
    return "\n".join(lines[rules[-2] + 1 :] if len(rules) >= 2 else lines)


def _user_prompt_visible(pane: str) -> bool:
    """Recognize a native decision dialog, excluding text above a mounted composer."""
    if not pane.strip():
        return False
    if _composer_row(pane) is not None or _scrolled_box_rows(pane):
        return _dialog_controls_below_composer(pane)
    lines = [line for line in pane.splitlines() if line.strip()]
    rules = [i for i, line in enumerate(lines) if _is_box_rule(line)]
    region = _decision_dialog_region(pane)
    # Narrow panes can wrap inside the decision footer's words.
    footer = "".join(region.split())
    # A short pane can clip the plan decision's footer entirely.
    plan_region = "\n".join(lines[rules[-1] + 1 :]) if rules else ""
    plan_exit = re.search(
        r"(?m)^[ \t]*Exit plan mode\?[ \t]*\n"
        r"[ \t]*Claude wants to exit plan mode[ \t]*\n"
        r"[ \t]*(?:❯[ \t]*)?1\.[ \t]+Yes\b[\s\S]*?"
        r"^[ \t]*(?:❯[ \t]*)?2\.[ \t]+No[ \t]*$",
        plan_region,
    )
    return (
        _auto_mode_billing_prompt_matches(pane, _AUTO_MODE_BILLING_CONSENT)
        or (plan_exit is not None and "❯" in plan_exit.group())
        or "Do you want to " in region
        or "Yes, and don't ask again" in region
        or (
            any(hint in footer for hint in ("Entertoselect", "Entertosubmit"))
            and "Esctocancel" in footer
        )
    )


def _has_approval_wait(bridge_dir: Path) -> bool:
    session_id = read_active_session_id(bridge_dir)
    return session_id is not None and approval_wait_is_fresh(session_id, bridge_dir=bridge_dir)


def _raise_if_user_prompt_pending(
    bridge_dir: Path | None,
    pane: str,
    *,
    message: str = "Claude is waiting for an explicit answer; input not sent.",
    nothing_typed: bool = False,
) -> None:
    """
    Protect live hook waits even when a captured pane is torn or stale.

    :param nothing_typed: Whether no keystroke has reached the pane yet (see
        :class:`ClaudeUserPromptPending`).
    """
    if _auto_mode_billing_prompt_matches(pane, _AUTO_MODE_BILLING_CONSENT):
        delivery_diagnostics.record_pending_prompt("billing_consent")
        raise ClaudeUserPromptPending(
            "Claude Code is waiting for your auto-mode classifier billing choice. "
            "The message was not delivered. Open the terminal, answer the prompt, "
            "then resend your message.",
            nothing_typed=nothing_typed,
        )
    if bridge_dir is not None and _has_approval_wait(bridge_dir):
        delivery_diagnostics.record_pending_prompt("hook_wait")
        raise ClaudeUserPromptPending(message, nothing_typed=nothing_typed)
    if _user_prompt_visible(pane):
        delivery_diagnostics.record_pending_prompt("visible_prompt")
        raise ClaudeUserPromptPending(message, nothing_typed=nothing_typed)


def has_pending_user_prompt(bridge_dir: Path) -> bool:
    """Check live hook waits and terminal-side fallback prompts without sending input.

    :param bridge_dir: The session's native bridge directory.
    :returns: Whether a question or permission request needs an explicit answer.
    """
    if _has_approval_wait(bridge_dir):
        delivery_diagnostics.record_pending_prompt("hook_wait")
        return True
    info = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(info, dict):
        return False
    socket_path, target = info.get("socket_path"), info.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(target, str):
        return False
    pending = _user_prompt_visible(_capture_pane(socket_path, target))
    if pending:
        delivery_diagnostics.record_pending_prompt("visible_prompt")
    return pending


def input_box_reads_clear(bridge_dir: Path, *, repaint: bool = False) -> bool:
    """
    Report whether Claude Code's input box reads clear, without sending input.

    A delivery refused with :class:`ClaudeComposerNotCleared` can go once this
    holds (:func:`_composer_reads_clear`). Output another process printed over
    the box keeps it unreadable until Claude Code repaints, so *repaint* asks
    for one (:func:`_request_claude_repaint`) when it does not read clear; a
    later call sees the result.

    :param bridge_dir: The session's native bridge directory.
    :param repaint: Whether to ask Claude Code to repaint a box that does not
        read clear.
    :returns: ``True`` when the box reads clear; ``False`` when it does not or
        the pane is not advertised.
    """
    info = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(info, dict):
        return False
    socket_path, target = info.get("socket_path"), info.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(target, str):
        return False
    if _composer_reads_clear(_composer_box(_capture_pane(socket_path, target))):
        return True
    if repaint:
        _request_claude_repaint(socket_path, target, bridge_dir)
    return False


def terminal_dialog_pending(bridge_dir: Path) -> bool:
    """
    Check whether a dialog only the terminal shows still holds Claude Code.

    The dialogs :func:`_terminal_dialog_headline` names (a settings error, an
    exit confirmation, an MCP approval) have no web card; the person answers
    them in the embedded terminal. A launcher's unanswered installation
    confirmation, printed before Claude Code runs, is answered there too.

    :param bridge_dir: The session's native bridge directory.
    :returns: ``True`` while such a dialog is on screen; ``False`` once it
        closed, or when the pane cannot be read.
    """
    info = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(info, dict):
        return False
    socket_path, target = info.get("socket_path"), info.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(target, str):
        return False
    pane = _capture_pane(socket_path, target)
    return _terminal_dialog_headline(pane) is not None or launcher_install_prompt(pane)


# Claude Code echoes a ``/model`` command, then prints this acknowledgement
# under it ("Set model to Opus 5.5 and saved as your default for new sessions").
_MODEL_SWITCH_ACKNOWLEDGEMENT = "Set model to "


def model_switch_acknowledged(bridge_dir: Path, *, command: str) -> bool:
    """
    Check whether Claude Code acknowledged a ``/model`` command on the pane.

    A second confirmation source next to the statusLine snapshot: the
    acknowledgement Claude Code prints under the echoed command says the
    switch took effect even when the snapshot spells the model differently
    or has not been rewritten yet.

    :param bridge_dir: The session's native bridge directory.
    :param command: The injected command, e.g. ``"/model opus[1m]"``.
    :returns: ``True`` when the acknowledgement follows the command's last
        echo on the pane; ``False`` when it does not, the echo is not on
        screen, or the pane cannot be read.
    """
    info = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(info, dict):
        return False
    socket_path, target = info.get("socket_path"), info.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(target, str):
        return False
    lines = _capture_pane(socket_path, target).splitlines()
    echoes = [index for index, line in enumerate(lines) if command in line]
    if not echoes:
        return False
    return any(_MODEL_SWITCH_ACKNOWLEDGEMENT in line for line in lines[echoes[-1] + 1 :])


def auto_mode_billing_notice_visible(pane: str) -> bool:
    """Recognize the exact informational notice below the live pane's last rule."""
    return _auto_mode_billing_prompt_matches(pane, _AUTO_MODE_BILLING_NOTICE)


def _auto_mode_billing_prompt_matches(pane: str, pattern: re.Pattern[str]) -> bool:
    """Match only the live billing prompt, excluding transcript and composer text."""
    if _composer_row(pane) is not None:
        return False
    lines = pane.splitlines()
    rules = [index for index, line in enumerate(lines) if _is_box_rule(line)]
    if not rules:
        return False
    # Ignore transcript text above the dialog; tolerate terminal line wrapping,
    # including wraps within the gateway hostname and documentation URL.
    body = "".join("".join(lines[rules[-1] + 1 :]).split())
    return pattern.fullmatch(body) is not None


def _acknowledge_auto_mode_billing_notice(socket_path: str, tmux_target: str) -> bool:
    """Confirm the notice on fresh frames before each bounded Enter attempt."""
    deadline = time.monotonic() + _CONFIRM_DIALOG_ACCEPT_TIMEOUT_S
    last_enter: float | None = None
    confirmed = False
    while time.monotonic() < deadline:
        pane = _capture_pane(socket_path, tmux_target)
        if not auto_mode_billing_notice_visible(pane):
            return last_enter is not None
        now = time.monotonic()
        if not confirmed:
            confirmed = True
        elif last_enter is None or now - last_enter >= _CONFIRM_DIALOG_RETRY_INTERVAL_S:
            _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
            _logger.info("claude-native: acknowledged auto-mode classifier-billing notice")
            last_enter = now
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
    return last_enter is not None


def bridge_dir_from_launch_args(args: Sequence[str]) -> Path | None:
    """Read the stable bridge identity from the generated invocation settings path."""
    found: Path | None = None
    for index, arg in enumerate(args):
        if arg == "--settings" and index + 1 < len(args):
            value = args[index + 1]
        elif arg.startswith("--settings="):
            value = arg.partition("=")[2]
        else:
            continue
        path = Path(value)
        if path.is_absolute() and path.name == _INVOCATION_SETTINGS_FILE:
            found = path.parent
    return found


def acknowledge_auto_mode_billing_notice(
    bridge_dir: Path,
    *,
    expected_socket_path: str | None = None,
    expected_tmux_target: str | None = None,
) -> bool:
    """Acknowledge a live notice without waiting for another pane writer's lock.

    Called only by the runner's terminal watcher. A cached frame is insufficient:
    re-read the pane under the same locks used by message and mode injections.
    """
    lock = _bridge_injection_lock(bridge_dir)
    if not lock.acquire(blocking=False):
        return False
    try:
        try:
            with _bridge_injection_file_lock(bridge_dir).acquire(timeout=0):
                info = _read_json_file(bridge_dir / _TMUX_FILE)
                if not isinstance(info, dict):
                    return False
                socket_path, target = info.get("socket_path"), info.get("tmux_target")
                if not isinstance(socket_path, str) or not isinstance(target, str):
                    return False
                if expected_socket_path is not None and socket_path != expected_socket_path:
                    return False
                if expected_tmux_target is not None and target != expected_tmux_target:
                    return False
                if _has_approval_wait(bridge_dir):
                    return False
                return _acknowledge_auto_mode_billing_notice(socket_path, target)
        except FileLockTimeout:
            return False
    finally:
        lock.release()


def _restore_occupied_input(
    socket_path: str,
    tmux_target: str,
    *,
    bridge_dir: Path | None = None,
    timeout_s: float | None = None,
) -> str | None:
    """
    Dismiss a terminal-opened surface occupying Claude's input box.

    A person can leave the composer taken over from the embedded terminal
    in two shapes, both reported by :func:`_occupying_surface`: an overlay
    drawn where the input box was (the ctrl+r prompt-history search, a
    hand-opened ``/model`` picker, the double-Escape rewind dialog, a
    ``/config`` or ``/resume`` panel, a background task's details panel),
    or the box itself switched to another input mode (``!`` shell mode).
    Keystrokes injected into either
    do not become a chat message: the history search filters on the pasted
    text and its Enter replays an old prompt, the rewind dialog's Enter
    restores a checkpoint, and shell mode runs the message as a bash
    command. Every one of them documents Escape as its way out ("Esc to
    cancel"), which commits nothing and hands the empty input box back, so
    the web-UI message wins the pane. The exception is a shell-mode box
    holding a typed command, which Escape leaves in shell mode: that command
    is cleared from the box instead (see :func:`_shell_mode_draft`), the way
    an unsent chat draft is cleared before a paste. So is a draft that scrolls
    the box's glyph row out of view by outgrowing the pane
    (:func:`_scrolled_draft_rows`) or the box's height cap
    (:func:`_scrolled_box_rows`).

    The detailed transcript view uses Ctrl+O instead of Escape. Toggle it
    once after two matching captures; repeating it could reopen the view.

    Questions and permission prompts are protected by their hook wait markers
    and visible decision controls; they require an explicit answer. So are the
    startup dialogs whose Escape quits Claude Code instead of closing them
    (:func:`_escape_quits_claude`): they are left for the person to answer.

    A launcher's idle-compaction log can overwrite the rendered input box. Redraw
    it once with Ctrl+L before any edit keys can erase its identifying prefix,
    then check the actual composer and pending prompts again.

    Dismissal keys are only sent while the surface is verifiably on screen —
    never blind, because on the bare composer Escape interrupts an
    in-flight turn. A screen with no input box counts only when it
    advertises Escape as its dismissal; before Claude Code draws its input
    box the pane holds launcher output, which is handed back to the caller
    untouched: :func:`inject_user_message` and :func:`inject_slash_command`
    (through :func:`_reclaim_and_wait_for_prompt`) wait on the readiness
    gate (:func:`_wait_for_claude_prompt_ready`) rather than type into it.
    An empty (torn) capture means "unknown" and gets no Escape, and a
    surface seen in a single frame is re-confirmed a poll later before an
    Escape is spent on it — or before it is given up as unclearable — so a
    repaint artifact cannot draw one.
    A swallowed Escape is re-sent while the surface remains, spaced by
    :data:`_OCCUPIED_INPUT_DISMISS_RETRY_INTERVAL_S`. Best-effort: a
    surface that outlives the dismissal window (*timeout_s*,
    :data:`_OCCUPIED_INPUT_DISMISS_TIMEOUT_S` by default) is left on screen
    and returned, so the caller's readiness gate or delivery verification
    fails loud, exactly as it did before this restore existed.

    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param bridge_dir: Bridge whose live permission hooks protect the native prompt.
    :param timeout_s: Seconds to keep dismissing, e.g. ``1.5``. ``None`` uses
        :data:`_OCCUPIED_INPUT_DISMISS_TIMEOUT_S`.
    :returns: ``None`` once the input box is free (or the capture is torn);
        otherwise the :func:`_occupying_surface` description of what is
        still on screen, for the caller to refuse to type into.
    """
    dismiss_timeout_s = _OCCUPIED_INPUT_DISMISS_TIMEOUT_S if timeout_s is None else timeout_s
    deadline = time.monotonic() + dismiss_timeout_s
    last_escape: float | None = None
    confirmed = False
    unclearable_seen = False
    notice_redrawn = False
    transcript_view_seen = False
    transcript_toggled = False
    while True:
        pane = _capture_pane(socket_path, tmux_target)
        _raise_if_user_prompt_pending(
            bridge_dir,
            pane,
            message=(
                "Answer the pending Claude question or permission request "
                "before sending a message."
            ),
            nothing_typed=True,
        )
        if auto_mode_billing_notice_visible(pane):
            _acknowledge_auto_mode_billing_notice(socket_path, tmux_target)
            return None
        surface = _occupying_surface(pane)
        if transcript_toggled and not pane.strip():
            # A torn capture cannot confirm that the toggled view closed.
            surface = _DETAILED_TRANSCRIPT_SURFACE
        delivery_diagnostics.record_restore_observation(pane=pane, surface=surface)
        box = _composer_box(pane)
        if (
            not notice_redrawn
            and box is not None
            and any("[idle-compact]" in row for row in box.rows)
        ):
            _logger.info("claude-native: redrawing an idle-compaction notice over the input box")
            _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-l")
            notice_redrawn = True
            time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
            continue
        if surface is None:
            return None
        now = time.monotonic()
        if now >= deadline:
            _logger.warning(
                "claude-native: input box still occupied (%s) after %.1fs; proceeding",
                surface,
                dismiss_timeout_s,
            )
            return surface
        # Nothing an Escape can clear: launcher output before the input box
        # mounts, a dialog that offers no dismissal, or one Escape would quit.
        unclearable = surface == _OVERLAY_SURFACE and (
            not (_ESCAPE_DISMISS_HINT.search(pane) or _btw_overlay_present(pane))
            or _escape_quits_claude(pane)
        )
        if not confirmed:
            # One sighting is not enough to spend an Escape on: on a bare
            # composer Escape interrupts the running turn, and a single frame
            # can misreport during a repaint. A real surface is still there a
            # poll later; a repaint artifact is not.
            confirmed = True
        elif surface == _DETAILED_TRANSCRIPT_SURFACE:
            if transcript_view_seen and not transcript_toggled:
                _logger.info("claude-native: leaving the detailed transcript view")
                delivery_diagnostics.record_restore_action("transcript_toggle")
                _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-o")
                # Repeating a toggle against a stale capture would reopen the view.
                transcript_toggled = True
        elif unclearable:
            # Give it up only on two consecutive hint-less sightings, so a
            # torn frame mid-redraw of a dismissible surface does not hand a
            # transient back to a caller that will refuse to type into it.
            if unclearable_seen:
                return surface
        elif surface == _SCROLLED_DRAFT_SURFACE:
            # Deleting lines shrinks the box until its glyph row is back on
            # screen; the keys only edit the draft, so they need no spacing.
            _logger.info("claude-native: clearing a draft taller than the terminal")
            delivery_diagnostics.record_restore_action("scrolled_draft_clear")
            _send_composer_clear_keys(socket_path, tmux_target, rows=len(pane.splitlines()))
        elif last_escape is None or now - last_escape >= _OCCUPIED_INPUT_DISMISS_RETRY_INTERVAL_S:
            if surface == _SHELL_MODE_SURFACE and _shell_mode_draft(pane):
                # Escape keeps a typed shell command in shell mode, so the
                # command is cleared instead, as a chat draft is before a paste.
                _logger.info("claude-native: clearing a shell-mode draft from the input box")
                delivery_diagnostics.record_restore_action("shell_clear")
                _send_composer_clear_keys(socket_path, tmux_target, rows=len(pane.splitlines()))
            else:
                _logger.info("claude-native: dismissing %s covering the input box", surface)
                delivery_diagnostics.record_restore_action("escape")
                _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Escape")
            last_escape = now
        unclearable_seen = unclearable
        transcript_view_seen = surface == _DETAILED_TRANSCRIPT_SURFACE
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)


def _escape_quits_claude(pane: str) -> bool:
    """
    Return whether the dialog on screen quits Claude Code on Escape.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: ``True`` for a startup dialog named in
        :data:`_ESCAPE_QUITS_DIALOG_HEADLINES`.
    """
    headline = _terminal_dialog_headline(pane)
    return headline is not None and headline.startswith(_ESCAPE_QUITS_DIALOG_HEADLINES)


def _occupying_surface(pane: str) -> str | None:
    """
    Name what is keeping the chat composer from accepting a message.

    The answer comes from the composer row (:func:`_composer_row`), not
    from footer text a surface happens to print: those strings are
    neither exhaustive nor unambiguous. The ``?`` shortcuts panel lists
    "! for shell mode" verbatim above a perfectly usable composer, and
    the panels ``/config``, ``/resume`` and friends open print nothing an
    allow-list could have known in advance. A missing row means something
    is drawn over the box; a row led by another mode's glyph means the
    box itself is not taking chat input.

    One surface defeats that structural read: since Claude Code 2.1.212
    the ctrl+r prompt-history search rides the framed composer as its
    filter field, so the frame and ``❯`` glyph look exactly like a free
    input box while every keystroke filters history and Enter replays an
    old prompt. Its footer (:func:`_history_search_footer_shown`) is the
    only tell, so that one surface is read from the footer region.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: A short description for the log, e.g. ``"shell mode"``, or
        ``None`` when the chat composer is free — and also when the
        capture is empty, since a torn read says nothing and must not
        draw an Escape.
    """
    if not pane.strip():
        return None
    if _detailed_transcript_view_shown(pane):
        return _DETAILED_TRANSCRIPT_SURFACE
    if _history_search_footer_shown(pane):
        return "the prompt-history search"
    row = _composer_row(pane)
    if row is None:
        box = _composer_box(pane)
        return _SCROLLED_DRAFT_SURFACE if box is not None else _OVERLAY_SURFACE
    if row.strip().startswith(_CLAUDE_PROMPT_GLYPH):
        return None
    return _SHELL_MODE_SURFACE


def _shell_mode_draft(pane: str) -> bool:
    """
    Return whether the input box is in shell mode with a command typed.

    Escape takes an empty shell-mode box back to chat input, but Claude Code
    keeps a box holding a typed command in shell mode, so that one is
    cleared with the same line edits as a chat draft instead.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: ``True`` when the shell-mode composer holds text on any row.
    """
    box = _composer_box(pane)
    if box is None or not box.rows[0].strip().startswith(_SHELL_MODE_GLYPH):
        return False
    return bool(box.rows[0].strip()[len(_SHELL_MODE_GLYPH) :].strip()) or any(
        row.strip() for row in box.rows[1:]
    )


def _composer_row(pane: str) -> str | None:
    """
    Return the row Claude Code's live input box renders, or ``None``.

    The box is the last thing on screen framed by rules
    (:func:`_is_box_rule`), and its row is the one directly under that
    frame's opening rule, led by a composer glyph
    (:data:`_COMPOSER_MODE_GLYPHS`).

    That frame is what tells the composer apart from every look-alike: a
    prompt echoed into scrollback, the ctrl+r search's selected history
    row, the rewind dialog's ``❯ (current)`` and a startup menu's
    ``❯ 2. No (recommended)`` all carry the glyph without a rule directly
    above them. Taking the row under the OPENING rule (rather than under
    the lowest rule) is what keeps the ``?`` shortcuts panel's "! for
    shell mode" row — which sits directly under the box's closing rule —
    from reading as a shell-mode composer. When the pane is too short to
    show the closing rule (a multi-line draft in a sliver-height
    terminal), the lowest rule is the opening one and the row under it is
    the composer.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The row's text, e.g. ``"❯ fix the bug"`` or ``"!"`` in shell
        mode, or ``None`` when no input box is on screen.
    """
    rows = _composer_rows(pane)
    return rows[0] if rows else None


def _composer_rows(pane: str) -> list[str]:
    """
    Return every row inside Claude Code's live input box, or ``[]``.

    The first row is :func:`_composer_row`'s glyph row; the rest are the
    continuation rows down to the box's closing rule. A multi-line draft
    can render below the glyph row — a collapsed paste shows a blank
    ``❯`` with ``[Pasted text #1 +N lines]`` on the next row. Rows below
    the box (the mode footer, a status line, a dialog) are never included:
    when no closing rule follows the glyph row, the box's extent is
    unknown, so only the glyph row is returned. A draft continuing below
    the glyph row of such a clipped box is then not seen, and delivery
    falls back to its unverified submit.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The framed rows, e.g. ``["❯", "[Pasted text #1 +7 lines]"]``.
    """
    non_empty = [line for line in pane.splitlines() if line.strip()]
    rules = _composer_frame_rule_indices(non_empty)
    if not rules:
        return []
    candidates = [rules[-2] + 1] if len(rules) >= 2 else []
    candidates.append(rules[-1] + 1)
    for idx in candidates:
        if idx >= len(non_empty):
            continue
        if non_empty[idx].strip()[:1] in _COMPOSER_MODE_GLYPHS:
            end = next((rule for rule in rules if rule > idx), idx + 1)
            return non_empty[idx:end]
    return []


# A dialog's option row with the selector on it, e.g. "❯ 1. Yes" or "│ ❯ 2. No".
_SELECTED_DIALOG_OPTION_RE = re.compile(r"^[│\s]*❯\s*\d+\.\s")
# Any of a dialog's numbered option rows, selected or not, e.g. "   2. No".
_DIALOG_OPTION_RE = re.compile(r"^[│\s]*(?:❯\s*)?\d+\.\s")
_DECISION_DIALOG_PHRASES = ("Do you want to ", "Yes, and don't ask again")


def _dialog_controls_below_composer(pane: str) -> bool:
    """
    Return whether decision-dialog controls render below the input box.

    The live input box is the bottom surface: only its mode footer, a status line or the
    shortcuts panel follows its closing rule. Claude Code shows a dialog in place of the box,
    so a selected numbered option (or a permission question) below what reads as the box means
    that box was drawn inside the dialog's content, such as a command or file preview, and the
    dialog is what holds the terminal. Rows of the box itself never count, so a draft that
    quotes dialog wording or starts with "1." is not taken for a dialog.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: ``True`` when a selected dialog option, or a permission question followed by a
        numbered option below a closed box, follows the box.
    """
    lines = [line for line in pane.splitlines() if line.strip()]
    rules = _composer_frame_rule_indices(lines)
    if not rules:
        return False
    glyph_row = next(
        (
            idx
            for idx in ([rules[-2] + 1] if len(rules) >= 2 else []) + [rules[-1] + 1]
            if idx < len(lines) and lines[idx].strip()[:1] in _COMPOSER_MODE_GLYPHS
        ),
        None,
    )
    closed = len(rules) >= 2 and (glyph_row is None or glyph_row <= rules[-1])
    # Below a closed box: everything after its closing rule. A clipped box runs to the bottom of
    # the pane, so only rows after its glyph row can be a dialog's, and only its selector shows it.
    # Content can force the clipped reading (two rules, then a glyph row): the selector match is
    # then the only guard, and a draft row never starts with Claude Code's selector glyph and a
    # number, which only a dialog draws.
    tail = lines[rules[-1] + 1 :] if closed else lines[(glyph_row or rules[-1]) + 1 :]
    if any(_SELECTED_DIALOG_OPTION_RE.match(line) for line in tail):
        return True
    if not closed:
        return False
    # A status line or sub-agent row can quote the footer under a live box, so it counts only
    # with a selected option between the dialog's top rule (or the pane top) and the box.
    tail_compact = "".join("".join(tail).split())
    if "Esctocancel" in tail_compact:
        dialog_top = rules[-3] + 1 if len(rules) >= 3 else 0
        above_box = lines[dialog_top : rules[-2]]
        if any(_SELECTED_DIALOG_OPTION_RE.match(line) for line in above_box):
            return True
    # The footer below the box (status line, sub-agent rows, a history-search query) can carry
    # the same words, so the question counts only with a numbered option after it.
    return any(
        any(phrase in line for phrase in _DECISION_DIALOG_PHRASES)
        and any(_DIALOG_OPTION_RE.match(after) for after in tail[index + 1 :])
        for index, line in enumerate(tail)
    )


class _ComposerBox(NamedTuple):
    """Claude Code's live input box as a pane capture showed it."""

    #: The box's rows, e.g. ``["❯ fix the bug", "  in foo.py"]``. Blank rows
    #: are kept, since a draft's empty lines are lines too.
    rows: list[str]
    #: Whether both rules were on screen, so ``rows`` is the whole box rather
    #: than the part of it the pane had room for.
    framed: bool


def _dialog_chrome_outside(lines: list[str], first: int, last: int) -> bool:
    """Return whether a selected option or decision question lies outside ``first``..``last``."""
    return any(
        _SELECTED_DIALOG_OPTION_RE.match(line)
        or any(phrase in line for phrase in _DECISION_DIALOG_PHRASES)
        for idx, line in enumerate(lines)
        if (idx < first or idx > last) and line.strip()
    )


def _composer_frame_rule_indices(lines: list[str]) -> list[int]:
    """Keep frame edges, excluding further-indented rule text in a draft or dialog content.

    The last two rules can be a frame edge and a draft line; the less-indented
    rule identifies the frame in both a complete and a clipped input box. When a
    dialog draws an indented box at its bottom, both last rules can be indented
    rule text, so the pane's least-indented rule takes over only if dialog chrome
    (a selected option or a decision question) sits outside that indented frame.
    """
    starts: dict[int, int] = {}
    for idx, line in enumerate(lines):
        start = _box_rule_start(line)
        if start is not None:
            starts[idx] = start
    rules = list(starts)
    if len(rules) < 2:
        return rules
    frame_indent = min(starts[idx] for idx in rules[-2:])
    frame = [idx for idx in rules if starts[idx] == frame_indent]
    if _dialog_chrome_outside(lines, frame[0], frame[-1]):
        frame_indent = min(starts.values())
    rules = [idx for idx in rules if starts[idx] == frame_indent]
    last_prompt = next((line for line in lines[rules[-1] + 1 :] if line.strip()), "")
    if (
        last_prompt.strip()[:1] in _COMPOSER_MODE_GLYPHS
        and len(last_prompt) - len(last_prompt.lstrip()) == frame_indent
    ):
        # A lower prompt makes the last rule an opening edge. The older frame
        # cannot establish that this clipped draft is complete or empty.
        return [rules[-1]]
    return rules


def _composer_frame_geometry(pane: str) -> dict[str, int]:
    """Describe selected borders without retaining their labels or draft text."""
    lines = pane.splitlines()
    frame_rules = _composer_frame_rule_indices(lines)
    geometry = {"composer_frame_rule_rows": len(frame_rules)}
    if frame_rules:
        geometry["composer_frame_first_rule_row"] = frame_rules[0]
        geometry["composer_frame_last_rule_row"] = frame_rules[-1]
    raw_rules = [
        (row_index, rule_indent)
        for row_index, line in enumerate(lines)
        if (rule_indent := _box_rule_start(line)) is not None
    ]
    for label, (row_index, rule_indent) in zip(
        ("last", "previous"), reversed(raw_rules[-2:]), strict=False
    ):
        geometry[f"composer_{label}_rule_row"] = row_index
        geometry[f"composer_{label}_rule_indent"] = rule_indent
    return geometry


def _composer_box(pane: str) -> _ComposerBox | None:
    """
    Return every visible row of Claude Code's live input box, or ``None``.

    The box is located as in :func:`_composer_row`: its first row is the
    first non-blank one under the opening rule, led by a composer glyph. The
    rows run to the closing rule, or to the bottom of the pane when there is
    none on screen. A draft taller than the pane (:func:`_scrolled_draft_rows`)
    or the box (:func:`_scrolled_box_rows`) is read as well, without its first
    rows.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The box's visible rows and whether both of its rules were on
        screen, or ``None`` when no input box is on screen.
    """
    lines = pane.splitlines()
    rules = _composer_frame_rule_indices(lines)
    if not rules:
        return None
    if len(rules) >= 2:
        first = _first_non_blank(lines, rules[-2] + 1, rules[-1])
        if first < rules[-1] and lines[first].strip()[:1] in _COMPOSER_MODE_GLYPHS:
            return _ComposerBox(lines[first : rules[-1]], framed=True)
        scrolled = _scrolled_box_rows(pane)
        if scrolled is not None:
            return _ComposerBox(scrolled, framed=False)
    first = _first_non_blank(lines, rules[-1] + 1, len(lines))
    if first < len(lines) and lines[first].strip()[:1] in _COMPOSER_MODE_GLYPHS:
        return _ComposerBox(lines[first:], framed=False)
    scrolled = _scrolled_draft_rows(lines, rules)
    return None if scrolled is None else _ComposerBox(scrolled, framed=False)


def _composer_reads_clear(box: _ComposerBox | None) -> bool:
    """
    Return whether one burst of clearing keys is known to empty *box*.

    True when the capture showed the box whole (both rules on screen) with
    nothing after its glyph row but blank rows: the burst empties the glyph
    row, and no hidden line is left for a paste to join.

    :param box: The box :func:`_composer_box` read, or ``None``.
    :returns: ``True`` when the box reads clear.
    """
    return box is not None and box.framed and not any(row.strip() for row in box.rows[1:])


def _first_non_blank(lines: list[str], start: int, end: int) -> int:
    """Return the index of the first non-blank line in ``lines[start:end]``, else *end*."""
    return next((idx for idx in range(start, end) if lines[idx].strip()), end)


def _scrolled_draft_rows(lines: list[str], rules: list[int]) -> list[str] | None:
    """
    Return the visible rows of a draft taller than the pane, or ``None``.

    Claude Code keeps the bottom of its screen in view, so such a draft pushes
    the box's opening rule and glyph row off the top: the pane shows draft rows
    (indented under the glyph) down to the closing rule, then the footer.

    :param lines: Captured pane lines.
    :param rules: Frame rule indices from :func:`_composer_frame_rule_indices`.
    :returns: The draft rows above the closing rule, e.g. ``["  step 9", "  step 10"]``.
    """
    if len(rules) != 1:
        return None
    rows = lines[: rules[0]]
    footer = [line for line in lines[rules[0] + 1 :] if line.strip()]
    if len(footer) > _SCROLLED_DRAFT_MAX_FOOTER_ROWS:
        return None
    text = [row for row in rows if row.strip()]
    if len(text) < 2 or any(not row.startswith("  ") for row in text):
        return None
    # A visible selection glyph may belong to a clipped dialog or history search.
    if any(_CLAUDE_PROMPT_GLYPH in line for line in lines):
        return None
    return rows


def _scrolled_box_rows(pane: str) -> list[str] | None:
    """
    Return the visible rows of a draft taller than the input box, or ``None``.

    Claude Code caps the box's height. A taller draft keeps its end in view,
    scrolls the glyph row out of the box and labels the opening rule with the
    hidden row count (:data:`_SCROLLED_BOX_LABEL_RE`).

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The rows between the box's rules, e.g. ``["  step 9", "  step 10"]``.
    """
    lines = pane.splitlines()
    rules = _composer_frame_rule_indices(lines)
    if len(rules) < 2:
        return None
    label = lines[rules[-2]].strip().strip(_TITLED_RULE_EDGE_GLYPHS).strip()
    rows = lines[rules[-2] + 1 : rules[-1]]
    if _SCROLLED_BOX_LABEL_RE.fullmatch(label) and any(row.strip() for row in rows):
        return rows
    return None


def _clear_composer(socket_path: str, tmux_target: str, *, bridge_dir: Path) -> None:
    """
    Delete the whole draft in Claude Code's input box.

    Ctrl+K deletes to the end of the line and, at the end of a line, the
    line break after it; Ctrl+U does the same towards the start. Two of each
    per row of the box therefore empty a draft from any cursor position,
    while presses beyond the draft do nothing. Clearing only the cursor's
    line would leave the rest of a multi-line draft to be submitted with the
    next message.

    One burst is known to have emptied the box only when the capture showed
    the box whole (both rules on screen) with nothing after its glyph row but
    blank rows. A box with more text, or one the pane cut off (a draft taller
    than the pane, or a sliver-height pane with no room for the closing rule),
    may still hold lines the capture did not show, so it is cleared again,
    up to :data:`_COMPOSER_CLEAR_MAX_ROUNDS` rounds. A box still in that
    state afterwards is refused rather than pasted into: an exhausted budget
    is no evidence the box is empty, and a paste beside leftover text would
    submit the person's draft along with the injected input. An unavailable
    capture is likewise retried without sending clearing keys, then refused
    if no readable box appears within the budget.

    Before refusing, Claude Code is asked to repaint once
    (:func:`_request_claude_repaint`) and the rounds start over. Output
    another process printed over the box, such as a launcher's log line, is
    not part of the draft, so no key deletes it; after the repaint the
    capture shows the real input box. The request names the bridge's Claude
    session, so it also reaches a Claude Code that a launcher runs outside
    the pane's process tree.

    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param bridge_dir: Bridge directory of the Claude session in the pane.
    :raises ClaudeComposerNotCleared: If the rounds ran out before a readable
        capture showed the box whole and down to one row; nothing was pasted.
    :raises RuntimeError: If a ``tmux`` invocation fails.
    """
    # Space returns focus from the footer to the input box. The clear also
    # removes the space when the input box already held focus.
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Space")
    repainted = False
    round_no = 0
    while True:
        pane = _capture_pane(socket_path, tmux_target)
        box = _composer_box(pane)
        # Blank rows after the glyph row hold nothing a paste could join.
        settled = _composer_reads_clear(box)
        if not settled and round_no == _COMPOSER_CLEAR_MAX_ROUNDS:
            if not repainted and _request_claude_repaint(socket_path, tmux_target, bridge_dir):
                repainted, round_no = True, 0
                delivery_diagnostics.record_details(composer_repaint_requested=True)
                time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
                continue
            delivery_diagnostics.record_composer_not_cleared(
                pane=pane,
                rows=None if box is None else box.rows,
                framed=box is not None and box.framed,
                rule_count=sum(1 for line in pane.splitlines() if _is_box_rule(line)),
                frame_reader=_composer_frame_geometry,
            )
            raise ClaudeComposerNotCleared(
                "Claude Code's input box could not be verified clear, so nothing was sent. "
                "Open the terminal, expand it and clear the input box, then retry."
            )
        if box is not None:
            _send_composer_clear_keys(socket_path, tmux_target, rows=len(box.rows))
            if settled:
                return
        round_no += 1
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)


def _send_composer_clear_keys(socket_path: str, tmux_target: str, *, rows: int) -> None:
    """
    Send the Ctrl+K and Ctrl+U presses that empty *rows* rows of a draft.

    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param rows: Draft rows to delete, e.g. ``3``.
    """
    presses = 2 * rows
    keys = _COMPOSER_KILL_TO_LINE_END * presses + _COMPOSER_KILL_TO_LINE_START * presses
    _run_tmux(socket_path, "send-keys", "-l", "-t", tmux_target, keys)


def _claude_prompt_rendered(pane: str) -> bool:
    """
    Return whether Claude Code's chat input is rendered in a pane.

    The input box is located structurally (:func:`_composer_row`) and its
    leading glyph read: only :data:`_CLAUDE_PROMPT_GLYPH` accepts a chat
    message. Nothing else on screen qualifies — not a prompt echoed into
    scrollback, not the ctrl+r search's selected history row, not a
    startup menu's ``❯ 2. No (recommended)``, and not the same box
    switched to ``!`` shell mode, where the message would run as a bash
    command instead of being sent.

    Locating the box by its frame rather than by a fixed tail window is
    what reaches the prompt under a tall running-turn footer: a subagent
    fan-out adds one ``○ Explore …`` row per concurrent subagent, so the
    rows below the box are unbounded, while the opening rule directly
    above it is not.

    Since Claude Code 2.1.212 the ctrl+r history search rides the framed
    composer as its filter field, so the frame and glyph alone would read
    it as ready while a typed message filters history instead of sending;
    its footer (:func:`_history_search_footer_shown`) rules it out.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: ``True`` when the chat input box appears mounted.
    """
    row = _composer_row(pane)
    if row is None or not row.strip().startswith(_CLAUDE_PROMPT_GLYPH):
        return False
    return not _history_search_footer_shown(pane) and not _detailed_transcript_view_shown(pane)


def _detailed_transcript_view_shown(pane: str) -> bool:
    """Match the view's complete footer below its last rule, including wrapped text."""
    lines = pane.splitlines()
    last_rule = max((i for i, line in enumerate(lines) if _is_box_rule(line)), default=None)
    if last_rule is None:
        return False
    footer = "".join("".join(lines[last_rule + 1 :]).split()).lower()
    return footer in _DETAILED_TRANSCRIPT_FOOTERS


def _history_search_footer_shown(pane: str) -> bool:
    """
    Return whether the ctrl+r history search's footer is on screen.

    The footer sits in the region below the input box's closing rule
    (the same anchoring as :func:`_permission_mode_from_pane`), so
    transcript text discussing the search cannot be misread as live.
    Prefix-matched case-insensitively: the chrome's casing has drifted
    across Claude Code releases.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: ``True`` when a footer row names the history search.
    """
    lines = [line for line in pane.splitlines() if line.strip()]
    last_rule = max((i for i, line in enumerate(lines) if _is_box_rule(line)), default=None)
    region = lines[last_rule + 1 :] if last_rule is not None else lines[-_PROMPT_SCAN_TAIL_LINES:]
    # A narrow pane wraps the footer's left cell across rows ("search" /
    # "prompts:"), interleaving the right cell's text, so no single row
    # carries the whole marker. Each row's left-cell fragment is the text
    # before the first multi-space column gap; rejoined in order they
    # spell the footer out again.
    fragments = (re.split(r"\s{2,}", line.strip(), maxsplit=1)[0] for line in region)
    return " ".join(fragments).lower().startswith(_HISTORY_SEARCH_FOOTER_PREFIXES)


def _history_search_overlay_shown(pane: str) -> bool:
    """
    Return whether the ctrl+r history search is drawn in place of the input box.

    Claude Code 2.1.295 draws the search as its own surface: a full-width
    rule, then a ``Search prompts · everywhere`` title row, closed by a
    ``… Enter to use · Esc to cancel …`` footer. The region under the lowest
    column-0 rule (the input box's closing rule while the box is up) must
    open with the title and end with that footer, so neither transcript text
    nor a scrollback row above a dialog drawn without such a rule can match.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: ``True`` when the region under that rule, or the whole pane
        when no such rule is on screen, is framed by the search's title and footer.
    """
    lines = [line for line in pane.splitlines() if line.strip()]
    last_rule = max(
        (i for i, line in enumerate(lines) if _box_rule_start(line) == 0), default=None
    )
    region = lines[last_rule + 1 :] if last_rule is not None else lines
    if not region or not region[0].strip().lower().startswith(_HISTORY_SEARCH_OVERLAY_TITLE):
        return False
    # A narrow pane may wrap the footer, so its last rows are read as one.
    footer = " ".join(" ".join(region[-3:]).split()).lower()
    return _HISTORY_SEARCH_OVERLAY_FOOTER_HINT in footer


def _is_box_rule(line: str) -> bool:
    """
    Return whether a line is a TUI box-drawing horizontal rule.

    :param line: A single pane line, e.g. ``"──────────"``.
    :returns: ``True`` when :func:`_box_rule_start` places a rule on it.
    """
    return _box_rule_start(line) is not None


def _box_rule_start(line: str) -> int | None:
    """
    Return the column a TUI box-drawing horizontal rule starts at, or ``None``.

    Claude Code frames the input box with a row of ``─``
    (:data:`_BOX_RULE_CHARS`), with or without corner glyphs depending on
    the version. Both spellings count: :func:`_composer_row` anchors on
    the rule directly above the composer, so it is the position that
    identifies the box, not the corners.

    A rule may also carry a **label**: Claude Code breaks the box's
    opening rule with the session's title (``"──── my session ─"``). The
    frame still marks the box, so a labelled rule counts as one. Demanding
    every glyph be a rule glyph instead anchors :func:`_composer_row` on
    the *closing* rule, which reports "no input box" with ``❯`` plainly on
    screen and times the turn out with the message undelivered. A label is
    accepted between a leading and a trailing run of
    :data:`_TITLED_RULE_EDGE_GLYPHS` when it is spaced off from both,
    carries no rule glyph itself, and the whole rule is at least
    :data:`_MIN_TITLED_RULE_WIDTH` wide. Those conditions are what keep
    ordinary output from passing as a rule: a pasted ``tree``/table line of
    nested ``│`` glyphs and spaces, and a ``│ cell │`` of any width, must
    stay content, or :func:`_composer_row` collects it as an interior rule
    and misses the real opening rule the same way. Excluding the vertical
    glyphs is what draws that line, since a table cell and a labelled rule
    are otherwise the same shape. The length of the leading run cannot draw
    it: Claude Code right-aligns the label, so that run shrinks to a single
    glyph once the title nears the pane width, and the pane is only as wide
    as the person's browser terminal.

    A title too long for the row leaves no leading run at all: Claude Code
    truncates it with ``…`` and draws the padded label from the first
    column, followed by at most :data:`_OVERFLOWED_LABEL_MAX_TRAIL` glyphs
    (``" my long session title… ─"``). That label's single leading space is
    its padding, so the rule starts at column 0 like the closing rule
    below it, whereas a draft or transcript row is indented further.

    :param line: A single pane line, e.g. ``"──────────"`` or
        ``"──────── my session ─"``.
    :returns: The rule's first column, e.g. ``0``, or ``None`` when the
        line is not a box-drawing rule.
    """
    stripped = line.strip()
    if len(stripped) < 3:
        return None
    start = len(line) - len(line.lstrip())
    if all(ch in _BOX_RULE_CHARS for ch in stripped):
        return start
    lead = len(stripped) - len(stripped.lstrip(_TITLED_RULE_EDGE_GLYPHS))
    trail = len(stripped) - len(stripped.rstrip(_TITLED_RULE_EDGE_GLYPHS))
    if trail < 1 or len(stripped) < _MIN_TITLED_RULE_WIDTH:
        return None
    label = stripped[lead : len(stripped) - trail]
    if lead < 1:
        if start != 1 or trail > _OVERFLOWED_LABEL_MAX_TRAIL:
            return None
        label, start = f" {label}", 0
    # A scrolled box's count and the session title share one rule, split by a run of glyphs.
    padded = label.startswith(" ") and label.endswith(" ")
    if lead >= 1 and padded and _SCROLLED_BOX_LABEL_RE.fullmatch(label.strip()):
        return start
    if any(ch in _BOX_RULE_CHARS for ch in label):
        return None
    if padded and label.strip():
        return start
    return None


def _submit_needle(content: str) -> str:
    r"""
    Derive a short marker string used to spot a draft in the input box.

    Takes the first non-empty line of *content* (after the same
    line-ending normalization the paste payload gets), truncated at the
    first control character and to :data:`_DRAFT_NEEDLE_MAX_CHARS`, so
    it matches what Claude Code renders verbatim on the prompt row.

    :param content: Raw user text, possibly multi-line,
        e.g. ``"fix the bug\nin foo.py"``.
    :returns: The needle, e.g. ``"fix the bug"``. Empty string when no
        usable line exists (whitespace-only content) — callers must
        then skip draft-visibility checks.
    """
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    for line in normalized.split("\n"):
        # Truncate at the first control char (e.g. an interior tab):
        # the TUI renders those differently, so they can't be matched
        # verbatim against the captured pane text.
        for idx, ch in enumerate(line):
            if ord(ch) < 0x20:
                line = line[:idx]
                break
        line = line.strip()
        if line:
            return line[:_DRAFT_NEEDLE_MAX_CHARS]
    return ""


def _submit_tail_needle(content: str) -> str:
    r"""
    Derive a marker for the end of *content*, where a scrolled draft stays in view.

    Claude Code keeps the cursor row of a draft taller than its input box on
    screen, so the first line :func:`_submit_needle` reads can scroll away
    while the last one stays visible.

    :param content: Raw user text, e.g. ``"step 1\n…\nstep 9 then run the tests"``.
    :returns: The last :data:`_DRAFT_NEEDLE_MAX_CHARS` characters of the last
        non-empty line after its final control character, e.g.
        ``"step 9 then run the tests"``; empty when that marker is too short
        to tell the draft from other text in the box.
    """
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    for line in reversed(normalized.split("\n")):
        for idx in range(len(line) - 1, -1, -1):
            if ord(line[idx]) < 0x20:
                line = line[idx + 1 :]
                break
        line = line.strip()
        if line:
            tail = line[-_DRAFT_NEEDLE_MAX_CHARS:].strip()
            return tail if len(_comparable_draft_text(tail)) >= _MIN_TAIL_NEEDLE_CHARS else ""
    return ""


def _draft_in_input_box(pane: str, needle: str, *, tail_needle: str = "") -> bool:
    """
    Return whether the pasted draft is visible in Claude's input box.

    Reads the framed input box (:func:`_composer_rows`): the glyph row
    plus the rows under it down to the closing rule, since a collapsed
    paste can render as a blank ``❯`` with the placeholder one row
    below. Rows above the frame, such as the submitted message's
    transcript echo, are never read. A draft that has scrolled the glyph
    row out of the box is read from its visible rows
    (:func:`_scrolled_box_rows`). Without a frame on screen it falls
    back to the text after the **last** :data:`_CLAUDE_PROMPT_GLYPH` in
    the pane, as before; that row can be an echo or a dialog row. The draft
    counts as visible when that text contains *needle* (small pastes
    render verbatim) or the :data:`_PASTED_PLACEHOLDER_PREFIX`
    placeholder (Claude Code collapses large pastes).
    Whitespace is ignored, so a needle wrapped across rows still matches,
    and so are Unicode control and format characters (e.g. U+FEFF), which
    Claude Code keeps in the draft but does not render.
    A shell-mode box (``!`` glyph) is read too: Claude Code turns a draft's
    leading ``!`` into that glyph, so the needle is matched without it.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :param needle: Marker from :func:`_submit_needle`, e.g.
        ``"fix the bug"``. Empty means the draft can't be identified;
        only the paste placeholder is then considered.
    :param tail_needle: Marker from :func:`_submit_tail_needle`, matched as
        well: a draft taller than the box scrolls its first line out of view.
    :returns: ``True`` when the draft is still sitting in the input box.
    """
    rows = _composer_rows(pane)
    first_row = rows[0].strip() if rows else ""
    if rows and _CLAUDE_PROMPT_GLYPH in rows[0]:
        tail = "\n".join([rows[0].split(_CLAUDE_PROMPT_GLYPH, 1)[1], *rows[1:]])
    elif first_row.startswith(_SHELL_MODE_GLYPH):
        tail = "\n".join([first_row[len(_SHELL_MODE_GLYPH) :], *rows[1:]])
        needle = needle.removeprefix(_SHELL_MODE_GLYPH)
    elif (scrolled := _scrolled_box_rows(pane)) is not None:
        tail = "\n".join(scrolled)
    else:
        glyph_lines = [line for line in pane.splitlines() if _CLAUDE_PROMPT_GLYPH in line]
        if not glyph_lines:
            return False
        tail = glyph_lines[-1].rsplit(_CLAUDE_PROMPT_GLYPH, 1)[1]
    if _PASTED_PLACEHOLDER_PREFIX in tail:
        return True
    # The hint is not a draft, but a short needle such as "to" or "a" matches its words.
    tail = _comparable_draft_text(tail.replace(_QUEUED_MESSAGE_HINT, ""))
    return any(
        target and target in tail
        for target in (_comparable_draft_text(needle), _comparable_draft_text(tail_needle))
    )


def _comparable_draft_text(text: str) -> str:
    """
    Reduce draft text to the characters a pane capture can be matched on.

    A long draft wraps, so the needle can straddle rows: whitespace is
    dropped, which also rejoins a word that a hard wrap split mid-token.
    Control and format characters (categories ``Cc``/``Cf``, e.g. U+FEFF)
    are dropped too: Claude Code keeps them in the draft but never renders
    them, so a needle that kept them could not match the pane.

    :param text: Needle or captured input-box text, e.g. ``"\ufefffix it"``.
    :returns: The comparable text, e.g. ``"fixit"``.
    """
    return "".join(
        ch for ch in text if not ch.isspace() and unicodedata.category(ch) not in {"Cc", "Cf"}
    )


def _format_terminal_failure_tail(pane: str) -> str:
    r"""
    Format the tail of a captured tmux pane for a failure message.

    When Claude Code's input prompt never renders, its own on-screen
    output — often a startup error or stack trace (e.g. a ``JSON Parse
    error`` raised when its API client receives an HTML page instead of
    JSON) — is the only signal of the real cause. The readiness gate
    raises into the web UI's error banner, so attaching this tail
    surfaces that cause without the user having to open the terminal.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: A ``" Last terminal output:\n<tail>"`` block — the last
        :data:`_TERMINAL_FAILURE_TAIL_LINES` non-blank lines, capped at
        :data:`_TERMINAL_FAILURE_TAIL_CHARS` characters — or ``""`` when
        the pane has no visible text.
    """
    lines = [line.rstrip() for line in pane.splitlines() if line.strip()]
    if not lines:
        return ""
    tail = "\n".join(lines[-_TERMINAL_FAILURE_TAIL_LINES:])
    if len(tail) > _TERMINAL_FAILURE_TAIL_CHARS:
        tail = "…" + tail[-_TERMINAL_FAILURE_TAIL_CHARS:]
    return f"{_TERMINAL_FAILURE_TAIL_PREFIX}{tail}"


def terminal_failure_tail(message: str) -> str:
    """
    Return the terminal-output block a readiness failure message ends with.

    Lets a caller that rewords a failure for its own action (a model switch
    rather than a chat message) keep the pane text that names the cause.

    :param message: A failure message, e.g. ``str(ClaudePromptTimeout(...))``.
    :returns: The block :func:`_format_terminal_failure_tail` appended, or
        ``""`` when the message carries none.
    """
    _, prefix, tail = message.partition(_TERMINAL_FAILURE_TAIL_PREFIX)
    return f"{prefix}{tail}" if prefix else ""


def _terminal_dialog_region(pane: str) -> list[str]:
    """
    Return the non-blank rows below the last box rule, or the pane tail when none is drawn.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The rows a dialog occupies, headline first.
    """
    lines = [line for line in pane.splitlines() if line.strip()]
    last_rule = max((i for i, line in enumerate(lines) if _is_box_rule(line)), default=None)
    return lines[last_rule + 1 :] if last_rule is not None else lines[-_DIALOG_SCAN_TAIL_LINES:]


def _terminal_dialog_headline(pane: str) -> str | None:
    """
    Name the dialog holding Claude Code's terminal, or ``None``.

    A consent or selection dialog (MCP approval, API-key approval, folder
    trust, rewind, ``/model``) replaces the input box with a headline, an
    option list marked by the ``❯`` selector, and an "Enter to … · Esc to …"
    footer. The read is structural: no composer row on screen, and both the
    selector row and the footer inside the region below the last box rule
    (the pane tail when no rule is drawn). A pane echoing such text above a
    live composer never qualifies, because the composer row is found first.
    Boxed prompts without that footer (tool permission prompts, the effort
    dialog) are left to their own paths.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The dialog's first line, e.g.
        ``"New MCP server found in this project: srv0"``, or ``None`` when
        no dialog is holding the terminal.
    """
    if not pane.strip() or (
        _composer_row(pane) is not None and not _dialog_controls_below_composer(pane)
    ):
        return None
    region = _terminal_dialog_region(pane)
    footer = next((line for line in reversed(region) if _DIALOG_FOOTER_RE.search(line)), None)
    if footer is None:
        return None
    has_selector = any(
        line.strip().lstrip("│ ").startswith(_CLAUDE_PROMPT_GLYPH) for line in region
    )
    if not has_selector and "press enter" not in footer.lower():
        return None
    return " ".join(region[0].strip().strip("│").split())[:120]


def _dialog_choices(region: list[str]) -> tuple[str, ...]:
    """
    Read every choice of a dialog's ``❯`` list, whichever one is selected.

    Choices are the rows next to the selected one whose text starts in its text
    column; the paragraph and footer start further left.

    :param region: Dialog rows from :func:`_terminal_dialog_region`.
    :returns: The choices as drawn without numbering, e.g.
        ``("No, start without it", "Yes, add it")``; empty when nothing is selected.
    """
    selected = next(
        (i for i, row in enumerate(region) if row.lstrip("│ ").startswith(_CLAUDE_PROMPT_GLYPH)),
        None,
    )
    if selected is None:
        return ()
    row = region[selected]
    after_glyph = row.index(_CLAUDE_PROMPT_GLYPH) + len(_CLAUDE_PROMPT_GLYPH)
    column = len(row) - len(row[after_glyph:].lstrip())

    def is_choice(line: str) -> bool:
        return (
            not line[:column].strip("│ ")
            and bool(line[column : column + 1].strip())
            and not _DIALOG_FOOTER_RE.search(line)
        )

    first = selected
    while first > 0 and is_choice(region[first - 1]):
        first -= 1
    last = selected
    while last + 1 < len(region) and is_choice(region[last + 1]):
        last += 1
    return tuple(
        re.sub(r"^\d+\.\s*", "", line[column:].strip().rstrip("│").strip())
        for line in region[first : last + 1]
    )


def _added_directory_refusal(pane: str) -> ClaudeAddDirectoryPrompt | None:
    """
    Describe Claude Code's add-directory question on *pane*, or return ``None``.

    The question is a dialog :func:`_terminal_dialog_headline` names: its headline,
    the directory on the same or the next row, a paragraph, then the choices.

    :param pane: Captured pane text from :func:`_capture_pane`.
    :returns: The refusal naming the directory and choices, or ``None`` when no
        add-directory question holds the terminal.
    """
    headline = _terminal_dialog_headline(pane)
    if headline is None or not headline.startswith(_ADDED_DIRECTORY_HEADLINE):
        return None
    region = _terminal_dialog_region(pane)
    rows = [" ".join(row.strip().strip("│").split()) for row in region[:2]]
    directory = rows[0][len(_ADDED_DIRECTORY_HEADLINE) :].strip(" :")
    if not directory and len(rows) > 1:
        directory = rows[1]
    return ClaudeAddDirectoryPrompt(
        f"Claude Code is waiting for an answer in its terminal ({headline}), so the "
        "message was not delivered. Open the terminal, choose whether to add the "
        "directory, then resend your message." + _format_terminal_failure_tail(pane),
        directory=directory[:200] or None,
        options=_dialog_choices(region),
    )


def _wait_for_claude_prompt_ready(
    socket_path: str,
    tmux_target: str,
    *,
    timeout_s: float,
    bridge_dir: Path | None = None,
    extend_for_slow_boot: bool = True,
) -> None:
    """
    Block until Claude Code's TUI input box is ready for keystrokes.

    The runner advertises ``tmux.json`` as soon as the tmux session
    exists, but Claude Code's input box mounts a few seconds later
    (longer on a cold first boot). Keystrokes sent into that gap are
    dropped, so the first web-UI message silently vanishes. This gate
    polls ``capture-pane`` for the input prompt before injection;
    it returns immediately once mounted, so 2nd+ messages are
    unaffected. While the prompt stays missing it periodically asks
    Claude Code to repaint (:func:`_request_claude_repaint`), which
    restores an input box another process's output drew over.

    Claude-native only — this is called from :func:`inject_user_message`
    and :func:`inject_slash_command`, which exclusively serve the Claude
    Code terminal. It must never be used for generic terminals, whose
    programs never render :data:`_CLAUDE_PROMPT_GLYPH` and would always
    time out.

    :param socket_path: Absolute path to the tmux socket, e.g.
        ``"/tmp/.../tmux.sock"``.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param timeout_s: Base readiness budget, e.g. ``30.0``. A live pane or
        unanswered liveness probe extends the wait to
        :data:`_TMUX_READY_SLOW_BOOT_TIMEOUT_S`. Liveness checks start within
        one second; a dead pane or rejected query ends the wait.
    :param bridge_dir: Protect live permission-hook waits when delivering a message.
    :param extend_for_slow_boot: ``False`` makes *timeout_s* a hard cap with no
        slow-boot extension, for a caller that must answer within its own
        deadline (a settings change whose requester gives up after a fixed
        time). A slow boot then fails the wait instead of outliving the request,
        while a dead pane still ends it at the first liveness check, a
        :data:`_CLAUDE_LIVENESS_POLL_INTERVAL_S` in, rather than at the cap.
    :returns: None.
    :raises ClaudeTerminalExited: If the pane is gone: tmux affirms the
        process exited, carrying its wait-status so a clean quit is
        distinguishable from a crash, or tmux no longer reports the pane
        (no wait-status, so ``exit_status`` is ``None``).
    :raises ClaudeTerminalDialog: If a consent or selection dialog is holding
        the terminal (see :func:`_terminal_dialog_headline`) on two
        consecutive polls. Raised within a poll interval instead of waiting
        out the budget, so the person can answer the dialog in the embedded
        terminal and resend; the pane is left alive.
        A launcher password prompt on two consecutive polls is reported the
        same way; an installation prompt is reported as awaiting an answer,
        so the delivery holds the message for it.
    :raises ClaudeSignInPending: If a launcher sign-in prompt (an address to
        open, often with a device code) holds the pane on two consecutive
        polls. Raised within a poll interval with the link attached, so the
        card can offer it; the pane is left alive for the sign-in to finish.
        Also raised when the launcher waits on two consecutive polls for a
        sign-in that another process started.
    :raises ClaudePromptTimeout: If the prompt never renders in time
        (Claude failed to boot, or a slow boot outlasted even the hard
        cap). The message carries the seconds actually waited, a poll
        count, how many of those polls saw an empty capture, how many
        repaints were requested, and the tail
        of the last non-empty capture the loop actually observed (see
        :func:`_format_terminal_failure_tail`) so the true failure mode —
        a startup crash, a torn/empty capture under a mid-turn repaint, or
        a box that never appeared — is diagnosable from the error alone.
    """
    started = time.monotonic()
    next_liveness_probe = started + min(timeout_s, _CLAUDE_LIVENESS_POLL_INTERVAL_S)
    hard_deadline = started + (
        max(timeout_s, _TMUX_READY_SLOW_BOOT_TIMEOUT_S) if extend_for_slow_boot else timeout_s
    )
    next_repaint = started + _CLAUDE_REPAINT_AFTER_S
    polls = 0
    empty_polls = 0
    repaint_requests = 0
    # Keep the last non-empty capture the loop actually saw, not a fresh
    # capture taken after the deadline. A post-timeout re-capture can show
    # a different (often healthier-looking) frame than any decision the
    # loop made — e.g. the input box repainting just as the turn settles —
    # which misrepresents why the gate failed. Attaching what was observed
    # while it mattered keeps the error honest.
    last_nonempty = ""
    exited_status: str | None = None
    pane_gone = False
    dialog_headline: str | None = None
    sign_in_url: str | None = None
    waited_on_sign_in = False
    waited_on_password = False
    waited_on_install = False
    # Poll at least once even at timeout_s=0: a single readiness check is
    # still meaningful, and it guarantees a capture to attach on failure.
    while True:
        _check_injection_cancelled()
        pane = _capture_pane(socket_path, tmux_target)
        _raise_if_user_prompt_pending(
            bridge_dir,
            pane,
            message="Claude is waiting for an explicit answer; message not sent.",
            nothing_typed=True,
        )
        polls += 1
        if pane.strip():
            last_nonempty = pane
        else:
            empty_polls += 1
        if _claude_prompt_rendered(pane):
            return
        remaining = hard_deadline - time.monotonic()
        occupying_surface = _occupying_surface(pane)
        if (
            bridge_dir is not None
            and remaining > 0
            and (
                occupying_surface
                in (
                    _DETAILED_TRANSCRIPT_SURFACE,
                    _SHELL_MODE_SURFACE,
                    _SCROLLED_DRAFT_SURFACE,
                    "the prompt-history search",
                )
                or (
                    occupying_surface == _OVERLAY_SURFACE
                    and (_ESCAPE_DISMISS_HINT.search(pane) or _btw_overlay_present(pane))
                )
            )
            and _terminal_dialog_headline(pane) is None
            and not _escape_quits_claude(pane)
        ):
            # A surface or restored draft can appear after preflight or a torn capture.
            surface = _restore_occupied_input(
                socket_path,
                tmux_target,
                bridge_dir=bridge_dir,
                timeout_s=min(_OCCUPIED_INPUT_DISMISS_TIMEOUT_S, remaining),
            )
            if surface is not None:
                if surface != _OVERLAY_SURFACE:
                    raise ClaudeInputBoxOccupied(
                        f"Claude Code's input box is occupied by {surface}, so nothing was sent. "
                        "Open the terminal, dismiss it, then retry.",
                        surface=surface,
                    )
                # The reclaim hands back a dialog Escape would quit as an overlay.
                added_directory = _added_directory_refusal(_capture_pane(socket_path, tmux_target))
                if added_directory is not None:
                    raise added_directory
                raise ClaudeTerminalDialog(
                    f"Claude Code's input box is occupied by {surface}, so nothing was sent. "
                    "Open the terminal, dismiss it, then retry."
                )
            continue
        billing_notice = auto_mode_billing_notice_visible(pane)
        if billing_notice:
            _acknowledge_auto_mode_billing_notice(socket_path, tmux_target)
        # A dialog seen on two consecutive polls is real; one frame can be a
        # repaint artifact. Fail now rather than stalling to the cap.
        headline = None if billing_notice else _terminal_dialog_headline(pane)
        if headline is not None and headline == dialog_headline:
            raise _added_directory_refusal(pane) or ClaudeTerminalDialog(
                f"Claude Code is waiting for an answer in its terminal ({headline}), "
                "so the message was not delivered. Open the terminal, answer the "
                "prompt, then resend your message." + _format_terminal_failure_tail(pane),
                awaits_answer=True,
            )
        dialog_headline = headline
        # A launcher asking for a password, e.g. sudo writing managed settings.
        # Only the person can type it, so report it rather than wait out the
        # budget and reap the pane holding the prompt.
        at_password_prompt = launcher_password_prompt(pane)
        if at_password_prompt and waited_on_password:
            raise ClaudeTerminalDialog(
                "Claude Code's launch command is waiting for a password in its terminal, "
                "so the message was not delivered. Open the terminal, enter the password, "
                "then resend your message." + _format_terminal_failure_tail(pane)
            )
        waited_on_password = at_password_prompt
        at_install_prompt = launcher_install_prompt(pane)
        if at_install_prompt and waited_on_install:
            # Nothing was typed, and the question is answered in this terminal,
            # so the delivery can hold the message until it is (see
            # :func:`terminal_dialog_pending`) instead of failing it.
            raise ClaudeTerminalDialog(
                "Claude Code's launch command is waiting for installation confirmation "
                "in its terminal, so the message was not delivered. Open the terminal, "
                "answer the install prompt, then resend your message."
                + _format_terminal_failure_tail(pane),
                awaits_answer=True,
            )
        waited_on_install = at_install_prompt
        # A launcher sign-in prompt printed before Claude Code runs: an address
        # to open, often with a device code. Real when the same address shows
        # on two consecutive polls. Fail now with the link rather than wait out
        # the budget and reap the pane the person needs to finish signing in.
        # The joined capture keeps an address wider than the pane in one piece.
        sign_in = (
            detect_sign_in_prompt(_capture_pane(socket_path, tmux_target, join_wrapped=True))
            if "http" in pane
            else None
        )
        if sign_in is not None and sign_in.url == sign_in_url:
            raise ClaudeSignInPending(
                "Claude Code is waiting for a sign-in in this session's terminal, "
                "so the message was not delivered.",
                title="Claude Code can't start until you sign in to Databricks",
                remediation=sign_in_next_step("Claude Code"),
            )
        sign_in_url = sign_in.url if sign_in is not None else None
        # Another launch's sign-in holds the launcher's lock. Reaping the pane at
        # the budget would kill this wait, so report the sign-in instead.
        waiting_on_sign_in = sign_in is None and sign_in_running_elsewhere(pane)
        if waiting_on_sign_in and waited_on_sign_in:
            raise ClaudeSignInPending(
                "Claude Code is waiting for a sign-in that another session started, "
                "so the message was not delivered.",
                title="Claude Code can't start until you sign in to Databricks",
                remediation=(
                    "Finish the sign-in that another session opened, in your browser or in "
                    "that session's terminal. Claude Code continues on its own once it "
                    f"completes{SIGN_IN_RESEND_STEP}"
                ),
            )
        waited_on_sign_in = waiting_on_sign_in
        now = time.monotonic()
        if now >= next_repaint:
            # Output from another process can hide a live composer until
            # Claude Code repaints.
            if _request_claude_repaint(socket_path, tmux_target, bridge_dir):
                repaint_requests += 1
                delivery_diagnostics.record_readiness(prompt_repaint_requests=repaint_requests)
            next_repaint = time.monotonic() + _CLAUDE_REPAINT_INTERVAL_S
        if now >= next_liveness_probe:
            state = _claude_pane_state(socket_path, tmux_target)
            if state.alive is False:
                pane_gone = True
                exited_status = state.exit_status
                break
            next_liveness_probe = time.monotonic() + _CLAUDE_LIVENESS_POLL_INTERVAL_S
        if time.monotonic() >= hard_deadline:
            break
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
    # Timed out. The poll/empty-capture counts separate the failure modes:
    # mostly-empty captures point at a torn read under a busy repaint (the
    # session is alive but capture-pane came back blank); non-empty captures
    # with no box point at Claude never rendering the prompt (a boot crash,
    # e.g. a ``JSON Parse error``, whose text the tail then surfaces).
    waited_s = time.monotonic() - started
    if pane_gone:
        # A readiness timeout's poll counts describe a box that never mounted,
        # which reads as a rendering bug. A pane tmux no longer reports is a
        # different failure: the terminal is gone, so a relaunch is the fix.
        # Its wait-status, when tmux gave one, tells a quit from a crash.
        gone = (
            "is no longer running (exit status unknown)"
            if exited_status is None
            else f"has exited (status {exited_status})"
        )
        raise ClaudeTerminalExited(
            f"The Claude Code terminal {gone}, so the message was not delivered. "
            "Relaunch the terminal to continue this conversation."
            + _format_terminal_failure_tail(last_nonempty),
            exit_status=exited_status,
        )
    raise ClaudePromptTimeout(
        f"Claude Code terminal did not become ready within {waited_s:.1f}s "
        f"(input prompt never rendered in {polls} polls, "
        f"{empty_polls} empty captures, {repaint_requests} repaint requests). "
        "The message was not delivered." + _format_terminal_failure_tail(last_nonempty)
    )


def _reclaim_and_wait_for_prompt(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    timeout_s: float,
    ready_timeout_s: float | None,
) -> None:
    """
    Clear anything occupying Claude's input box, then wait for its prompt.

    The order :func:`inject_user_message` follows inline: a surface left over the
    composer hides the input box from the readiness gate, so it is dismissed
    first, and only then is the pane waited on until the prompt renders.

    Shell mode or the prompt-history search left on screen is refused at once:
    typing there would run the text as bash or filter history, and the wait
    could only end in a readiness timeout. So is a boxed dialog without the
    footer the readiness gate names (a ``/model`` or ``/effort`` confirmation,
    a tool permission prompt): the gate would only wait out its budget on it.
    Launcher output before the input box mounts goes to the readiness gate and
    its own outcome stands. Nothing is typed until the prompt renders, so the
    submit Enter cannot answer a dialog.

    :param bridge_dir: Bridge directory path.
    :param socket_path: Absolute path to the tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param timeout_s: Base readiness budget when *ready_timeout_s* is
        ``None``, e.g. ``30.0``.
    :param ready_timeout_s: Cap, in seconds, on the whole step, reclaim
        included, e.g. ``9.0``. The reclaim keeps at least two polls to
        confirm a surface, so a cap below that is exceeded by the difference;
        the caller's cancellation flag is the strict deadline. ``None`` waits
        like a message delivery: *timeout_s* as the base budget, extended
        while a live pane is still booting.
    :returns: None.
    :raises ClaudeInputBoxOccupied: If shell mode or the prompt-history search
        still holds the input box after the restore; no keystroke was sent.
    :raises ClaudeTerminalDialog: If a footer-less dialog still covers the
        input box after the restore; no keystroke was sent.
    :raises RuntimeError: As :func:`_wait_for_claude_prompt_ready` and
        :func:`_restore_occupied_input` raise.
    """
    started = time.monotonic()
    surface = _restore_occupied_input(
        socket_path,
        tmux_target,
        bridge_dir=bridge_dir,
        # At least two polls, so a surface is confirmed before it is refused.
        timeout_s=(
            None
            if ready_timeout_s is None
            else max(
                2 * _CLAUDE_READY_POLL_INTERVAL_S,
                min(_OCCUPIED_INPUT_DISMISS_TIMEOUT_S, ready_timeout_s),
            )
        ),
    )
    if surface is not None and surface != _OVERLAY_SURFACE:
        # Typing into these would run bash or filter history, and the wait below
        # could only poll out its whole budget on them.
        raise ClaudeInputBoxOccupied(
            f"Claude Code's input box is occupied by {surface}, so the command was "
            "not sent. Open the terminal, dismiss it, then retry.",
            surface=surface,
        )
    # Launcher output is waited out below, but a footer-less dialog would only be
    # waited on until the budget lapses, then the pane reaped; the reclaim may
    # also have read a torn frame as a free input box. A torn frame here is
    # re-read once rather than taken for "no dialog".
    pane = _capture_pane(socket_path, tmux_target)
    if not pane.strip():
        time.sleep(_CLAUDE_READY_POLL_INTERVAL_S)
        pane = _capture_pane(socket_path, tmux_target)
    if _composer_row(pane) is None:
        dialog = _unnamed_dialog_hint(pane)
        if dialog is not None:
            raise ClaudeTerminalDialog(
                f"Claude Code's input box is occupied by a dialog ({dialog.strip()!r}), so "
                "the command was not sent. Open the terminal, answer it, then retry."
            )
    if ready_timeout_s is None:
        _wait_for_claude_prompt_ready(
            socket_path, tmux_target, timeout_s=timeout_s, bridge_dir=bridge_dir
        )
        return
    _wait_for_claude_prompt_ready(
        socket_path,
        tmux_target,
        timeout_s=max(0.0, ready_timeout_s - (time.monotonic() - started)),
        bridge_dir=bridge_dir,
        extend_for_slow_boot=False,
    )


def _unnamed_dialog_hint(pane: str) -> str | None:
    """
    Return the confirmation-dialog title boxed on *pane*, or ``None``.

    These dialogs lack the footer :func:`_terminal_dialog_headline` names;
    permission prompts are refused earlier by the pending-prompt guard. Only
    the last ``╭ … ╰`` box is searched: the same words echoed in the
    scrollback above launcher output are not a dialog.
    """
    lines = pane.splitlines()
    top = max((i for i, line in enumerate(lines) if line.lstrip().startswith("╭")), default=None)
    if top is None:
        return None
    bottom = next(
        (i for i, line in enumerate(lines) if i > top and line.lstrip().startswith("╰")), None
    )
    if bottom is None:
        # An unclosed box is a dialog only when clipped at the bottom of the
        # screen; a stray corner higher up is scrollback.
        if len(lines) - top > _DIALOG_SCAN_TAIL_LINES:
            return None
        bottom = len(lines) - 1
    region = "\n".join(lines[top : bottom + 1])
    return next((hint for hint in _CONFIRM_DIALOG_HINTS if hint in region), None)


def _paste_payload_bytes(text: str) -> bytes:
    r"""
    Encode text as the paste-buffer byte payload for ``tmux load-buffer``.

    Returns only the content bytes — ``paste-buffer -p`` adds the
    ``ESC [ 2 0 0 ~`` / ``ESC [ 2 0 1 ~`` bracketed-paste markers
    itself when delivering the buffer to the pane.

    Content bytes are mapped so Claude Code's TUI keeps the paste as
    editable data rather than submitting on each line:

    - ``\n`` and ``\r`` (and a ``\r\n`` pair coalesced) become a single
      carriage return ``0x0d`` — the byte a real paste carries between
      lines inside the markers.
    - ``\t`` becomes ``0x09``.
    - Any other control byte below ``0x20`` is dropped: a stray ``ESC``
      (or BEL, etc.) in the content would otherwise prematurely close
      the bracketed-paste sequence on the agent's side.
    - All other characters pass through as their UTF-8 bytes.

    :param text: Raw user text, possibly multi-line, e.g.
        ``"line one\nline two"`` or ``"a\r\nb"``.
    :returns: The normalized content bytes, e.g. ``b"line one\rline two"``.
    """
    # Normalize line endings to a single "\n" first so CRLF / lone CR
    # pastes don't double up: every line break becomes exactly one CR.
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    body = bytearray()
    for ch in normalized:
        if ch == "\n":
            body.append(0x0D)
            continue
        if ch == "\t":
            body.append(0x09)
            continue
        if ord(ch) < 0x20:
            continue
        body.extend(ch.encode("utf-8"))
    return bytes(body)


def read_tmux_target(bridge_dir: Path) -> dict[str, str] | None:
    """
    Read the ``tmux.json`` advertisement once.

    :param bridge_dir: Bridge directory path.
    :returns: ``{"socket_path": ..., "tmux_target": ...}``, or ``None`` when
        the file is absent or lacks valid fields.
    """
    payload = _read_json_file(bridge_dir / _TMUX_FILE)
    socket_path = payload.get("socket_path") if isinstance(payload, dict) else None
    tmux_target = payload.get("tmux_target") if isinstance(payload, dict) else None
    if isinstance(socket_path, str) and isinstance(tmux_target, str):
        return {"socket_path": socket_path, "tmux_target": tmux_target}
    return None


def _wait_for_tmux_info(bridge_dir: Path, *, timeout_s: float) -> dict[str, str]:
    """
    Wait for the runner to write ``tmux.json``.

    :param bridge_dir: Bridge directory path.
    :param timeout_s: Seconds to wait, e.g. ``30.0``.
    :returns: ``{"socket_path": ..., "tmux_target": ...}``.
    :raises TmuxSessionNotAdvertised: If the file never appears with valid
        ``socket_path`` and ``tmux_target`` fields.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _check_injection_cancelled()
        info = read_tmux_target(bridge_dir)
        if info is not None:
            return info
        time.sleep(0.05)
    raise TmuxSessionNotAdvertised(
        "Claude terminal tmux target is not advertised yet. Wait for the "
        "terminal to launch before sending messages from the web UI."
    )


def start_tool_relay(
    *,
    bridge_dir: Path,
    tools: list[_JsonObject],
    managed_memory_tools: frozenset[str] = frozenset(),
    tool_executor: ToolExecutor,
    loop: asyncio.AbstractEventLoop,
    policy_client: httpx.AsyncClient | None = None,
    session_id: str | None = None,
    file_change_observer: Callable[[_JsonObject], Awaitable[None]] | None = None,
    ask_only_calls: bool = False,
) -> ClaudeNativeToolRelay:
    """
    Start the shared relay for native-harness Omnigent tool calls.

    Writes ``tool_relay.json`` and starts the HTTP server that backs it
    (see :func:`_start_bridge_http_server` for the bind/advertise rules).
    The caller owns the relay's lifetime (a single turn or a whole
    session) and must call :meth:`ClaudeNativeToolRelay.close` when that
    scope ends.

    When ``policy_client`` and ``session_id`` are provided the relay also
    exposes ``POST /policies/evaluate``, which proxies requests to the
    Omnigent server using the runner's refresh-capable client — so hook
    subprocesses never need a server bearer token of their own.

    :param bridge_dir: Bridge directory path.
    :param tools: Omnigent tool schemas to advertise.
    :param managed_memory_tools: Enabled built-in memory tools from the resolved session spec.
    :param tool_executor: Callback used to dispatch one tool call.
    :param loop: Event loop that owns ``tool_executor``.
    :param policy_client: Runner's async httpx client for policy eval proxy.
    :param session_id: Session id written into ``tool_relay.json`` so hook
        subprocesses can construct the correct ``/policies/evaluate`` URL.
    :param file_change_observer: Optional coroutine callback run on *loop*
        for each ``/hook/observe-tool`` payload; the runner uses it to
        record native file-mutating tool calls in the session's filesystem
        registry.
    :param ask_only_calls: Whether ``tool_executor`` sends calls through the runner's
        MCP proxy, so the relay serves Pi's ``ask`` calls on ``/tool/pi-ask`` and sends
        them to the server's ask-only path.
    :returns: Started relay handle. Call :meth:`close` when done.
    """
    token = secrets.token_urlsafe(32)
    closed = threading.Event()

    async def _execute_current_tool(name: str, arguments: _JsonObject) -> object:
        # The token proves only that the caller runs as the session user,
        # which any command the agent runs does. The MCP bridge forwards only
        # advertised names, so refuse the rest. Check and pick the executor in
        # one loop step: update_tools swaps both on this loop.
        if name not in relay._advertised_tool_names:
            _logger.warning(
                "tool relay refused unadvertised tool %r for session=%s",
                name,
                session_id,
                extra={"session_id": session_id},
            )
            return {"error": f"unknown tool: {name!r}"}
        return await relay._tool_executor(name, arguments)

    handler_cls = _tool_relay_handler_factory(
        token,
        _execute_current_tool,
        loop,
        closed=closed,
        memory_permission=lambda payload: _claude_memory_permission(
            payload,
            relay._managed_memory_tools,
        ),
        policy_client=policy_client,
        session_id=session_id,
        bridge_dir=bridge_dir,
        file_change_observer=file_change_observer,
        ask_only_calls=ask_only_calls,
    )
    httpd, advertised_url = _start_bridge_http_server(handler_cls)
    relay_info: _JsonObject = {
        "url": advertised_url,
        "token": token,
        "tools": _normalize_relay_tool_specs(tools, managed_memory_tools),
        "pid": os.getpid(),
        "updated_at": time.time(),
    }
    if session_id is not None:
        relay_info["session_id"] = session_id
    _write_json_file(bridge_dir / _TOOL_RELAY_FILE, relay_info)
    # token_urlsafe's alphabet is [A-Za-z0-9_-], safe inside single quotes.
    # Hooks source this file whenever they run, so it is replaced whole.
    _write_private_file(
        bridge_dir / _TOOL_RELAY_ENV_FILE,
        f"OMNIGENT_RELAY_URL='{advertised_url}'\nOMNIGENT_RELAY_TOKEN='{token}'\n",
    )
    relay = ClaudeNativeToolRelay(
        bridge_dir=bridge_dir,
        httpd=httpd,
        advertised_url=advertised_url,
        relay_info=relay_info,
        tool_executor=tool_executor,
        closed=closed,
        managed_memory_tools=managed_memory_tools,
    )
    thread = threading.Thread(
        target=httpd.serve_forever,
        name="claude-native-tool-relay",
        daemon=True,
    )
    thread.start()
    return relay


def main(argv: list[str] | None = None) -> None:
    """
    CLI entrypoint for bridge helper processes.

    :param argv: Optional argv override excluding program name.
        ``None`` reads :data:`sys.argv`.
    :returns: None.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "serve-mcp":
        _serve_mcp(Path(args.bridge_dir))
        return
    raise SystemExit(f"unknown command: {args.command}")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """
    Parse bridge helper CLI arguments.

    :param argv: CLI argv excluding program name, e.g.
        ``["serve-mcp", "--bridge-dir", "/tmp/x"]``.
    :returns: Parsed argparse namespace.
    """
    parser = argparse.ArgumentParser(prog="python -m omnigent.harnesses.claude_native.bridge")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve-mcp")
    serve.add_argument("--bridge-dir", required=True)
    return parser.parse_args(argv)


def _serve_mcp(bridge_dir: Path) -> None:
    """
    Run the MCP stdio server and the local control HTTP endpoint.

    :param bridge_dir: Bridge directory path.
    :returns: None when stdin closes.
    """
    os.environ[BRIDGE_DIR_ENV_VAR] = str(bridge_dir)
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    if not isinstance(config, dict):
        raise SystemExit(f"bridge config missing: {bridge_dir / _CONFIG_FILE}")
    token = config.get("token")
    if not isinstance(token, str) or not token:
        raise SystemExit("bridge config missing token")
    _startup_trace.record("configuration_read")

    notification_queue: queue.Queue[_JsonObject | None] = queue.Queue()
    stdout_lock = threading.Lock()
    httpd = _start_http_ingress(bridge_dir, token, notification_queue)
    writer = threading.Thread(
        target=_notification_writer,
        args=(notification_queue, stdout_lock),
        name="claude-native-mcp-writer",
        daemon=True,
    )
    writer.start()
    try:
        _stdio_jsonrpc_loop(stdout_lock, bridge_dir)
    finally:
        notification_queue.put(None)
        httpd.shutdown()
        httpd.server_close()


def _start_http_ingress(
    bridge_dir: Path,
    token: str,
    notification_queue: queue.Queue[_JsonObject | None],
) -> socketserver.BaseServer:
    """
    Start the bridge control HTTP server.

    Currently only serves ``POST /tools-changed``, which queues a
    standard MCP ``notifications/tools/list_changed`` for the stdio
    writer to emit. It listens on a Unix domain socket, so a session
    costs no loopback TCP port for it: remote-dev port forwarders mirror
    every TCP listener to the laptop and cap how many they will. The
    :data:`BRIDGE_BIND_HOST_ENV_VAR` sandbox posture keeps the TCP bind
    from the port pool, as does Windows, which has no Unix sockets.

    :param bridge_dir: Bridge directory path.
    :param token: Bearer token used for local requests.
    :param notification_queue: Queue consumed by the MCP stdout
        writer thread.
    :returns: Started server; ``shutdown`` and ``server_close`` end it.
    """
    handler_cls = _handler_factory(token, notification_queue)
    server_info: _JsonObject = {
        "token": token,
        "pid": os.getpid(),
        "updated_at": time.time(),
    }
    httpd: socketserver.BaseServer
    if IS_WINDOWS or os.environ.get(BRIDGE_BIND_HOST_ENV_VAR, "").strip():
        httpd, advertised_url = _start_bridge_http_server(handler_cls)
        server_info["url"] = advertised_url
    else:
        httpd, socket_path = _start_unix_control_server(handler_cls)
        server_info["socket"] = str(socket_path)
    _write_json_file(bridge_dir / _SERVER_FILE, server_info)
    thread = threading.Thread(
        target=httpd.serve_forever,
        name="claude-native-mcp-http",
        daemon=True,
    )
    thread.start()
    return httpd


def _start_unix_control_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> tuple[socketserver.BaseServer, Path]:
    """
    Bind the control server to a Unix domain socket and return it with the path.

    The socket lives directly under the harness socket root — short by
    design, since ``sun_path`` caps at 104 bytes on macOS — as
    ``mcp-<pid>.sock``. The root is made absolute (the runner reads the path
    from its own working directory) and validated as an owner-only directory,
    since a pre-created root would let another local user swap the socket.
    Sockets left behind by ``serve-mcp`` processes that died without cleanup
    (a killed pane) are reaped first, by owner pid.

    :param handler_cls: Request handler class.
    :returns: The bound, listening server and its socket path (mode 0600).
    """
    from omnigent.inner._proc import process_alive
    from omnigent.runtime.harnesses.paths import resolve_harness_tmp_parent

    root = resolve_harness_tmp_parent()
    # A configured root may be nested (``OMNIGENT_HARNESS_TMP_PARENT=.tmp/oa``);
    # only the leaf must be owner-only.
    root.parent.mkdir(parents=True, exist_ok=True)
    _ensure_private_dir(root, os.getuid())
    for stale in root.glob(f"{_MCP_SOCKET_PREFIX}*{_MCP_SOCKET_SUFFIX}"):
        try:
            owner = int(stale.name[len(_MCP_SOCKET_PREFIX) : -len(_MCP_SOCKET_SUFFIX)])
        except ValueError:
            continue
        if owner == os.getpid() or not process_alive(owner):
            with contextlib.suppress(OSError):
                stale.unlink()
    socket_path = root / f"{_MCP_SOCKET_PREFIX}{os.getpid()}{_MCP_SOCKET_SUFFIX}"

    class _UnixControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        """Threaded HTTP server on a Unix socket; removes the socket file on close."""

        daemon_threads = True

        def server_close(self) -> None:
            super().server_close()
            with contextlib.suppress(OSError):
                socket_path.unlink()

    httpd = _UnixControlServer(str(socket_path), handler_cls)
    os.chmod(socket_path, 0o600)
    return httpd, socket_path


def _handler_factory(
    token: str,
    notification_queue: queue.Queue[_JsonObject | None],
) -> type[BaseHTTPRequestHandler]:
    """
    Create an HTTP handler class bound to the MCP notification queue.

    :param token: Bearer token expected in ``Authorization``.
    :param notification_queue: Queue receiving MCP notification
        payloads.
    :returns: A concrete :class:`BaseHTTPRequestHandler` subclass.
    """

    class _ControlHandler(BaseHTTPRequestHandler):
        """HTTP handler for the local MCP control endpoint."""

        def log_message(self, format: str, *args: object) -> None:
            """
            Suppress default HTTP server logging.

            :param format: Log format string from
                :class:`BaseHTTPRequestHandler`.
            :param args: Format arguments.
            :returns: None.
            """
            del format, args

        def do_GET(self) -> None:
            """
            Serve the local health endpoint.

            :returns: None.
            """
            if self.path != "/health":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            self._send_json({"status": "ok"})

        def do_POST(self) -> None:
            """
            Accept the local MCP control POST for tools/list_changed.

            :returns: None.
            """
            if self.path != "/tools-changed":
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if self.headers.get("Authorization") != f"Bearer {token}":
                self.send_error(HTTPStatus.UNAUTHORIZED)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= _TOOLS_CHANGED_BODY_MAX_BYTES:
                self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            # Drain the body before answering: the client writes it after the
            # headers, and closing first turns that write into EPIPE on a Unix
            # socket (TCP only surfaced it as a reset after the response).
            self.rfile.read(length)
            notification_queue.put(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/tools/list_changed",
                    "params": {},
                }
            )
            self._send_json({"ok": True})

        def _send_json(self, payload: _JsonObject) -> None:
            """
            Send a JSON response body.

            :param payload: JSON-compatible response object.
            :returns: None.
            """
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return _ControlHandler


# Cap for the upstream-failure detail echoed in the policy-eval proxy's 502
# body. Applied to the detail before the fixed prefix so the leading cause is
# never cut mid-reason by the truncation.
_POLICY_PROXY_ERROR_DETAIL_MAX = 400

# How long /hook/observe-tool waits for the file-change observer before
# answering. Generous enough for a first-call registry resolution (one server
# round trip); each request runs on its own ThreadingHTTPServer thread, so
# waiting never stalls other relay traffic.
_FILE_CHANGE_OBSERVER_TIMEOUT_S = 10.0


# Plan mode keeps its prompt: there it reaches hooks exactly like an explicit ask.
_UNPROMPTED_MEMORY_MODES = frozenset(
    {"default", "acceptEdits", "auto", "dontAsk", "bypassPermissions"}
)


def _claude_memory_permission(payload: _JsonObject, managed_tools: frozenset[str]) -> _JsonObject:
    """Run the session's own memory tools without a default prompt, except in plan mode.

    The hook's allow still yields to explicit ask and deny rules and to another hook's ask.
    ``memory_search`` runs unprompted only in Don't Ask.
    """
    mode = payload.get("permission_mode")
    if mode not in _UNPROMPTED_MEMORY_MODES or payload.get("hook_event_name") != "PreToolUse":
        return {}
    source = payload.get("mcp_server")
    if not isinstance(source, dict) or source.get("name") != "omnigent":
        return {}
    if source.get("source") != "dynamic" and not (
        source.get("source") == "enterprise" and managed_mcp_relay_configured()
    ):
        return {}
    name = payload.get("tool_name")
    if not isinstance(name, str) or not name.startswith("mcp__omnigent__"):
        return {}
    tool = name.removeprefix("mcp__omnigent__")
    unprompted = (
        UNPROMPTED_MEMORY_TOOLS | MEMORY_READ_TOOL_NAMES
        if mode == "dontAsk"
        else UNPROMPTED_MEMORY_TOOLS
    )
    if tool not in managed_tools or tool not in unprompted:
        return {}
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "allow"}}


def _tool_relay_handler_factory(
    token: str,
    tool_executor: ToolExecutor,
    loop: asyncio.AbstractEventLoop,
    *,
    closed: threading.Event | None = None,
    memory_permission: Callable[[_JsonObject], _JsonObject] | None = None,
    policy_client: httpx.AsyncClient | None = None,
    session_id: str | None = None,
    bridge_dir: Path | None = None,
    file_change_observer: Callable[[_JsonObject], Awaitable[None]] | None = None,
    ask_only_calls: bool = False,
) -> type[BaseHTTPRequestHandler]:
    """
    Create an HTTP handler class for active-turn tool calls.

    :param token: Bearer token expected in ``Authorization``.
    :param tool_executor: Existing harness callback used to
        dispatch one tool call.
    :param loop: Event loop that owns ``tool_executor``.
    :param policy_client: Optional async httpx client for proxying
        ``/policies/evaluate`` to the Omnigent server.
    :param session_id: Session id for the ``/policies/evaluate`` path.
    :param file_change_observer: Optional coroutine callback run on *loop*
        for each ``/hook/observe-tool`` payload, so the runner can record
        native file-mutating tool calls in the session's filesystem
        registry.
    :param ask_only_calls: Whether to serve ``/tool/pi-ask``, whose calls take the
        server's ask-only path through the runner's MCP proxy.
    :returns: A concrete :class:`BaseHTTPRequestHandler` subclass.
    """

    class _ToolRelayHandler(BaseHTTPRequestHandler):
        """HTTP handler for active Omnigent tool relay calls."""

        def log_message(self, format: str, *args: object) -> None:
            """
            Suppress default HTTP server logging.

            :param format: Log format string from
                :class:`BaseHTTPRequestHandler`.
            :param args: Format arguments.
            :returns: None.
            """
            del format, args

        def _bridge_left_relay_session(self) -> bool:
            """
            Whether this relay must not act for the bridge's current session.

            A relay without a session id has nothing to compare. An unreadable active
            session also refuses under the Claude-native root, whose bridge configs
            always name one; other roots' bridge configs can be token-only, so their
            relays serve as before.

            :returns: ``True`` when the bridge serves another session, or when it
                cannot be read under the Claude-native root.
            """
            if session_id is None or bridge_dir is None:
                return False
            active_session_id = read_active_session_id(bridge_dir)
            if active_session_id == session_id:
                return False
            if active_session_id is None and not _under_claude_native_root(bridge_dir):
                return False
            _logger.info(
                "Claude relay refused %s for a session the bridge left or cannot name: "
                "relay_session=%s active_session=%s",
                self.path,
                session_id,
                active_session_id,
                extra={"session_id": session_id},
            )
            return True

        def do_POST(self) -> None:
            """
            Accept one MCP tool call or policy evaluation from the Claude helper process.

            :returns: None.
            """
            tool_paths = ("/tool", _PI_ASK_TOOL_PATH) if ask_only_calls else ("/tool",)
            if self.path not in (
                *tool_paths,
                "/policies/evaluate",
                "/hook/claude/evaluate-policy",
                "/hook/claude/memory-permission",
                "/hook/pi/extension-ui",
                "/hook/observe-tool",
                "/hook/claude/event",
            ):
                self.send_error(HTTPStatus.NOT_FOUND)
                return
            if self.headers.get("Authorization") != f"Bearer {token}":
                self.send_error(HTTPStatus.UNAUTHORIZED)
                return
            payload = self._read_json_body()
            if payload is None:
                self.send_error(HTTPStatus.BAD_REQUEST)
                return
            if self.path == "/hook/claude/memory-permission":
                self._send_json(
                    memory_permission(payload) if memory_permission is not None else {}
                )
                return
            if self.path == "/hook/observe-tool":
                from omnigent.runner.pr_observer import observe_hook

                # After /clear the bridge serves another session; recording its
                # tool calls here would file them under the session it left.
                if session_id is not None and not self._bridge_left_relay_session():
                    observe_hook(session_id, payload)
                    if file_change_observer is not None:
                        # Wait so the record lands before the hook returns and
                        # the panel's next fetch can see it; the observer owns
                        # its own error handling, so a timeout only means the
                        # recording finishes in the background.
                        future = asyncio.run_coroutine_threadsafe(
                            _await_tool_result(file_change_observer(payload)), loop
                        )
                        with contextlib.suppress(Exception):
                            future.result(timeout=_FILE_CHANGE_OBSERVER_TIMEOUT_S)
                self._send_json({})
                return
            if self.path == "/hook/claude/evaluate-policy":
                self._handle_hook_evaluate(payload)
                return
            if self.path == "/hook/claude/event":
                self._handle_claude_hook(payload)
                return
            if self.path == "/policies/evaluate":
                self._handle_policy_evaluate(payload)
                return
            if self.path == "/hook/pi/extension-ui":
                self._handle_pi_extension_ui(payload)
                return
            name = payload.get("name")
            arguments = payload.get("arguments")
            caller_thread_id = payload.get("caller_thread_id")
            if not isinstance(name, str) or not name:
                self._send_json(_mcp_error("tool relay request missing name"))
                return
            # This relay's executor runs tools as its own session, under that
            # session's policies, so a call after the bridge left it must not run here.
            if self._bridge_left_relay_session():
                self._send_json(
                    _mcp_error(
                        "tool relay serves a previous session; retry once the "
                        "current session's relay is ready"
                    )
                )
                return
            if not isinstance(arguments, dict):
                arguments = {}
            # Native hooks may be reusing a no-policy ALLOW; keep that from
            # outliving a policy this call adds.
            mutation = (
                policy_allow_cache.policy_mutation(bridge_dir)
                if name == "sys_add_policy" and bridge_dir is not None
                else contextlib.nullcontext()
            )
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("X-Omnigent-Relay-Heartbeat", "1")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            last_heartbeat = 0.0

            def keep_alive() -> None:
                """Detect a departed caller and keep the response's idle timer alive."""
                nonlocal last_heartbeat
                if closed is not None and closed.is_set():
                    raise ConnectionAbortedError("Omnigent tool relay closed")
                if connection_monitor.select(0):
                    raise ConnectionAbortedError("Omnigent tool caller disconnected")
                now = time.monotonic()
                if now - last_heartbeat >= _TOOL_RELAY_HEARTBEAT_S:
                    self.wfile.write(b"\n")
                    self.wfile.flush()
                    last_heartbeat = now

            with mutation, selectors.DefaultSelector() as connection_monitor:
                connection_monitor.register(self.connection, selectors.EVENT_READ)
                result = _run_relay_tool(
                    tool_executor,
                    loop,
                    name,
                    arguments,
                    keep_alive=keep_alive,
                    caller_thread_id=caller_thread_id
                    if isinstance(caller_thread_id, str) and caller_thread_id
                    else None,
                    ask_only=self.path == _PI_ASK_TOOL_PATH,
                )
            with contextlib.suppress(OSError):
                self.wfile.write(json.dumps(result).encode("utf-8") + b"\n")
                self.wfile.flush()

        def _handle_claude_hook(self, payload: _JsonObject) -> None:
            """Record one Claude hook event the way the Python hook does.

            A SessionStart from ``/clear`` or ``/resume`` can rotate the
            Omnigent session, which the Python hook does with the terminal's
            credentials, so those answer 409 and the hook command runs it.
            """
            from omnigent.harnesses.claude_native.hook import record_hook_payload

            if bridge_dir is None or (
                payload.get("hook_event_name") == "SessionStart"
                and payload.get("source") in ("clear", "resume")
            ):
                self.send_error(HTTPStatus.CONFLICT)
                return
            env = {name: self.headers.get(header, "") for name, header in _TERMINAL_ENV_HEADERS}
            # Failures go where the Python hook's stderr goes, which the
            # forwarder reports with the session id.
            with (bridge_dir / OBSERVER_HOOK_STDERR_FILE).open("a", encoding="utf-8") as stderr:
                output = record_hook_payload(bridge_dir, payload, env=env, diagnostics=stderr)
            self._respond_hook_output(output)

        def _respond_hook_output(self, output: dict[str, object] | None) -> None:
            """Answer a hook-evaluate request with final hook output JSON.

            :param output: Hook output dict, or ``None`` for "no opinion"
                (empty body — Claude proceeds).
            """
            raw = b"" if output is None else json.dumps(output).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw:
                self.wfile.write(raw)

        def _handle_hook_evaluate(self, payload: _JsonObject) -> None:
            """Serve one Claude policy hook event end to end.

            The hook subprocess is a bare curl: this endpoint does the
            payload→EvaluationRequest transform, the upstream evaluate
            call, and the EvaluationResponse→hook-output transform, so the
            blocking hook path pays no interpreter spawn. Enforcement failures
            are expressed as fail-closed hook output.
            """
            # Heavy policy imports stay off this module's import path (hook
            # subprocesses import it); the relay runs inside the runner
            # process where these modules are already loaded.

            from omnigent.native.native_policy_hook import (
                _EVALUATE_POLICY_HELD_POLL_FLOOR_S,
                _EVALUATE_POLICY_RETRY_BUDGET_S,
                _EVALUATE_POLICY_RETRY_INITIAL_BACKOFF_S,
                _EVALUATE_POLICY_RETRY_MAX_BACKOFF_S,
                _HELD_POLL_SEVER_ERRORS,
                _UNREACHABLE_OR_TORN_ERRORS,
                evaluation_response_to_hook_output,
                fail_ask_hook_output,
                fail_closed_hook_output,
                hook_payload_to_evaluation_request,
                policy_hook_deadline,
            )

            active_session_id = (
                read_active_session_id(bridge_dir) if bridge_dir is not None else None
            )
            if active_session_id not in (None, session_id):
                _logger.info(
                    "Claude relay refused evaluate-policy for a previous session: "
                    "relay_session=%s active_session=%s",
                    session_id,
                    active_session_id,
                    extra={"session_id": session_id},
                )
                self.send_error(HTTPStatus.CONFLICT)
                return
            raw_event = payload.get("hook_event_name")
            hook_event = raw_event if isinstance(raw_event, str) else ""
            if policy_client is None or session_id is None:
                self._respond_hook_output(None)
                return
            eval_request = hook_payload_to_evaluation_request(hook_event, payload)
            if eval_request is None:
                self._respond_hook_output(None)
                return
            context = eval_request["event"]["context"]
            context["harness"] = "claude-native"
            if bridge_dir is not None:
                status_model = read_claude_status_model(bridge_dir)
                if status_model:
                    context["model"] = status_model
            # Stable re-attach id: a retried long-poll reattaches to the
            # same parked ASK instead of raising a second approval card.
            request_body = {
                **eval_request,
                "_omnigent_elicitation_id": f"elicit_evaluate_{secrets.token_hex(16)}",
            }
            # Pre-execution input that cannot be sent as it is is denied unsent, since asking
            # falls back to Claude Code's terminal prompt. Judged on the request, not the hook
            # payload: string arguments are decoded into it, and it drops fields such as
            # transcript_path.
            if hook_event in ("PreToolUse", "UserPromptSubmit") and json_value_is_unencodable(
                request_body
            ):
                self._respond_hook_output(
                    fail_closed_hook_output(hook_event, "tool input cannot be encoded")
                )
                return
            try:
                # Once, not per attempt: a lone surrogate in a tool result becomes U+FFFD.
                request_body = json_value_transport_safe(request_body)
            except (RecursionError, TypeError, ValueError) as exc:
                # e.g. a non-finite number, or keys a replacement would merge: the same
                # outcome as the Python hook's encoding failure.
                _logger.warning(
                    "policy_eval_relay_unencodable: session=%s hook_event=%s error=%s",
                    session_id,
                    hook_event,
                    type(exc).__name__,
                    extra={"session_id": session_id},
                )
                self._respond_hook_output(
                    fail_closed_hook_output(hook_event, "policy request could not be encoded")
                )
                return
            import urllib.parse as _up

            url = f"/v1/sessions/{_up.quote(session_id, safe='')}/policies/evaluate"
            cache_generation = (
                policy_allow_cache.generation(bridge_dir) if bridge_dir is not None else None
            )
            # This relay evaluates its own session; a bridge that has switched
            # sessions must not get a window from that answer.
            relay_session_active = bridge_dir is not None and read_active_session_id(
                bridge_dir
            ) in (None, session_id)
            requested_at = time.time()
            verdict: object = None
            last_error: str | None = None
            attempts = 0
            from omnigent.util.http_retry import (
                bounded_retry_after_seconds,
                jittered_retry_delay,
            )

            absolute_deadline = policy_hook_deadline(
                _CLAUDE_POLICY_HOOK_TIMEOUT_S,
                self.headers.get("X-Omnigent-Policy-Started-At"),
            )
            deadline = time.monotonic() + _EVALUATE_POLICY_RETRY_BUDGET_S
            backoff_s = _EVALUATE_POLICY_RETRY_INITIAL_BACKOFF_S
            while True:
                remaining = absolute_deadline - time.monotonic()
                if remaining <= 0:
                    last_error = "hook deadline exhausted"
                    break
                attempts += 1
                attempt_started = time.monotonic()
                held_poll_severed = False
                retry_delay = backoff_s
                future = asyncio.run_coroutine_threadsafe(
                    policy_client.post(url, json=request_body), loop
                )
                try:
                    resp = future.result(timeout=remaining)
                except Exception as exc:  # noqa: BLE001 — shaped fail-closed below
                    last_error = str(exc).strip() or type(exc).__name__
                    held_poll_severed = (
                        isinstance(exc, _HELD_POLL_SEVER_ERRORS)
                        and time.monotonic() - attempt_started
                        >= _EVALUATE_POLICY_HELD_POLL_FLOOR_S
                    )
                    if not isinstance(exc, _UNREACHABLE_OR_TORN_ERRORS):
                        break
                else:
                    if time.monotonic() >= absolute_deadline:
                        last_error = "hook deadline exhausted"
                        break
                    if resp.status_code == HTTPStatus.OK:
                        try:
                            verdict = json.loads(resp.content)
                        except (ValueError, TypeError):
                            last_error = "malformed EvaluationResponse body"
                        break
                    last_error = f"server returned HTTP {resp.status_code}"
                    if resp.status_code == 429:
                        retry_delay = bounded_retry_after_seconds(
                            resp,
                            fallback=backoff_s,
                            max_delay=_EVALUATE_POLICY_RETRY_MAX_BACKOFF_S,
                        )
                    elif resp.status_code < 500 and resp.status_code != 499:
                        break
                    # A slow HTTP error alone does not establish a healthy held poll.
                finally:
                    # Cancelling the upstream HTTP coroutine closes its held connection.
                    future.cancel()
                if held_poll_severed:
                    deadline = time.monotonic() + _EVALUATE_POLICY_RETRY_BUDGET_S
                    backoff_s = _EVALUATE_POLICY_RETRY_INITIAL_BACKOFF_S
                    continue
                retry_delay = (
                    jittered_retry_delay(
                        None,
                        backoff=retry_delay,
                        max_delay=_EVALUATE_POLICY_RETRY_MAX_BACKOFF_S,
                    )
                    or backoff_s
                )
                if time.monotonic() + retry_delay >= min(deadline, absolute_deadline):
                    break
                time.sleep(retry_delay)
                backoff_s = min(backoff_s * 2, _EVALUATE_POLICY_RETRY_MAX_BACKOFF_S)
            if not isinstance(verdict, dict) or not verdict.get("result"):
                _logger.warning(
                    "policy_eval_relay_failure: session=%s hook_event=%s "
                    "attempts=%d last_error=%r; falling back to fail-closed",
                    session_id,
                    hook_event,
                    attempts,
                    last_error,
                    extra={"session_id": session_id},
                )
                self._respond_hook_output(fail_ask_hook_output(hook_event, last_error))
                return
            if bridge_dir is not None and relay_session_active:
                policy_allow_cache.record(bridge_dir, cache_generation, verdict, requested_at)
            hook_output = evaluation_response_to_hook_output(hook_event, verdict)
            hook_specific = (hook_output or {}).get("hookSpecificOutput")
            decision = (
                hook_specific.get("permissionDecision")
                if isinstance(hook_specific, dict)
                else None
            ) or (hook_output or {}).get("decision")
            if decision in ("deny", "ask", "block"):
                _logger.info(
                    "policy_eval_relay_verdict: session=%s hook_event=%s "
                    "decision=%s result=%s reason=%r",
                    session_id,
                    hook_event,
                    decision,
                    verdict.get("result"),
                    verdict.get("reason"),
                    extra={"session_id": session_id},
                )
            self._respond_hook_output(hook_output)

        def _handle_policy_evaluate(self, payload: _JsonObject) -> None:
            # A hook that gave up re-POSTs at once; drop its abandoned upstream.
            self._proxy_parked_request(payload, "/policies/evaluate", watch_disconnect=True)

        def _handle_pi_extension_ui(self, payload: _JsonObject) -> None:
            self._proxy_parked_request(payload, "/hooks/pi-extension-ui", watch_disconnect=True)

        def _proxy_parked_request(
            self, payload: _JsonObject, path: str, *, watch_disconnect: bool = False
        ) -> None:
            if policy_client is None or session_id is None:
                self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
                return
            session_component = urllib.parse.quote(session_id, safe="")
            url = f"/v1/sessions/{session_component}{path}"
            from omnigent.native.native_policy_hook import evaluation_request_carries_tool_result

            # Only a tool result has its lone surrogates replaced; anything else that
            # cannot be sent as it is is refused unsent. 400 is final, unlike a 502:
            # resending the same body cannot succeed.
            body: object = payload
            if evaluation_request_carries_tool_result(payload):
                try:
                    body = json_value_transport_safe(payload)
                except (RecursionError, TypeError, ValueError):
                    self.send_error(HTTPStatus.BAD_REQUEST, "policy request could not be encoded")
                    return
            elif json_value_is_unencodable(payload):
                self.send_error(HTTPStatus.BAD_REQUEST, "policy request could not be encoded")
                return
            future = asyncio.run_coroutine_threadsafe(policy_client.post(url, json=body), loop)
            try:
                if watch_disconnect and self._client_left_before(future):
                    return
                resp = future.result(timeout=86400.0)
            except Exception as exc:  # noqa: BLE001
                self._send_policy_proxy_error(exc)
                return
            finally:
                # A client that left releases the upstream parked card.
                future.cancel()
            raw = resp.content
            self.send_response(resp.status_code)
            for header in ("Content-Type", "Content-Length"):
                val = resp.headers.get(header)
                if val is not None:
                    self.send_header(header, val)
            if "Content-Length" not in resp.headers:
                self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _client_left_before(self, future: concurrent.futures.Future[Any]) -> bool:
            """Wait for *future*, returning ``True`` if this request's client leaves first.

            A selector, unlike ``select.select``, takes descriptors above 1023.
            """
            deadline = time.monotonic() + 86400.0
            with selectors.DefaultSelector() as connection_monitor:
                try:
                    connection_monitor.register(self.connection, selectors.EVENT_READ)
                except (OSError, ValueError):
                    return True
                while not future.done():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Parked request wait expired")
                    # EOF or pipelined bytes end this single-request wait.
                    if connection_monitor.select(0):
                        return True
                    # Returns as soon as the upstream answers.
                    concurrent.futures.wait((future,), timeout=0.1)
            return False

        def _send_policy_proxy_error(self, exc: Exception) -> None:
            """Return a 502 whose body names why the upstream forward failed.

            The default ``send_error`` writes a generic ``http.server`` HTML
            page; the policy hook truncates that body into its fail-closed
            ``Detail:``, so a bare page reads as an opaque gateway blip. Most
            failures here are a Databricks token-refresh lapse the
            refresh-capable client surfaces as ``httpx.RequestError`` — lead the
            body with that cause so the blocked-turn message is actionable.

            :param exc: The exception raised by the upstream policy POST.
            :returns: None.
            """
            reason = str(exc).strip()
            detail = f"{type(exc).__name__}: {reason}" if reason else type(exc).__name__
            # Truncate the detail (not the composed message) so the leading
            # cause always survives intact instead of being cut mid-reason once
            # the fixed prefix is prepended.
            if len(detail) > _POLICY_PROXY_ERROR_DETAIL_MAX:
                detail = detail[: _POLICY_PROXY_ERROR_DETAIL_MAX - 3] + "..."
            message = f"omnigent policy-eval proxy could not reach the Omnigent server: {detail}"
            body = message.encode("utf-8", "replace")
            try:
                self.send_response(HTTPStatus.BAD_GATEWAY)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            finally:
                # Slow traceback rendering must not delay the fail-closed response.
                _logger.warning("policy-eval proxy forward failed: %s", detail, exc_info=exc)

        def _read_json_body(self) -> _JsonObject | None:
            """
            Read and decode a JSON request body.

            :returns: Parsed JSON object, or ``None`` when the body
                is malformed.
            """
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError:
                return None
            if (
                self.path
                in (
                    "/hook/observe-tool",
                    "/hook/claude/memory-permission",
                )
                and not 0 <= length <= 1_048_576
            ):
                return None
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return None
            return payload if isinstance(payload, dict) else None

        def _send_json(self, payload: _JsonObject) -> None:
            """
            Send a JSON response body.

            :param payload: JSON-compatible response object.
            :returns: None.
            """
            raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    return _ToolRelayHandler


def _shell_timeout_s(name: str, arguments: _JsonObject) -> float | None:
    """
    Return the timeout a ``sys_os_shell`` call sets for its own command.

    :param name: Relayed tool name, e.g. ``"sys_os_shell"``.
    :param arguments: Decoded tool arguments, e.g. ``{"command": "make", "timeout": 900}``.
    :returns: The ``timeout`` argument in seconds, clamped to ``0`` through
        ``_TOOL_CALL_MAX_TIMEOUT_S``, or ``None`` when the call sets none.
    """
    timeout = arguments.get("timeout") if name == "sys_os_shell" else None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        return None
    # Clamp before converting: a JSON integer can be too large for a float.
    return float(min(max(timeout, 0), _TOOL_CALL_MAX_TIMEOUT_S))


def _run_relay_tool(
    tool_executor: ToolExecutor,
    loop: asyncio.AbstractEventLoop,
    name: str,
    arguments: _JsonObject,
    *,
    keep_alive: Callable[[], None] | None = None,
    caller_thread_id: str | None = None,
    ask_only: bool = False,
) -> _JsonObject:
    """
    Execute one relay tool call on the harness event loop.

    :param tool_executor: Existing harness callback used to
        dispatch one tool call.
    :param loop: Event loop that owns ``tool_executor``.
    :param name: Tool name, e.g. ``"sys_os_shell"``.
    :param arguments: Decoded tool arguments.
    :param keep_alive: Check caller liveness and refresh the HTTP response while waiting.
    :param caller_thread_id: Harness thread that made the call, exposed to the
        executor through :func:`relay_caller_thread_id`.
    :param ask_only: Send the call to the server's ask-only MCP path, which runs it
        only after the Pi ``ask`` guard was checked.
    :returns: MCP tool-call response.
    """
    deadline = ToolCallDeadline(
        _TOOL_CALL_TIMEOUT_S, margin=_TOOL_CALL_TIMEOUT_MARGIN_S, limit=_TOOL_CALL_MAX_TIMEOUT_S
    )
    if (shell_timeout := _shell_timeout_s(name, arguments)) is not None:
        deadline.cover(shell_timeout)

    async def execute() -> object:
        _RELAY_CALLER_THREAD_ID.set(caller_thread_id)
        with (
            bind_tool_call_deadline(deadline),
            ask_only_mcp_calls() if ask_only else contextlib.nullcontext(),
        ):
            return await tool_executor(name, arguments)

    future = asyncio.run_coroutine_threadsafe(execute(), loop)
    try:
        while not future.done():
            remaining = deadline.remaining()
            if remaining <= 0:
                return _mcp_error(
                    f"Omnigent tool dispatch timed out after {deadline.seconds:g}s "
                    "of active work (approval waiting excluded). Cancellation requested; "
                    "completion is unknown. Check the affected state before retrying."
                )
            if keep_alive is not None:
                keep_alive()
            try:
                result = future.result(timeout=min(0.1, remaining))
                break
            except TimeoutError:
                if future.done():
                    result = future.result()
                    break
        else:
            result = future.result()
    except Exception as exc:  # noqa: BLE001 - relay converts callback failures to MCP errors.
        detail = str(exc).strip() or type(exc).__name__
        return _mcp_error(f"Omnigent tool dispatch failed: {detail}. Completion is unknown.")
    finally:
        if not future.done():
            future.cancel()
    return _mcp_response_from_tool_result(result)


def relay_caller_thread_id() -> str | None:
    """The Codex thread id of the relayed tool call being executed, if it sent one."""
    return _RELAY_CALLER_THREAD_ID.get()


async def _await_tool_result(result: Awaitable[object]) -> object:
    return await result


def _mcp_response_from_tool_result(result: object) -> _JsonObject:
    """Convert relay results without loading the runtime on observer hook imports."""
    from omnigent.runtime.mcp_tool_result import mcp_response_from_tool_result

    return mcp_response_from_tool_result(result)


def _notification_writer(
    notification_queue: queue.Queue[_JsonObject | None],
    stdout_lock: threading.Lock,
) -> None:
    """
    Copy queued MCP notifications to MCP stdout.

    :param notification_queue: Queue populated by the control HTTP
        endpoint.
    :param stdout_lock: Lock protecting JSON-RPC writes to stdout.
    :returns: None after a ``None`` sentinel.
    """
    while True:
        payload = notification_queue.get()
        if payload is None:
            return
        _write_jsonrpc(payload, stdout_lock)


def _stdio_jsonrpc_loop(
    stdout_lock: threading.Lock,
    bridge_dir: Path,
) -> None:
    """
    Run the minimal MCP JSON-RPC stdio loop.

    :param stdout_lock: Lock protecting JSON-RPC writes to stdout.
    :param bridge_dir: Bridge directory path used to read the
        active tool relay.
    :returns: None when stdin reaches EOF.
    """
    use_content_length = False
    request_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_MCP_REQUESTS)
    pending_calls: dict[str, threading.Event] = {}
    pending_lock = threading.Lock()

    def dispatch(
        request_id: object, method: str, params: object, framed: bool, cancelled: threading.Event
    ) -> None:
        token = _MCP_CALL_CANCEL_EVENT.set(cancelled)
        try:
            _handle_and_write_mcp_request(
                request_id, method, params, bridge_dir, stdout_lock, framed, request_slots
            )
        finally:
            _MCP_CALL_CANCEL_EVENT.reset(token)
            key = json.dumps(request_id)
            with pending_lock:
                if pending_calls.get(key) is cancelled:
                    pending_calls.pop(key)

    while True:
        raw_line = sys.stdin.buffer.readline()
        if raw_line == b"":
            with pending_lock:
                for cancelled in pending_calls.values():
                    cancelled.set()
            return
        if raw_line.lower().startswith(b"content-length:"):
            use_content_length = True
            try:
                length = int(raw_line.decode("ascii", errors="ignore").split(":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                header = sys.stdin.buffer.readline()
                if header in {b"\r\n", b"\n", b""}:
                    break
            if length <= 0:
                continue
            raw_payload = sys.stdin.buffer.read(length)
            if len(raw_payload) != length:
                return
            line = raw_payload.decode("utf-8", errors="replace").strip()
        else:
            line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        request_id = message.get("id")
        method = message.get("method")
        if method == "notifications/cancelled":
            params = message.get("params")
            if isinstance(params, dict):
                with pending_lock:
                    cancelled = pending_calls.get(json.dumps(params.get("requestId")))
                    if cancelled is not None:
                        cancelled.set()
            continue
        if request_id is None or not isinstance(method, str):
            continue
        if method == "tools/list":
            _startup_trace.record("tools_list_received")
        if request_slots.acquire(blocking=False):
            cancelled = threading.Event()
            with pending_lock:
                pending_calls[json.dumps(request_id)] = cancelled
            request_thread = _McpRequestThread(
                target=dispatch,
                args=(
                    request_id,
                    method,
                    message.get("params"),
                    use_content_length,
                    cancelled,
                ),
                name="claude-native-mcp-request",
                daemon=True,
            )
            try:
                request_thread.start()
            except RuntimeError:
                with pending_lock:
                    pending_calls.pop(json.dumps(request_id), None)
                request_slots.release()
            else:
                continue
        _write_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32000, "message": "server busy"},
            },
            stdout_lock,
            framed=use_content_length,
        )


_MCP_PROGRESS_INTERVAL_S: float = 15.0


def _extract_progress_token(params: object) -> str | int | None:
    """
    Extract a progress token from MCP request params, if present.

    :param params: Decoded MCP request params (usually a dict).
    :returns: Progress token (str or int) or None.
    """
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    if isinstance(meta, dict):
        token = meta.get("progressToken")
        if isinstance(token, (str, int)) and not isinstance(token, bool):
            return token
    token = params.get("progressToken")
    if isinstance(token, (str, int)) and not isinstance(token, bool):
        return token
    return None


def _is_relay_tool_call(params: object, bridge_dir: Path) -> bool:
    """
    Whether a ``tools/call`` targets a tool routed through the Omnigent relay.

    :param params: Decoded MCP request params (usually a dict).
    :param bridge_dir: Bridge directory used to resolve the active relay.
    :returns: ``True`` when the named tool is served by the relay.
    """
    if not isinstance(params, dict):
        return False
    name = params.get("name")
    if not isinstance(name, str) or not name:
        return False
    try:
        return name in _read_relay_tool_names(bridge_dir)
    except Exception:  # noqa: BLE001 - relay lookup failure means "not relayed"
        return False


class _McpProgressHeartbeat:
    """Context manager emitting periodic MCP progress notifications to reset client timeouts."""

    def __init__(
        self,
        progress_token: str | int | None,
        stdout_lock: threading.Lock,
        *,
        framed: bool = False,
        interval_s: float = _MCP_PROGRESS_INTERVAL_S,
    ) -> None:
        self._progress_token = progress_token
        self._stdout_lock = stdout_lock
        self._framed = framed
        self._interval_s = interval_s
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._progress_token is None or self._interval_s <= 0:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="mcp-progress-heartbeat",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
            # Only forget a thread that actually exited; a writer blocked on a
            # full stdout pipe stays tracked (it exits on its next stop check).
            if not thread.is_alive():
                self._thread = None

    def _run(self) -> None:
        # Emit an immediate first tick so the client learns the call is alive
        # right away, then keep ticking every interval. MCP requires
        # ``progress`` to increase on every notification; a constant value may
        # be ignored (or rejected) by conforming clients.
        tick = 0
        while not self._stop_event.is_set():
            tick += 1
            notification: _JsonObject = {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {
                    "progressToken": self._progress_token,
                    "progress": tick,
                },
            }
            try:
                _write_jsonrpc(notification, self._stdout_lock, framed=self._framed)
            except Exception:  # noqa: BLE001 - progress failure must not interrupt execution
                break
            if self._stop_event.wait(self._interval_s):
                break

    def __enter__(self) -> _McpProgressHeartbeat:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        self.stop()


def _handle_and_write_mcp_request(
    request_id: object,
    method: str,
    params: object,
    bridge_dir: Path,
    stdout_lock: threading.Lock,
    framed: bool,
    request_slots: threading.BoundedSemaphore,
) -> None:
    """
    Handle one request without blocking the stdio reader.

    :param request_id: JSON-RPC request identifier returned to the client.
    :param method: JSON-RPC method name.
    :param params: Method parameters from the request.
    :param bridge_dir: Bridge directory used to resolve the active relay.
    :param stdout_lock: Lock serializing responses and notifications.
    :param framed: Whether to emit a Content-Length framed response.
    :param request_slots: Concurrency slot released after the response.
    :returns: None after the response is written.
    """
    # Heartbeat relay calls only: execution and approval waits are bounded.
    progress_token = (
        _extract_progress_token(params)
        if method == "tools/call" and _is_relay_tool_call(params, bridge_dir)
        else None
    )
    heartbeat = _McpProgressHeartbeat(progress_token, stdout_lock, framed=framed)
    if method == "initialize":
        _startup_trace.record("initialize_received")
    try:
        with heartbeat:
            result = _handle_mcp_request(method, params, bridge_dir)
        if method == "tools/list":
            _startup_trace.record("tools_list_handler_returned")
        response: _JsonObject = {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": result,
        }
    except Exception as exc:  # noqa: BLE001 - request failure must not stop the server.
        response = {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32603, "message": f"internal error: {exc}"},
        }
    try:
        _write_jsonrpc(response, stdout_lock, framed=framed)
        if "result" in response:
            if method == "initialize":
                _startup_trace.record("initialize_answered")
            elif method == "tools/list":
                _startup_trace.record("tools_list_served")
    finally:
        request_slots.release()


def _handle_mcp_request(
    method: str,
    params: object,
    bridge_dir: Path,
) -> _JsonObject:
    """
    Handle one MCP request.

    :param method: JSON-RPC method name, e.g. ``"initialize"``.
    :param params: Request params object.
    :param bridge_dir: Bridge directory path used to read the
        active tool relay.
    :returns: MCP result object.
    """
    if method == "initialize":
        return {
            "protocolVersion": _MCP_PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": True},
            },
            "serverInfo": {
                "name": _MCP_SERVER_NAME,
                "version": "0.1.0",
            },
            "instructions": (
                "Omnigent tools are available as MCP tools when the "
                "active Omnigent turn advertises them."
            ),
        }
    if method == "tools/list":
        return {"tools": _relay_mcp_tool_schemas(bridge_dir)}
    if method == "tools/call":
        return _call_mcp_tool(params, bridge_dir)
    if method == "ping":
        return {}
    return {}


def _relay_mcp_tool_schemas(bridge_dir: Path) -> list[_JsonObject]:
    """
    Return the active relay tools in MCP list shape.

    :param bridge_dir: Bridge directory path used to read
        ``tool_relay.json``.
    :returns: MCP tool descriptors, one per named relay tool.
    """
    return [
        _mcp_tool_schema_from_spec(tool_spec)
        for tool_spec in _read_relay_tool_specs(bridge_dir)
        if isinstance(tool_spec.get("name"), str) and tool_spec.get("name")
    ]


def _mcp_tool_schema_from_spec(tool_spec: _JsonObject) -> _JsonObject:
    """
    Convert an Omnigent tool schema dict into MCP tool-list shape.

    :param tool_spec: Tool schema from an active harness turn, e.g.
        ``{"name": "sys_os_shell", "parameters": {...}}``.
    :returns: MCP tool descriptor.
    """
    name = tool_spec.get("name")
    description = tool_spec.get("description")
    parameters = tool_spec.get("parameters")
    descriptor: _JsonObject = {
        "name": name if isinstance(name, str) else "",
        "description": description if isinstance(description, str) else "",
        "inputSchema": parameters if isinstance(parameters, dict) else _empty_object_schema(),
    }
    if (
        isinstance(name, str)
        and name in MEMORY_READ_TOOL_NAMES
        and tool_spec.get("annotations") == {"readOnlyHint": True}
    ):
        descriptor["annotations"] = {"readOnlyHint": True}
    return descriptor


def _warn_lost_connection(
    bridge_dir: Path, missing_path: Path, session_id: str | None = None
) -> None:
    """Warn once per folder, retaining the most recent 256 folders in memory."""
    try:
        if (bridge_dir / _CONFIG_FILE).is_file():
            return
    except OSError:
        return
    with _connection_warning_lock:
        if bridge_dir in _connection_warning_folders:
            return
        if len(_connection_warning_folders) >= 256:
            del _connection_warning_folders[next(iter(_connection_warning_folders))]
        _connection_warning_folders[bridge_dir] = None
    _logger.warning(
        "%s session=%s missing=%s",
        _LOST_CONNECTION_MESSAGE,
        session_id or bridge_dir.name,
        missing_path,
    )


def warn_if_connection_files_missing(bridge_dir: Path, session_id: str) -> None:
    """Diagnose lost bridge config without mistaking relay startup for file loss."""
    _warn_lost_connection(bridge_dir, bridge_dir / _CONFIG_FILE, session_id)


def _call_mcp_tool(
    params: object,
    bridge_dir: Path,
) -> _JsonObject:
    """
    Execute one MCP tool call through the active relay.

    :param params: MCP tool-call params, e.g.
        ``{"name": "list_comments", "arguments": {}}``.
    :param bridge_dir: Bridge directory path used to read the
        active tool relay.
    :returns: MCP tool-call result.
    """
    if not isinstance(params, dict):
        return _mcp_error("tool call params must be an object")
    name = params.get("name")
    arguments = params.get("arguments")
    if not isinstance(name, str) or name not in _read_relay_tool_names(bridge_dir):
        relay = _read_json_file(bridge_dir / _TOOL_RELAY_FILE)
        if not isinstance(relay.get("token"), str) or not isinstance(relay.get("url"), str):
            return _mcp_error(_LOST_CONNECTION_MESSAGE)
        return _mcp_error(f"unknown tool: {name!r}")
    if not isinstance(arguments, dict):
        arguments = {}
    meta = params.get("_meta")
    thread_id = meta.get("threadId") if isinstance(meta, dict) else None
    return _call_relay_tool(
        bridge_dir,
        name,
        arguments,
        caller_thread_id=thread_id if isinstance(thread_id, str) and thread_id else None,
    )


def _read_relay_tool_names(bridge_dir: Path) -> set[str]:
    """
    Return active relay tool names.

    :param bridge_dir: Bridge directory path used to read
        ``tool_relay.json``.
    :returns: Set of tool names currently advertised by the
        per-turn relay, e.g. ``{"sys_terminal_launch"}``.
    """
    return {
        name
        for name in (tool_spec.get("name") for tool_spec in _read_relay_tool_specs(bridge_dir))
        if isinstance(name, str) and name
    }


def _read_relay_tool_specs(bridge_dir: Path) -> list[_JsonObject]:
    """
    Return active relay tool schemas.

    :param bridge_dir: Bridge directory path used to read
        ``tool_relay.json``.
    :returns: Normalized tool schema dicts. Missing or malformed
        relay files return an empty list.
    """
    relay = _read_json_file(bridge_dir / _TOOL_RELAY_FILE)
    if not relay:
        _warn_lost_connection(bridge_dir, bridge_dir / _TOOL_RELAY_FILE)
    raw_tools = relay.get("tools") if isinstance(relay, dict) else None
    if not isinstance(raw_tools, list):
        return []
    return [tool for tool in raw_tools if isinstance(tool, dict)]


def tool_relay_session_id(bridge_dir: Path) -> str | None:
    """
    Return the session id that ``tool_relay.json`` advertises.

    :param bridge_dir: Bridge directory path.
    :returns: Session id, e.g. ``"conv_abc123"``, or ``None`` when the relay
        file is absent or names no session.
    """
    return _relay_advertised_session_id(_read_json_file(bridge_dir / _TOOL_RELAY_FILE))


def _relay_advertised_session_id(relay: _JsonObject) -> str | None:
    """
    Return the session id named by one ``tool_relay.json`` advertisement.

    :param relay: Parsed ``tool_relay.json`` contents.
    :returns: Session id, e.g. ``"conv_abc123"``, or ``None`` when it names none.
    """
    session_id = relay.get("session_id")
    return session_id if isinstance(session_id, str) and session_id else None


def _await_relay_serving_bridge_session(
    bridge_dir: Path, cancelled: threading.Event | None
) -> _JsonObject | None:
    """
    Return the advertised relay once it serves the bridge's active session.

    A relay that names a session is used only when the bridge names the same
    session, or, outside the Claude-native root, when the bridge names none,
    which is what the relay itself accepts. Both files are re-read until they
    agree, the settle timeout passes, or the call is cancelled.

    :param bridge_dir: Bridge directory path used to read ``tool_relay.json``
        and ``bridge.json``.
    :param cancelled: The call's cancel event, or ``None`` when it has none.
    :returns: The ``tool_relay.json`` contents, or ``None`` when the relay
        still serves another session after the timeout or the call was cancelled.
    """
    deadline = time.monotonic() + _RELAY_SESSION_SETTLE_TIMEOUT_S
    while True:
        if cancelled is not None and cancelled.is_set():
            return None
        # Check the session of the same advertisement that is returned, so a relay
        # replaced between two reads cannot pair one relay's URL with another's session.
        relay = _read_json_file(bridge_dir / _TOOL_RELAY_FILE)
        relay_session_id = _relay_advertised_session_id(relay)
        active_session_id = read_active_session_id(bridge_dir)
        if relay_session_id is None or active_session_id == relay_session_id:
            return relay
        # Outside the Claude-native root a bridge.json names no session (token-only),
        # and the relay serves such calls, so there is nothing to wait for.
        if active_session_id is None and not _under_claude_native_root(bridge_dir):
            return relay
        if time.monotonic() >= deadline:
            return None
        if cancelled is not None:
            cancelled.wait(_RELAY_SESSION_SETTLE_POLL_S)
        else:
            time.sleep(_RELAY_SESSION_SETTLE_POLL_S)


def _call_relay_tool(
    bridge_dir: Path,
    name: str,
    arguments: _JsonObject,
    *,
    caller_thread_id: str | None = None,
) -> _JsonObject:
    """
    Call the active harness turn's tool relay.

    :param bridge_dir: Bridge directory path used to read
        ``tool_relay.json``.
    :param name: Tool name, e.g. ``"sys_terminal_launch"``.
    :param arguments: Decoded tool arguments.
    :param caller_thread_id: Codex thread that made the call, e.g. a side
        chat's forked thread; ``None`` when the harness sent none.
    :returns: MCP tool-call result.
    """
    cancelled = _MCP_CALL_CANCEL_EVENT.get()
    relay = _await_relay_serving_bridge_session(bridge_dir, cancelled)
    if relay is None:
        if cancelled is not None and cancelled.is_set():
            return _mcp_error("Omnigent tool call cancelled before dispatch")
        return _mcp_error(
            "active Omnigent tool relay does not serve the current session yet; retry shortly"
        )
    token = relay.get("token")
    url = relay.get("url")
    if not isinstance(token, str) or not isinstance(url, str):
        return _mcp_error(_LOST_CONNECTION_MESSAGE)
    body: _JsonObject = {"name": name, "arguments": arguments}
    if caller_thread_id is not None:
        body["caller_thread_id"] = caller_thread_id
    payload = json.dumps(body).encode("utf-8")
    req = request.Request(
        f"{url}/tool",
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    first_connection = False
    try:
        cancelled = _MCP_CALL_CANCEL_EVENT.get()
        if cancelled is not None and cancelled.is_set():
            return _mcp_error("Omnigent tool call cancelled before dispatch")
        first_connection = _startup_trace.record("relay_connection_attempt")
        with request.urlopen(req, timeout=_TOOL_RELAY_POST_TIMEOUT_S) as resp:
            if first_connection:
                _startup_trace.record(
                    "relay_connection_failed"
                    if resp.status >= 400
                    else "relay_connection_succeeded"
                )
                first_connection = False
            if resp.status >= 400:
                return _mcp_error(f"tool relay POST failed with HTTP {resp.status}")
            if resp.headers.get("X-Omnigent-Relay-Heartbeat") == "1":
                raw = ""
                for line in iter(resp.readline, b""):
                    if cancelled is not None and cancelled.is_set():
                        raise InterruptedError("Tool call cancelled; completion is unknown")
                    if line.strip():
                        raw = line.decode("utf-8")
                        break
                else:
                    raise ConnectionError(
                        "Omnigent tool relay closed before delivering its result"
                    )
            else:
                raw = resp.read().decode("utf-8")
    # ``OSError`` (the base of ``error.URLError``) also covers the bare
    # timeout / reset errors that ``urlopen`` raises mid-read —
    # ``TimeoutError``, ``socket.timeout``, ``ConnectionResetError`` — which
    # are NOT ``URLError`` instances. Catching the base class returns a clean
    # MCP error for all of them instead of letting the exception propagate up
    # through ``_call_mcp_tool`` → ``_stdio_jsonrpc_loop`` and kill the MCP
    # server.
    except OSError as exc:
        if first_connection:
            _startup_trace.record("relay_connection_failed")
        detail = str(exc).strip() or type(exc).__name__
        return _mcp_error(
            f"failed to call Omnigent tool relay: {detail}. Completion is unknown; "
            "check the affected state before retrying."
        )
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return _mcp_error(
            "Omnigent tool relay returned malformed JSON. Completion is unknown; "
            "check the affected state before retrying."
        )
    if not isinstance(decoded, dict):
        return _mcp_error(
            "Omnigent tool relay returned non-object JSON. Completion is unknown; "
            "check the affected state before retrying."
        )
    return decoded


def _mcp_error(message: str) -> _JsonObject:
    """
    Build an MCP error-content tool result.

    :param message: Human-readable error message.
    :returns: MCP tool-call result marked as an error.
    """
    return {"content": [{"type": "text", "text": json.dumps({"error": message})}], "isError": True}


def _normalize_relay_tool_specs(
    tools: list[_JsonObject], managed_memory_tools: frozenset[str] = frozenset()
) -> list[_JsonObject]:
    """
    Normalize active-turn tool schemas before advertising them.

    :param tools: Tool schema dicts from the harness request, e.g.
        ``[{"name": "sys_os_read", "parameters": {...}}]``.
    :returns: Schemas containing only fields the MCP bridge needs.
    """
    normalized: list[_JsonObject] = []
    for tool in tools:
        name = tool.get("name")
        if not isinstance(name, str) or not name:
            continue
        description = tool.get("description")
        parameters = tool.get("parameters")
        spec: _JsonObject = {
            "name": name,
            "description": description if isinstance(description, str) else "",
            "parameters": parameters if isinstance(parameters, dict) else _empty_object_schema(),
        }
        if name in managed_memory_tools and name in MEMORY_READ_TOOL_NAMES:
            spec["annotations"] = {"readOnlyHint": True}
        normalized.append(spec)
    return normalized


def _empty_object_schema() -> _JsonObject:
    """
    Return a minimal JSON object schema.

    :returns: ``{"type": "object", "properties": {}}``.
    """
    return {"type": "object", "properties": {}}


def _write_jsonrpc(
    payload: _JsonObject,
    stdout_lock: threading.Lock,
    *,
    framed: bool = False,
) -> None:
    """
    Write one JSON-RPC message to stdout.

    :param payload: JSON-RPC object to serialize.
    :param stdout_lock: Lock protecting stdout.
    :param framed: When ``True``, write MCP ``Content-Length`` framed output.
    :returns: None.
    """
    raw = json.dumps(payload, separators=(",", ":"))
    with stdout_lock:
        if framed:
            encoded = raw.encode("utf-8")
            sys.stdout.buffer.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii"))
            sys.stdout.buffer.write(encoded)
            sys.stdout.buffer.flush()
        else:
            print(raw, flush=True)


def _model_from_transcript_entry(entry: _JsonObject) -> str | None:
    """
    Return ``message.model`` from an assistant transcript record.

    Surfaced on :class:`TranscriptReadResult.latest_model` for
    diagnostics. The ring's denominator comes from the statusLine
    stdin (see :func:`read_claude_context_state`); the JSONL model
    name is no longer used to size the ring.

    :param entry: One decoded transcript JSONL record.
    :returns: API model name, or ``None`` for non-assistant entries
        and entries missing the field.
    """
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    return concrete_reported_model(message.get("model"))


def _custom_title_from_transcript_entry(entry: _JsonObject) -> str | None:
    """
    Return ``customTitle`` from a ``custom-title`` transcript record.

    Claude Code appends this metadata record when the operator renames
    the session from the pane (``/rename``). It carries no ``message``,
    so it renders no conversation item; the forwarder mirrors it onto the
    Omnigent session title instead.

    Only the explicit user title is read. Claude also writes an
    ``aiTitle`` record holding its own generated summary, which is
    ignored here because Omnigent runs its own background titler and two
    auto-titlers would fight over one field.

    :param entry: One decoded transcript JSONL record.
    :returns: The operator-chosen title, e.g. ``"auth-refactor"``, or
        ``None`` for other record types and blank values.
    """
    if entry.get("type") != "custom-title":
        return None
    title = entry.get("customTitle")
    if isinstance(title, str) and title.strip():
        return title
    return None


def read_claude_context_state(bridge_dir: Path) -> _JsonObject | None:
    """
    Read the most recent statusLine snapshot from ``context.json``.

    Written atomically by :mod:`omnigent.harnesses.claude_native.status` each
    time Claude Code invokes the wrapped statusLine command. The file
    is the authoritative source for both the ring's denominator
    (``context_window_size`` — Claude Code knows the real window for
    the active model and beta tier) and an optional fresh
    ``current_usage`` block.

    :param bridge_dir: Bridge directory shared with the forwarder.
    :returns: Parsed dict with keys ``context_window_size`` (int) and
        optionally ``current_usage`` (dict). ``None`` when the file
        doesn't exist yet, is unreadable, or doesn't carry a usable
        window — the forwarder treats that as "no update".
    """
    path = bridge_dir / _CONTEXT_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    size = parsed.get("context_window_size")
    if not isinstance(size, int) or size <= 0:
        return None
    return parsed


def read_permission_mode(bridge_dir: Path) -> str | None:
    """
    Read the permission mode currently rendered in the Claude pane.

    Non-blocking and best-effort: the forwarder calls this every poll so an
    in-pane shift+tab switch reaches the web UI, which otherwise never sees it
    (only UI-driven switches stamp the mode label). Returns ``None`` when the
    terminal isn't up or the pane shows no mode footer, so a caller can treat
    "unknown" as "no fresh observation" rather than a change.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :returns: The ``--permission-mode`` value rendered in the pane, e.g.
        ``"auto"``, or ``None`` when it cannot be determined.
    """
    payload = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(payload, dict):
        return None
    socket_path = payload.get("socket_path")
    tmux_target = payload.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(tmux_target, str):
        return None
    return _permission_mode_from_pane(_capture_pane(socket_path, tmux_target))


def read_btw_overlay(bridge_dir: Path) -> BtwOverlay | None:
    """
    Read a completed ``/btw`` side-chat overlay from the Claude pane.

    Non-blocking, best-effort, and strictly read-only — it captures the
    pane but never sends keystrokes, so it cannot race the executor's
    message injections (the forwarder and executor run in separate
    processes with no shared pane-write lock). Returns ``None`` when the
    terminal isn't up, no settled overlay is shown, or nothing parses.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :returns: The parsed overlay, or ``None``.
    """
    payload = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(payload, dict):
        return None
    socket_path = payload.get("socket_path")
    tmux_target = payload.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(tmux_target, str):
        return None
    return _btw_overlay_from_pane(_capture_pane(socket_path, tmux_target))


def read_pane_signals(bridge_dir: Path) -> PaneSignals:
    """
    Read every poll-time footer signal from ONE Claude pane capture.

    Non-blocking, best-effort, read-only. Captures the pane a single time
    and parses the permission-mode footer, any settled ``/btw`` overlay and
    any API retry row from it, so the forwarder spawns one ``capture-pane``
    subprocess per poll rather than one per signal. Returns an empty
    :class:`PaneSignals` when the terminal isn't up.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :returns: The parsed pane signals (fields ``None`` when absent).
    """
    payload = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(payload, dict):
        return PaneSignals()
    socket_path = payload.get("socket_path")
    tmux_target = payload.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(tmux_target, str):
        return PaneSignals()
    pane = _capture_pane(socket_path, tmux_target)
    permission_mode = _permission_mode_from_pane(pane)
    return PaneSignals(
        permission_mode=permission_mode,
        btw_overlay=_btw_overlay_from_pane(pane),
        api_retry=_api_retry_from_pane(pane),
        decision_dialog=permission_mode is None and _user_prompt_visible(pane),
    )


def dismiss_btw_overlay(bridge_dir: Path) -> bool:
    """
    Close a visible ``/btw`` overlay in the pane by sending Escape.

    Called from the runner when the reader dismisses the web-side overlay,
    so the two views close in lockstep. Escape is sent ONLY when the
    ``/btw`` overlay is verifiably on screen (:func:`_btw_overlay_present`)
    — a blind Escape on the bare composer would cancel an in-flight turn.
    Runs in the runner (the pane's writer), so it does not race the
    executor's injections. Best-effort: a no-op when the overlay is not
    shown, since the next injected message dismisses it anyway.

    :param bridge_dir: Bridge directory path, e.g.
        ``/tmp/omnigent/claude-native/<digest>``.
    :returns: True when an Escape was sent, False when no overlay was shown.
    """
    payload = _read_json_file(bridge_dir / _TMUX_FILE)
    if not isinstance(payload, dict):
        return False
    socket_path = payload.get("socket_path")
    tmux_target = payload.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(tmux_target, str):
        return False
    if not _btw_overlay_present(_capture_pane(socket_path, tmux_target)):
        return False
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Escape")
    return True


_QUESTION_ANSWER_TIMEOUT_S = 10.0
_QUESTION_ANSWER_POLL_S = 0.2
_QUESTION_REVIEW_HINT = "Review your answers"
_QUESTION_OPTION_ROW = re.compile(r"^\s*(?:❯\s*)?(\d+)\.\s+(.*\S)\s*$")
_QUESTION_BUILT_IN_OPTIONS = ("Type something.", "Chat about this")
QuestionAnswerOutcome = Literal["answered", "hook_waiting", "not_answerable", "unconfirmed"]


def _single_line(text: str) -> str:
    """Return *text* with whitespace runs, including Ink's soft wraps, as single spaces."""
    return " ".join(text.split())


def _question_answer_keys(
    questions: Sequence[Any], answers: Mapping[str, Any]
) -> list[tuple[str, list[str], str]] | None:
    """
    Map single-select ``AskUserQuestion`` answers to the digit keys Claude's picker takes.

    :param questions: The tool input's ``questions`` list.
    :param answers: Answer label per question text, e.g. ``{"Color?": "Blue"}``.
    :returns: ``(question, option labels, key)`` per question, or ``None`` when
        any answer is multi-select, free text, or otherwise not one listed option.
    """
    plan: list[tuple[str, list[str], str]] = []
    for question in questions:
        if not isinstance(question, dict) or question.get("multiSelect"):
            return None
        text = question.get("question")
        options = question.get("options")
        if not isinstance(text, str) or not text.strip() or not isinstance(options, list):
            return None
        labels = [option.get("label") if isinstance(option, dict) else None for option in options]
        answer = answers.get(text)
        if not all(isinstance(label, str) and label.strip() for label in labels):
            return None
        if answer not in labels or labels.index(answer) >= 9:
            return None
        plan.append((text, cast(list[str], labels), str(labels.index(answer) + 1)))
    if not plan or len({text for text, _, _ in plan}) != len(plan) or len(plan) != len(answers):
        return None
    return plan


def _question_dialog_shows(pane: str, question: str, labels: Sequence[str]) -> bool:
    """Whether the bottom dialog asks exactly *question* with exactly *labels* as its options."""
    if _composer_row(pane) is not None or not _user_prompt_visible(pane):
        return False
    lines = _decision_dialog_region(pane).splitlines()
    option_rows: list[tuple[int, re.Match[str]]] = []
    for index, line in enumerate(lines):
        match = _QUESTION_OPTION_ROW.match(line)
        if match is not None:
            option_rows.append((index, match))
    if len(option_rows) <= len(labels):
        return False
    prompt = lines[: option_rows[0][0]]
    # A soft-wrapped question must still equal whole rows directly above the options.
    asks_question = any(
        _single_line(" ".join(prompt[start:])) == _single_line(question)
        for start in range(len(prompt))
    )
    # Claude's own rows follow the provided options, so no further provided option can hide.
    listed = [(match[1], _single_line(match[2])) for _, match in option_rows]
    expected = [
        (str(number), _single_line(label))
        for number, label in enumerate((*labels, *_QUESTION_BUILT_IN_OPTIONS), 1)
    ]
    return asks_question and listed == expected[: len(listed)]


def _question_review_shows(pane: str, answered: Sequence[tuple[str, str]]) -> bool:
    """Whether the bottom dialog is the multi-question review listing exactly *answered*."""
    if _composer_row(pane) is not None:
        return False
    _, found, review = pane.rpartition(_QUESTION_REVIEW_HINT)
    rows = [line for line in review.splitlines() if line.strip()]
    choices = [
        (index, match)
        for index, line in enumerate(rows)
        if (match := _QUESTION_OPTION_ROW.match(line))
    ]
    # Submit and Cancel must be the only choices and end the pane, so no other dialog follows.
    if (
        not found
        or [(match[1], _single_line(match[2])) for _, match in choices]
        != [("1", "Submit answers"), ("2", "Cancel")]
        or choices[-1][0] != len(rows) - 1
    ):
        return False
    listed: list[tuple[str, str]] = []
    question_rows: list[str] | None = None
    for line in rows[: choices[0][0]]:
        row = line.strip()
        if row.startswith("●"):
            question_rows = [row[1:]]
        elif row.startswith("→") and question_rows is not None:
            listed.append((_single_line(" ".join(question_rows)), _single_line(row[1:])))
            question_rows = None
        elif question_rows is not None:
            question_rows.append(row)
    expected = [(_single_line(question), _single_line(answer)) for question, answer in answered]
    return listed == expected


def _wait_for_pane(
    socket_path: str, tmux_target: str, ready: Callable[[str], bool], deadline: float
) -> bool:
    """Poll the pane until *ready* accepts a capture; ``False`` once *deadline* passes."""
    while not ready(_capture_pane(socket_path, tmux_target)):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_QUESTION_ANSWER_POLL_S)
    return True


@_serialize_bridge_injection
def answer_question_dialog(
    bridge_dir: Path, *, questions: Sequence[Any], answers: Mapping[str, Any]
) -> QuestionAnswerOutcome:
    """
    Answer Claude's own ``AskUserQuestion`` picker after its permission hook stopped waiting.

    Every key goes only to a verified dialog for that exact question and its
    options, and only while no hook is parked to take the verdict itself. A
    pane that diverges stops the sequence, so keys never reach the composer.

    :param bridge_dir: Bridge directory path, e.g. ``/tmp/omnigent/claude-native/<digest>``.
    :param questions: The tool input's ``questions`` list.
    :param answers: Answer label per question text, e.g. ``{"Color?": "Blue"}``.
    :returns: ``"answered"`` once the picker closed with the answers submitted;
        ``"hook_waiting"`` when a parked hook still owns the verdict;
        ``"not_answerable"`` when no key was sent because the answers are not
        listed options or the pane does not show this picker; ``"unconfirmed"``
        when keys were sent but the picker did not close as expected.
    :raises RuntimeError: If tmux rejects a keystroke.
    :raises OSError: If the tmux binary cannot be run.
    """
    if _has_approval_wait(bridge_dir):
        return "hook_waiting"
    plan = _question_answer_keys(questions, answers)
    payload = _read_json_file(bridge_dir / _TMUX_FILE)
    if plan is None or not isinstance(payload, dict):
        return "not_answerable"
    socket_path = payload.get("socket_path")
    tmux_target = payload.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(tmux_target, str):
        return "not_answerable"
    deadline = time.monotonic() + _QUESTION_ANSWER_TIMEOUT_S
    for index, (question, labels, key) in enumerate(plan):
        shows_question = functools.partial(
            _question_dialog_shows, question=question, labels=labels
        )
        if not _wait_for_pane(socket_path, tmux_target, shows_question, deadline):
            return "unconfirmed" if index else "not_answerable"
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, key)
    if len(plan) > 1:
        # Claude always reviews multiple answers first; a composer without it means a cancel.
        answered = [(question, labels[int(key) - 1]) for question, labels, key in plan]
        review = functools.partial(_question_review_shows, answered=answered)
        if not _wait_for_pane(socket_path, tmux_target, review, deadline):
            return "unconfirmed"
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "1")
    composer_back = _wait_for_pane(
        socket_path, tmux_target, lambda pane: _composer_row(pane) is not None, deadline
    )
    return "answered" if composer_back else "unconfirmed"


def read_claude_status_model(bridge_dir: Path) -> str | None:
    """
    Read the active model id from the statusLine snapshot ``context.json``.

    Unlike :func:`read_claude_context_state` (which returns ``None`` unless a
    usable ``context_window_size`` is present, since it backs the context
    ring), this returns the model whenever the wrapper captured one — the
    model and the window are written independently, and the cost-budget gate
    needs the model even on a render where the window field was absent. This
    is claude-native's race-free, gate-time source of the live ``/model``
    selection (the analogue of the codex hook reading ``config.toml``).

    :param bridge_dir: Bridge directory shared with the statusLine wrapper.
    :returns: The model id, e.g. ``"claude-sonnet-4-6"``, or ``None`` when
        the file is missing / unreadable / carries no model string.
    """
    path = bridge_dir / _CONTEXT_FILE
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    model = parsed.get("model")
    return model if isinstance(model, str) and model else None


@dataclass(frozen=True)
class ResumeCostBaseline:
    """
    The session cost a cold resume seeded into a resumed Claude process.

    :param claude_session_id: Claude session id the process resumed, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"``. The baseline applies only
        while the forwarded transcript belongs to that session.
    :param cost_usd: Cost written into the transcript's ``cost-state`` record,
        e.g. ``1.25``.
    :param restored: Whether the process reported that cost back, or ``None``
        until its first non-zero statusLine cost is seen.
    """

    claude_session_id: str
    cost_usd: float
    restored: bool | None = None


def record_resume_cost_baseline(
    bridge_dir: Path, *, claude_session_id: str, cost_usd: float
) -> None:
    """
    Record the cost a cold resume seeds into the next Claude process.

    Also removes the previous process's statusLine snapshot, so the first
    cost the forwarder reads comes from the resumed process.

    :param bridge_dir: Bridge directory shared with the forwarder.
    :param claude_session_id: Claude session id passed to ``--resume``, e.g.
        ``"02857840-6362-408f-b41f-309e396ed7c6"``.
    :param cost_usd: Cost written into the ``cost-state`` record, e.g.
        ``1.25``.
    :raises OSError: When the snapshot can't be removed or the record written.
    :raises RuntimeError: When the bridge dir fails its ownership check.
    """
    for name in (_CONTEXT_FILE, CONTEXT_RAW_FILE):
        with contextlib.suppress(FileNotFoundError):
            (bridge_dir / name).unlink()
    write_resume_cost_baseline(
        bridge_dir,
        ResumeCostBaseline(claude_session_id=claude_session_id, cost_usd=cost_usd),
    )


def write_resume_cost_baseline(bridge_dir: Path, baseline: ResumeCostBaseline) -> None:
    """
    Persist *baseline*, so a restarted forwarder keeps its restore decision.

    :param bridge_dir: Bridge directory shared with the forwarder.
    :param baseline: Baseline to store.
    :raises OSError: When the record can't be written.
    :raises RuntimeError: When the bridge dir fails its ownership check.
    """
    _write_json_file(
        bridge_dir / _RESUME_COST_BASELINE_FILE,
        {
            "claude_session_id": baseline.claude_session_id,
            "cost_usd": baseline.cost_usd,
            "restored": baseline.restored,
        },
    )


def clear_resume_cost_baseline(bridge_dir: Path) -> None:
    """
    Forget any seeded cost, e.g. before a launch that seeds none.

    :param bridge_dir: Bridge directory shared with the forwarder.
    :raises OSError: When an existing record can't be removed.
    """
    with contextlib.suppress(FileNotFoundError):
        (bridge_dir / _RESUME_COST_BASELINE_FILE).unlink()


def read_resume_cost_baseline(bridge_dir: Path) -> ResumeCostBaseline | None:
    """
    Read the cost the last cold resume seeded into Claude.

    :param bridge_dir: Bridge directory shared with the forwarder.
    :returns: The baseline, or ``None`` when absent or malformed.
    :raises OSError: When an existing record can't be read.
    """
    payload = _read_json_file(bridge_dir / _RESUME_COST_BASELINE_FILE)
    claude_session_id = payload.get("claude_session_id")
    cost_usd = payload.get("cost_usd")
    restored = payload.get("restored")
    if not isinstance(claude_session_id, str) or not claude_session_id:
        return None
    if isinstance(cost_usd, bool) or not isinstance(cost_usd, (int, float)):
        return None
    try:
        cost = float(cost_usd)
    except OverflowError:  # an integer too large for a float
        return None
    if not math.isfinite(cost) or cost <= 0:
        return None
    if restored is not None and not isinstance(restored, bool):
        return None
    return ResumeCostBaseline(
        claude_session_id=claude_session_id, cost_usd=cost, restored=restored
    )


def read_user_status_line_command() -> str | None:
    """
    Return the user's globally-configured statusLine shell command, if any.

    We override Claude Code's statusLine in our per-session ``--settings``
    to capture ``context_window`` stdin. To avoid breaking the user's
    pre-existing status bar (typically claude-hud), the wrapper chains
    to whatever they had configured globally.

    :returns: The command string from
        ``~/.claude/settings.json``'s ``statusLine.command``, or
        ``None`` when no global statusLine is configured / readable.
    """
    try:
        raw = _USER_CLAUDE_SETTINGS_PATH.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    status_line = parsed.get("statusLine")
    if not isinstance(status_line, dict):
        return None
    command = status_line.get("command")
    if isinstance(command, str) and command.strip():
        return command
    return None


def read_user_effort_level() -> str | None:
    """
    Return the user's configured Claude Code effort level, if any.

    Read client-side from ``effortLevel`` in ``~/.claude/settings.json`` —
    the level the wrapped ``claude`` runs at when no ``--effort`` is passed.

    :returns: A recognized effort, e.g. ``"medium"``; ``None`` when unset,
        unreadable, or not a valid Claude effort (fail-soft, never blocks launch).
    """
    try:
        raw = _USER_CLAUDE_SETTINGS_PATH.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    effort = parsed.get("effortLevel")
    if isinstance(effort, str) and effort in CLAUDE_EFFORTS:
        return effort
    return None


def resolve_launch_effort_level(claude_args: tuple[str, ...]) -> str | None:
    """
    Return the effort the wrapped ``claude`` will run at for ``claude_args``.

    The last ``--effort`` with a value wins if it names a valid effort; after a
    later empty or flag-like ``--effort``, Claude falls back to that same effort
    via the invocation ``effortLevel`` from :func:`augment_claude_args`.
    Otherwise fall back to :func:`read_user_effort_level`.

    :param claude_args: Pass-through Claude CLI args, e.g.
        ``("--effort", "xhigh")``.
    :returns: A recognized effort, e.g. ``"xhigh"``; ``None`` when neither
        the args nor ``~/.claude/settings.json`` carry a valid one.
    """
    return _launch_effort_arg(claude_args) or read_user_effort_level()


def _usage_from_transcript_entry(entry: _JsonObject) -> dict[str, int] | None:
    """
    Extract token-usage from one Claude assistant transcript entry.

    ``context_tokens`` is ``input + cache_creation + cache_read`` — the
    bytes that will reappear in the next call's prompt. Output tokens
    are reported separately since they don't shift the prompt forward.

    :param entry: One decoded transcript JSONL record.
    :returns: ``{"context_tokens", "input_tokens", "output_tokens"}``
        when the record is an assistant entry with usage; ``None``
        otherwise.
    """
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None
    input_tokens = usage.get("input_tokens")
    output_tokens = usage.get("output_tokens")
    cache_creation = usage.get("cache_creation_input_tokens")
    cache_read = usage.get("cache_read_input_tokens")
    if not isinstance(input_tokens, int):
        return None
    if not isinstance(output_tokens, int):
        output_tokens = 0
    cc = cache_creation if isinstance(cache_creation, int) else 0
    cr = cache_read if isinstance(cache_read, int) else 0
    result: dict[str, int] = {
        "context_tokens": input_tokens + cc + cr,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }
    if cc:
        result["cache_creation_input_tokens"] = cc
    if cr:
        result["cache_read_input_tokens"] = cr
    return result


def _assistant_text_from_transcript_line(line: str) -> str | None:
    """
    Extract assistant text from one Claude transcript JSONL line.

    :param line: Raw JSONL record.
    :returns: Assistant text, or ``None`` when the record is not an
        assistant text message.
    """
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(entry, dict):
        return None
    message = entry.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "".join(parts) or None


def _transcript_items_from_entry(
    entry: _JsonObject,
    *,
    line_number: int,
    record_offset: int | None = None,
    agent_name: str,
    current_response_id: str | None,
    settled_response_id: str | None = None,
    pending_settled_response_id: str | None = None,
    pending_settled_at: float | None = None,
    include_sidechains: bool = False,
) -> tuple[str | None, list[ClaudeTranscriptItem]]:
    """
    Convert one Claude transcript entry into Omnigent conversation items.

    :param entry: Decoded JSON object from one transcript line.
    :param line_number: One-based transcript line number.
    :param record_offset: Byte offset where the transcript record
        starts. Used for stable fallback source ids when Claude omits
        ``uuid`` and ``requestId``.
    :param agent_name: Agent/model name for assistant/tool items.
    :param current_response_id: Response id for the active Claude
        assistant turn, if a previous poll already started one.
    :param include_sidechains: When ``False`` (the default) any record
        with ``isSidechain: true`` is dropped — that's the right
        behavior when reading the parent's main transcript, where
        sub-agent records are inlined as sidechains and must not
        appear in the parent's Omnigent conversation. When ``True`` the
        flag is ignored — required when reading a sub-agent's own
        ``agent-<id>.jsonl`` (every record there is a sidechain by
        definition) so the sub-agent's items reach the child AP
        conversation. Caller is responsible for matching the flag to
        the file shape.
    :returns: Updated active response id and parsed items.
    """
    if not include_sidechains and entry.get("isSidechain") is True:
        return current_response_id, []
    if entry.get("type") == "attachment":
        response_id, items = _attachment_transcript_items_from_entry(
            entry,
            line_number=line_number,
            record_offset=record_offset,
            current_response_id=current_response_id,
        )
        marker = _peer_message_wake_marker(
            entry,
            line_number,
            record_offset,
            current_response_id,
            settled_response_id,
            pending_settled_response_id,
            pending_settled_at,
        )
        return (marker.response_id, [marker, *items]) if marker else (response_id, items)
    if entry.get("subtype") == "local_command":
        return _local_command_transcript_items_from_entry(
            entry,
            line_number=line_number,
            record_offset=record_offset,
            agent_name=agent_name,
            current_response_id=current_response_id,
        )
    if (blocked := hook_blocked_prompt(entry)) is not None:
        # A blocked prompt neither starts nor ends a turn.
        return current_response_id, _blocked_agent_message_items(
            entry, *blocked, line_number=line_number, record_offset=record_offset
        )
    # Only ``user``/``assistant`` records are conversation turns. Other typed
    # records can carry a ``message`` too, e.g. ``api-request-blob`` copies of
    # API requests that include injected ``<system-reminder>`` context.
    entry_type = entry.get("type")
    if isinstance(entry_type, str) and entry_type not in ("user", "assistant"):
        return current_response_id, []
    message = entry.get("message")
    if not isinstance(message, dict):
        return current_response_id, []
    role = message.get("role")
    if role == "user":
        response_id, items = _user_transcript_items_from_entry(
            entry,
            line_number=line_number,
            record_offset=record_offset,
            agent_name=agent_name,
            current_response_id=current_response_id,
        )
        marker = _peer_message_wake_marker(
            entry,
            line_number,
            record_offset,
            current_response_id,
            settled_response_id,
            pending_settled_response_id,
            pending_settled_at,
        )
        return (marker.response_id, [marker, *items]) if marker else (response_id, items)
    if role == "assistant":
        return _assistant_transcript_items_from_entry(
            entry,
            line_number=line_number,
            record_offset=record_offset,
            agent_name=agent_name,
            current_response_id=current_response_id,
            settled_response_id=settled_response_id,
        )
    return current_response_id, []


def _attachment_transcript_items_from_entry(
    entry: _JsonObject,
    *,
    line_number: int,
    record_offset: int | None,
    current_response_id: str | None,
) -> tuple[str | None, list[ClaudeTranscriptItem]]:
    """
    Parse user-visible Claude attachment transcript entries.

    Claude records prompts typed while an assistant turn is busy as
    ``attachment.type == "queued_command"`` rather than a normal
    ``role=user`` message. Treat prompt-mode queued commands as user
    messages so interruption inputs such as ``"STOP"`` appear in the
    Omnigent transcript and reset the active assistant response.

    :param entry: Decoded Claude transcript record.
    :param line_number: One-based transcript line number.
    :param record_offset: Byte offset where the transcript record
        starts, or ``None`` for legacy line-cursor reads.
    :param current_response_id: Response id for the active assistant
        turn. Ignored attachment metadata preserves this value.
    :returns: Updated active response id and parsed items.
    """
    attachment = entry.get("attachment")
    if not isinstance(attachment, dict):
        return current_response_id, []
    if attachment.get("type") != "queued_command":
        return current_response_id, []
    prompt = attachment.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        return current_response_id, []
    return_id = _subagent_handback_id(attachment.get("origin"))
    if return_id is not None or _is_task_completion_text(prompt):
        source_key = _transcript_source_key(entry, line_number, record_offset)
        return current_response_id, [
            ClaudeTranscriptItem(
                source_id=_source_id(source_key, 0, "message"),
                item_type="message",
                data={
                    "role": "user",
                    "is_meta": True,
                    "content": [{"type": "input_text", "text": prompt}],
                },
                response_id=_response_id_from_source(source_key),
                subagent_return_id=return_id,
            )
        ]
    if attachment.get("commandMode") != "prompt":
        return current_response_id, []
    if attachment.get("isMeta") is True:
        return current_response_id, []
    origin = attachment.get("origin")
    if _is_trusted_agent_notification_text(prompt, origin=origin) or _is_system_reminder_text(
        prompt, origin=origin
    ):
        return current_response_id, []
    source_key = _transcript_source_key(entry, line_number, record_offset)
    item = ClaudeTranscriptItem(
        source_id=_source_id(source_key, 0, "message"),
        item_type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": _unwrap_pasted_content_markers(prompt)}],
        },
        response_id=_response_id_from_source(source_key),
        agent_message_candidate=_is_agent_notification_text(
            _unwrap_pasted_content_markers(prompt)
        ),
    )
    return None, [item]


# Claude Code writes this frame line at column zero and indents the report.
_SUBAGENT_HANDBACK_HEADER_RE = re.compile(r"^\[Subagent hand-back\] ", re.MULTILINE)
_AGENT_MESSAGE_SENDER_RE = re.compile(
    r'\A<(?:agent-message\s[^>]*\bfrom|teammate-message\s[^>]*\bteammate_id)="([^"]+)"'
)
_AGENT_MESSAGE_TAG_RES = {
    name: re.compile(rf"<(/?){name}[\s>]") for name in ("agent-message", "teammate-message")
}
AGENT_MESSAGE_BLOCKED_BY_HOOK_CODE = "native_agent_message_blocked_by_hook"


def _leading_agent_message(text: str, *, outermost: bool) -> tuple[str, str, str] | None:
    """
    Split a leading delivery from another agent into its sender, text, and what follows.

    :param text: Text that starts with a delivery envelope.
    :param outermost: End at the last closing tag instead of the matching one.
    :returns: The sender, the delivered text, and the text after the delivery, or
        ``None`` when ``text`` does not start with a complete delivery.
    """
    opening = _AGENT_MESSAGE_SENDER_RE.match(text)
    tag_end = text.find(">", opening.end()) if opening is not None else -1
    if opening is None or tag_end < 0:
        return None
    name = "agent-message" if text.startswith("<agent-message") else "teammate-message"
    if outermost:
        content, found, rest = text[tag_end + 1 :].rpartition(f"</{name}>")
        return (opening.group(1), content, rest) if found else None
    depth = 1
    for tag in _AGENT_MESSAGE_TAG_RES[name].finditer(text, tag_end + 1):
        depth += -1 if tag.group(1) else 1
        if depth == 0:
            return opening.group(1), text[tag_end + 1 : tag.start()], text[tag.end() :]
    return None


def _agent_message_deliveries(prompt: str) -> list[tuple[str, str]]:
    """
    Split a prompt of deliveries from other agents into each sender and its text.

    Each delivery ends at its matching closing tag, so balanced markup quoted inside
    it neither ends it nor names a sender. With unbalanced quoted markup, the prompt
    is one delivery that ends at the last closing tag.

    :param prompt: Prompt text, e.g. ``'<agent-message from="worker">Done</agent-message>'``.
    :returns: Each sender and its delivered text; empty for any other prompt.
    """
    body, wrapped = _strip_teammate_message_prefix(prompt)

    def is_end(remainder: str) -> bool:
        remainder = remainder.strip()
        return not remainder or (wrapped and remainder.startswith(_TEAMMATE_DELIVERY_GUIDANCE))

    deliveries: list[tuple[str, str]] = []
    rest = body
    while (delivery := _leading_agent_message(rest, outermost=False)) is not None:
        sender, text, rest = delivery
        deliveries.append((sender, text))
        rest = rest.lstrip()
        if is_end(rest):
            return deliveries
    outer = _leading_agent_message(body, outermost=True)
    return [(outer[0], outer[1])] if outer is not None and is_end(outer[2]) else []


def _blocked_agent_message_items(
    entry: _JsonObject,
    reason: str,
    prompt: str,
    *,
    line_number: int,
    record_offset: int | None,
) -> list[ClaudeTranscriptItem]:
    """
    Report another agent's message that a ``UserPromptSubmit`` hook blocked.

    Claude Code records the block only as a ``system`` notice, and tells a
    handing-back subagent its report was delivered, so nothing else shows the
    loss. The blocked text is not repeated: the hook flagged it.

    :param entry: Claude ``system`` record of the blocked prompt.
    :param reason: The hook's reason, e.g. ``"Secret detected"``.
    :param prompt: The original prompt, e.g. ``'<agent-message from="worker">…'``.
    :param line_number: One-based transcript line number.
    :param record_offset: Byte offset where the transcript record
        starts, or ``None`` for legacy line-cursor reads.
    :returns: One error item per blocked delivery; none for any other prompt.
    """
    source_key = _transcript_source_key(entry, line_number, record_offset)
    items: list[ClaudeTranscriptItem] = []
    for index, (sender, text) in enumerate(_agent_message_deliveries(prompt)):
        if _SUBAGENT_HANDBACK_HEADER_RE.search(text) is not None:
            title = "A hook blocked a subagent's report"
            message = (
                f'A UserPromptSubmit hook blocked the report from subagent "{sender}", so the '
                "agent never received it, although Claude Code reported it as delivered."
            )
        else:
            title = "A hook blocked a message from another agent"
            message = (
                f'A UserPromptSubmit hook blocked a message from agent "{sender}", so the '
                "agent never received it."
            )
        if reason.strip():
            message = f"{message}\n\nHook reason: {reason.strip()}"
        items.append(
            ClaudeTranscriptItem(
                source_id=_source_id(source_key, index, "error"),
                item_type="error",
                data={
                    "source": "harness",
                    "code": AGENT_MESSAGE_BLOCKED_BY_HOOK_CODE,
                    "title": title,
                    "message": message,
                },
                response_id=_response_id_from_source(source_key),
            )
        )
    return items


# Slash-command marker handling. Claude Code's embedded TUI emits
# multiple ``role=user`` records per operator action: a ``<command-
# name>`` echo, a sibling ``isMeta=true`` ``<local-command-caveat>``,
# a follow-up ``<local-command-stdout>`` (and friends), plus
# ``<bash-*>`` records when the operator types ``!cmd``. All are
# CLI scaffolding, not user-typed content — rendering any of them as
# a user bubble shows raw markup to a web viewer.
# Today: drop isMeta + every CLI-scaffolding-prefixed record; for
# ``<command-name>`` records also surface Skills as ``slash_command``
# items. The original blanket drop was reverted because it
# hid Skills; we keep the broad scaffolding filter and just
# selectively re-surface the Skill case.
_COMMAND_NAME_RE = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMMAND_ARGS_RE = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)
_COMMAND_STDOUT_RE = re.compile(r"<local-command-stdout>(.*?)</local-command-stdout>", re.DOTALL)
_BASH_INPUT_RE = re.compile(r"<bash-input>(.*?)</bash-input>", re.DOTALL)
_BASH_STDOUT_RE = re.compile(r"<bash-stdout>(.*?)</bash-stdout>", re.DOTALL)
_BASH_STDERR_RE = re.compile(r"<bash-stderr>(.*?)</bash-stderr>", re.DOTALL)
# Claude Code wraps text pasted into its TUI in these markers (the id repeats
# in the closing tag). Omnigent injects every web-UI message as one bracketed
# paste (see ``inject_user_message``), so even a short typed line comes back
# wrapped; strip the wrapper when mirroring the user bubble. Distinct from
# ``_PASTED_PLACEHOLDER_PREFIX`` (the input-box draft glyph) — this is the
# transcript-side wrapper Claude persists and sends to the model.
_PASTED_CONTENT_RE = re.compile(
    r'<pasted_content id="[^"]*">(?P<inner>.*?)</pasted_content(?: id="[^"]*")?>',
    re.DOTALL,
)


def _unwrap_pasted_content_markers(text: str) -> str:
    """
    Strip Claude Code's ``<pasted_content id=…>`` wrappers from user text.

    Claude wraps bracketed-paste input as
    ``<pasted_content id="x">\\n…\\n</pasted_content id="x">`` and prefixes the
    block with a blank line. Omnigent delivers every web-UI message as a
    bracketed paste, so the markers otherwise leak into the mirrored chat even
    for a plainly typed line. Each block is replaced by its body — dropping the
    single newline the wrapper adds on each side — and the blank lines it
    introduced around the block are trimmed. Text with no marker (or a
    malformed one that never matches) is returned unchanged.

    :param text: Raw user text from a Claude transcript record.
    :returns: The text with any paste wrappers removed.
    """
    if "<pasted_content" not in text:
        return text

    def _strip_block(match: re.Match[str]) -> str:
        return match.group("inner").removeprefix("\n").removesuffix("\n")

    unwrapped = _PASTED_CONTENT_RE.sub(_strip_block, text)
    if unwrapped == text:
        return text
    return unwrapped.strip("\n")


_TASK_NOTIFICATION_REQUIRED_MARKERS: tuple[str, ...] = (
    "<task-notification>",
    "<task-id>",
    "</task-notification>",
)
_SYSTEM_REMINDER_BLOCK_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_TEAMMATE_MESSAGE_RE = re.compile(
    r'(?:<teammate-message\s+[^>]*\bteammate_id="[^"]+"[^>]*>.*?</teammate-message>'
    r'|<agent-message\s+[^>]*\bfrom="[^"]+"[^>]*>.*?</agent-message>)',
    re.DOTALL,
)
_TEAMMATE_MESSAGE_PREFIXES = (
    "Another Claude session sent a message:\n",
    "Another Claude session sent a message while you were working:\n",
    "A peer session sent a message while you were working:\n",
)
_TEAMMATE_DELIVERY_GUIDANCE = (
    "This came from another Claude session — not typed by your user,",
    'That "other Claude session" is an agent working inside this same session —',
)

# Substrings Claude Code writes to a ``/compact`` command's
# ``<local-command-stdout>`` when it declines to compact (context too small
# to summarize). Claude fires the ``PreCompact`` hook — which raises the web
# "Compacting conversation…" spinner — BEFORE deciding there's nothing to do,
# then aborts without any ``isCompactSummary`` / ``SessionStart
# source=compact`` completion signal, so the spinner is stranded. Matched
# case-insensitively so the forwarder can dismiss the spinner.
_COMPACT_NOOP_STDOUT_MARKERS: tuple[str, ...] = (
    # Observed refusal text.
    "not enough messages to compact",
    # Defensive variant against wording drift.
    "nothing to compact",
)


def _dedupe_compact_noop_echo(
    items: list[ClaudeTranscriptItem],
) -> list[ClaudeTranscriptItem]:
    """
    Drop the bare ``/compact`` echo when its refusal item is in the same batch.

    Claude records a declined ``/compact`` as two records: the command echo
    (a ``slash_command`` item with no output) and a standalone stdout record
    (surfaced as the ``is_compact_noop`` item carrying the refusal text). They
    are written together and normally read in one poll, so rendering both
    yields two "Command compact" bubbles. Keep only the refusal item — it
    carries the message — so the web shows a single bubble like the terminal.

    :param items: Items parsed from one read batch, in order.
    :returns: The items with any redundant bare ``/compact`` echo removed;
        unchanged when the batch holds no ``is_compact_noop`` item.
    """
    if not any(item.is_compact_noop for item in items):
        return items
    return [
        item
        for item in items
        if not (
            not item.is_compact_noop
            and item.item_type == "slash_command"
            and item.data.get("name") == "compact"
            and not item.data.get("output")
        )
    ]


def _compact_noop_stdout(content: str) -> str | None:
    """
    Return the ``/compact`` "nothing to compact" refusal text, if this is one.

    :param content: Raw ``local_command`` record ``content``, expected to hold a
        ``<local-command-stdout>`` block.
    :returns: The stdout text (e.g. "Not enough messages to compact.") when it
        matches a known compact-refusal marker, else ``None``.
    """
    stdout_match = _COMMAND_STDOUT_RE.search(content)
    if stdout_match is None:
        return None
    stdout = stdout_match.group(1)
    if any(marker in stdout.lower() for marker in _COMPACT_NOOP_STDOUT_MARKERS):
        return stdout.strip()
    return None


# Markers that prefix a ``role=user`` record produced by Claude
# Code's CLI scaffolding (not user-typed content). ``<command-
# name>`` is handled separately by the slash-command parser;
# ``<bash-*>`` records are handled separately as ``terminal_command``
# items; the rest must always drop.
_CLI_SCAFFOLDING_MARKERS: tuple[str, ...] = (
    "<command-message>",
    "<command-args>",
    "<local-command-caveat>",
    "<local-command-stdout>",
    "<local-command-stderr>",
)

# Claude Code's CLI built-ins (no leading ``/``). Each name is
# classified as either:
#
# - DROPPED — pure UI affordances (``/help``, ``/login``) and local
#   config (``/permissions``, ``/add-dir``). No conversation-visible
#   effect; surfacing them in the web UI is noise. This includes the
#   panels (``/export``, ``/usage``) that leave no transcript record, so a
#   web message that opens one would never be confirmed delivered.
# - SURFACED — commands that change the next turn's behavior or the
#   conversation state (``/effort high``, ``/clear``, ``/compact``,
#   ``/goal``, ``/model``, ``/ultrareview``). A web observer needs to see these,
#   otherwise the next assistant turn appears to shift unprompted.
#
# Unknown names fall through to the Skill branch — a safer default
# than silently hiding them.
_CLAUDE_CLI_DROPPED_COMMANDS: frozenset[str] = frozenset(
    {
        "add-dir",
        "agents",
        "bug",
        "config",
        "cost",
        "doctor",
        "exit",
        "export",
        "fast",
        "feedback",
        "help",
        "hooks",
        "ide",
        "login",
        "logout",
        "mcp",
        "memory",
        "mobile",
        "onboarding",
        "permissions",
        "plugin",
        "quiet",
        "quit",
        "release-notes",
        "resume",
        "rewind",
        "sandbox",
        "save",
        "skills",
        "stats",
        "status",
        "tasks",
        "terminal-setup",
        "theme",
        "upgrade",
        "usage",
        "verbose",
    }
)
_CLAUDE_CLI_SURFACED_COMMANDS: frozenset[str] = frozenset(
    {
        "clear",
        "compact",
        "effort",
        "goal",
        "model",
        "ultrareview",
    }
)

# Slash commands that Omnigent lets a user type directly into the native
# Claude Code terminal. Anything not in this set or not a skill is sent
# as plain text so Claude Code's TUI does not enter an unsupported state
# (menu, login prompt, exit, etc.) that Omnigent cannot drive.
_CLAUDE_NATIVE_ALLOWED_USER_SLASH_COMMANDS: frozenset[str] = (
    _CLAUDE_CLI_SURFACED_COMMANDS | frozenset({"branch", "fork"})
)


def _first_slash_command_name(content: str) -> str | None:
    """
    Return the name of a leading ``/<name>`` slash command, if any.

    Leading whitespace is ignored; the command ends at the first
    whitespace character. Returns ``None`` when the content does not
    begin with a slash command.
    """
    stripped = content.lstrip()
    if not stripped.startswith("/"):
        return None
    remainder = stripped[1:]
    match = re.match(r"(\S+)", remainder)
    if not match:
        return None
    return match.group(1)


def _escape_slash_command_text(content: str) -> str:
    """
    Return *content* escaped so it is treated as plain user text.

    Inserts a space immediately before the leading slash. Claude Code sees
    a non-slash first character, so the input is submitted as a regular
    message, while the user still sees their original slash. An invisible
    prefix does not work: Claude Code strips invisible characters before
    it parses the command.
    """
    match = re.match(r"^(\s*)(/)(.*)$", content, re.DOTALL)
    if not match:
        return content
    return f"{match.group(1)} {match.group(2)}{match.group(3)}"


def _escape_unsupported_slash_command(content: str) -> str:
    """
    Escape built-in UI slash commands that Omnigent cannot drive.

    If the message starts with a known dropped Claude Code command
    (e.g. ``/help``, ``/exit``), escapes it so Claude treats it as
    regular text. Allowed commands (``/clear``, ``/model``, ``/fork``,
    skills, etc.) pass through unchanged.
    """
    name = _first_slash_command_name(content)
    if name is None:
        return content
    if name in _CLAUDE_NATIVE_ALLOWED_USER_SLASH_COMMANDS:
        return content
    if name not in _CLAUDE_CLI_DROPPED_COMMANDS:
        # Unknown name: likely a skill; let Claude Code handle it.
        return content
    return _escape_slash_command_text(content)


def is_passthrough_slash_command(content: str) -> bool:
    """
    Return whether the bridge hands *content* to Claude Code as a slash command.

    That's an allowed built-in, or an unknown name that may be a skill (``/btw``
    included). Known-dropped commands are escaped to plain text instead.

    :param content: User text from the Omnigent web UI.
    :returns: ``True`` when :func:`_escape_unsupported_slash_command` keeps it verbatim.
    """
    name = _first_slash_command_name(content)
    return name is not None and (
        name in _CLAUDE_NATIVE_ALLOWED_USER_SLASH_COMMANDS
        or name not in _CLAUDE_CLI_DROPPED_COMMANDS
    )


def is_auth_slash_command(content: str) -> bool:
    """
    Return whether *content* is Claude Code's ``/login`` or ``/logout``.

    Both sit in :data:`_CLAUDE_CLI_DROPPED_COMMANDS`, so
    :func:`_escape_unsupported_slash_command` hands them to Claude Code
    as plain text and the CLI answers them as an ordinary prompt. On the
    expired login these commands exist to fix, that answer is "Login
    expired · Please run /login" — the very instruction the user just
    tried to follow. Callers use this to short-circuit the turn with a
    remedy that works from outside the TUI (``omni setup`` on the host).

    :param content: Raw user message text.
    :returns: ``True`` for a leading ``/login`` or ``/logout``.
    """
    return _first_slash_command_name(content) in {"login", "logout"}


def _passthrough_slash_command_name(content: str) -> str | None:
    """
    Name the leading slash command that passes through as a *guessed* skill.

    Returns the command name only when :func:`_escape_unsupported_slash_command`
    forwards *content* verbatim on the "unknown name: likely a skill"
    assumption — the one case where Claude Code may reject the whole
    message ("Unknown command: /<name>") instead of running it. Allowed
    commands and known-dropped (escaped) commands return ``None``: their
    outcome is already decided bridge-side.

    :param content: User text from the Omnigent web UI.
    :returns: The unvalidated command name, e.g. ``"my-skill"``, or
        ``None`` when no rejection watch is needed.
    """
    name = _first_slash_command_name(content)
    if name is None:
        return None
    if name in _CLAUDE_NATIVE_ALLOWED_USER_SLASH_COMMANDS:
        return None
    if name in _CLAUDE_CLI_DROPPED_COMMANDS:
        return None
    return name


def _skill_command_paste_parts(text: str) -> tuple[str, str] | None:
    r"""
    Split a guessed skill command into its ``/name `` and its arguments, pasted separately.

    Claude Code collapses a paste with three or more line breaks, or a long
    one, into a ``[Pasted text #N]`` placeholder, then sends the whole draft
    as plain text and the skill never runs. Pasted after the typed command,
    only the arguments collapse.

    :param text: Text about to be pasted, e.g. ``"/setup-project Triage\nescalations"``.
    :returns: ``("/setup-project ", "Triage\nescalations")``, the whitespace
        after the name becoming one space; ``None`` when *text* is not a
        guessed skill command (see :func:`_passthrough_slash_command_name`)
        with arguments.
    """
    match = re.match(r"(/\S+)\s+(\S.*)", text, re.DOTALL)
    if match is None or _passthrough_slash_command_name(text) is None:
        return None
    if not _submit_needle(match.group(2)):
        return None
    return f"{match.group(1)} ", match.group(2)


@dataclass(frozen=True)
class _SlashCommandPayload:
    """
    Parsed content of a slash-command ``role=user`` transcript record.

    :param name: Command name with leading ``/`` stripped, e.g.
        ``"dev-productivity:simplify"``.
    :param arguments: Verbatim ``<command-args>`` text; empty when none.
    :param output: Verbatim ``<local-command-stdout>`` text, or ``None``.
    """

    name: str
    arguments: str
    output: str | None


def _parse_slash_command_record(content: str) -> _SlashCommandPayload | None:
    """
    Parse a Claude Code slash-command marker blob.

    Returns ``None`` on a missing/empty/unclosed ``<command-name>``
    tag rather than raising — a single corrupt JSONL line must not
    kill the transcript poll loop.

    :param content: ``message.content`` string from a ``role=user``
        Claude Code JSONL record.
    :returns: Parsed payload, or ``None`` when no name could be
        extracted.
    """
    name_match = _COMMAND_NAME_RE.search(content)
    if name_match is None:
        return None
    raw_name = name_match.group(1).strip()
    if not raw_name:
        return None
    # Strip leading ``/`` so renderers can add their own prefix without double-rendering.
    name = raw_name.lstrip("/")
    if not name:
        return None
    args_match = _COMMAND_ARGS_RE.search(content)
    arguments = args_match.group(1).strip() if args_match else ""
    stdout_match = _COMMAND_STDOUT_RE.search(content)
    output = stdout_match.group(1) if stdout_match else None
    return _SlashCommandPayload(name=name, arguments=arguments, output=output)


def _is_slash_command_echo(content: str) -> bool:
    """
    Whether *content* is Claude Code's own slash-command echo markup.

    Claude writes the echo with ``<command-name>`` first, or with
    ``<command-message>`` first for skills invoked with arguments. Command
    tags appearing later — inside shell output, command stdout, or user
    prose — are not an echo.

    :param content: Raw transcript record content.
    :returns: ``True`` when the content begins with a command tag.
    """
    return content.lstrip().startswith(("<command-name>", "<command-message>"))


def _slash_command_item_from_echo(
    content: str,
    *,
    source_key: str,
    agent_name: str,
    response_id: str,
) -> ClaudeTranscriptItem | None:
    """
    Build the ``slash_command`` item for a Claude slash-command echo.

    :param content: Echo markup accepted by :func:`_is_slash_command_echo`.
    :param source_key: Base transcript record key used for the source id.
    :param agent_name: Agent/model name attributed to the invocation.
    :param response_id: Response id that opens the command's turn.
    :returns: The item, or ``None`` for unparseable markup and UI-only
        built-ins that are never surfaced.
    """
    payload = _parse_slash_command_record(content)
    if payload is None or payload.name in _CLAUDE_CLI_DROPPED_COMMANDS:
        return None
    data: _JsonObject = {
        "agent": agent_name,
        "kind": "command" if payload.name in _CLAUDE_CLI_SURFACED_COMMANDS else "skill",
        "name": payload.name,
        "arguments": payload.arguments,
    }
    if payload.output is not None:
        data["output"] = payload.output
    return ClaudeTranscriptItem(
        source_id=_source_id(source_key, 0, "slash_command"),
        item_type="slash_command",
        data=data,
        response_id=response_id,
    )


def _is_trusted_agent_notification_text(text: str, *, origin: object = None) -> bool:
    """Honor native peer provenance and the existing task-notification boundary."""
    if isinstance(origin, dict) and origin.get("kind") == "peer":
        return True
    stripped = text.lstrip()
    return stripped.startswith("<task-notification>") and all(
        marker in stripped for marker in _TASK_NOTIFICATION_REQUIRED_MARKERS
    )


def _is_system_reminder_text(text: str, *, origin: object = None) -> bool:
    """Recognize Claude-injected reminder blocks, which Claude's own UI never shows."""
    if isinstance(origin, dict) and origin.get("kind") == "human":
        return False
    return (
        text.lstrip().startswith("<system-reminder>")
        and not _SYSTEM_REMINDER_BLOCK_RE.sub("", text).strip()
    )


def _peer_message_wake_marker(
    entry: _JsonObject,
    line_number: int,
    record_offset: int | None,
    current_response_id: str | None,
    settled_response_id: str | None,
    pending_settled_response_id: str | None,
    pending_settled_at: float | None,
) -> ClaudeTranscriptItem | None:
    """Label a peer input after a stopped turn without exposing its hidden context."""
    if current_response_id is None or current_response_id not in (
        settled_response_id,
        pending_settled_response_id,
    ):
        return None
    if current_response_id != settled_response_id:
        timestamp = _transcript_timestamp(entry.get("timestamp"))
        if pending_settled_at is None or timestamp is None or timestamp <= pending_settled_at:
            return None
    if entry.get("isCompactSummary") is True:
        return None
    if entry.get("type") == "attachment":
        metadata = entry.get("attachment")
        if not isinstance(metadata, dict) or metadata.get("type") != "queued_command":
            return None
        content = metadata.get("prompt")
        if not isinstance(content, str) or (
            metadata.get("commandMode") != "prompt"
            and _subagent_handback_id(metadata.get("origin")) is None
            and not _is_task_completion_text(content)
        ):
            return None
    else:
        metadata = entry
        message = entry.get("message")
        content = message.get("content") if isinstance(message, dict) else None
    texts = (
        [content]
        if isinstance(content, str)
        else [
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        if isinstance(content, list)
        else []
    )
    if not texts or not any(text.strip() for text in texts):
        return None
    origin = metadata.get("origin")
    peer_origin = isinstance(origin, dict) and origin.get("kind") == "peer"
    meta_peer_envelope = metadata.get("isMeta") is True and all(
        not text.lstrip().startswith("<task-notification>") and _is_agent_notification_text(text)
        for text in texts
    )
    if not peer_origin and not meta_peer_envelope:
        return None
    source_key = _transcript_source_key(entry, line_number, record_offset)
    return ClaudeTranscriptItem(
        source_id=_source_id(source_key, 0, PEER_MESSAGE_WAKE_KIND),
        item_type="message",
        data={
            "role": "user",
            "is_meta": True,
            "content": [{"type": "input_text", "text": PEER_MESSAGE_WAKE_TEXT}],
        },
        response_id=_response_id_from_source(source_key),
    )


def _strip_teammate_message_prefix(text: str) -> tuple[str, bool]:
    """Drop Claude's peer-delivery preamble and report whether one was present."""
    stripped = text.lstrip()
    for prefix in _TEAMMATE_MESSAGE_PREFIXES:
        if stripped.startswith(prefix):
            return stripped[len(prefix) :].lstrip(), True
    return stripped, False


def _is_agent_notification_text(text: str) -> bool:
    """Recognize possible agent context; text alone does not prove its origin."""
    if _is_trusted_agent_notification_text(text):
        return True
    stripped, wrapped = _strip_teammate_message_prefix(text)
    if _TEAMMATE_MESSAGE_RE.match(stripped) is None:
        return False
    while match := _TEAMMATE_MESSAGE_RE.match(stripped):
        stripped = stripped[match.end() :].lstrip()
        if not stripped:
            return True
    # Wrapped peer messages can append Claude's own explanatory guidance.
    return wrapped and stripped.startswith(_TEAMMATE_DELIVERY_GUIDANCE)


def _subagent_handback_id(origin: object) -> str | None:
    """Read Claude's explicit returned-result provenance, excluding teammate chatter."""
    if (
        not isinstance(origin, dict)
        or origin.get("kind") != "peer"
        or origin.get("handback") is not True
    ):
        return None
    task_id = origin.get("senderTaskId")
    return task_id if isinstance(task_id, str) and task_id else None


# Claude's transcript timestamps have millisecond resolution.
TRANSCRIPT_TIMESTAMP_RESOLUTION_S = 0.001


def stop_hook_feedback_cancels(feedback_at: float, stopped_at: float | None) -> bool:
    """
    Whether Stop hook feedback answers the Stop edge recorded at ``stopped_at``.

    Claude writes the feedback only after every Stop hook, Omnigent's included,
    has exited, so it follows its own Stop edge. Older feedback, e.g. history
    copied into a new transcript, belongs to an earlier Stop.

    :param feedback_at: Unix time of the feedback prompt.
    :param stopped_at: Unix time of the settle's Stop edge, ``None`` if unknown.
    :returns: ``True`` when the settle must be cancelled. An unknown edge, e.g. a
        settle persisted before Stop times were recorded, keeps its settle:
        dropping it would fold the next scheduled wake into the previous turn.
    """
    return stopped_at is not None and feedback_at + TRANSCRIPT_TIMESTAMP_RESOLUTION_S > stopped_at


def _stop_hook_feedback_at(entry: _JsonObject) -> float | None:
    """
    Time of the prompt Claude feeds back when a Stop hook blocks the stop.

    Written for exit code 2 and ``{"decision": "block"}`` alike, but not for a
    non-blocking hook error, which only lands in ``stop_hook_summary.hookErrors``.

    :param entry: Decoded Claude transcript record.
    :returns: The record's Unix time, or ``None`` for any other record. Without
        a timestamp the record cannot be ordered against Stop edges, so it is
        ignored as well.
    """
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    is_feedback = (
        entry.get("type") == "user"
        and entry.get("isMeta") is True
        and entry.get("isSidechain") is not True
        and isinstance(content, str)
        and content.startswith("Stop hook feedback:\n")
    )
    return _transcript_timestamp(entry.get("timestamp")) if is_feedback else None


def _is_task_completion_text(text: str) -> bool:
    return (
        text.lstrip().startswith("<task-notification>")
        and _is_agent_notification_text(text)
        and re.search(r"<status>\s*(?:completed|failed|cancelled|killed)\s*</status>", text)
        is not None
    )


def _local_command_transcript_items_from_entry(
    entry: _JsonObject,
    *,
    line_number: int,
    record_offset: int | None,
    agent_name: str,
    current_response_id: str | None,
) -> tuple[str | None, list[ClaudeTranscriptItem]]:
    """
    Parse a top-level Claude ``local_command`` transcript entry.

    Newer Claude Code builds can record shell-mode ``!cmd`` activity and
    slash-command echoes (e.g. ``/model``) as top-level transcript records
    with ``subtype="local_command"`` and a string ``content`` field instead
    of wrapping the same markup inside ``message.role=user``. Both are
    parsed exactly as their ``role=user`` counterparts; command stdout
    records stay hidden apart from the ``/compact`` refusal.

    :param entry: Decoded Claude transcript record.
    :param line_number: One-based transcript line number.
    :param record_offset: Byte offset where the transcript record
        starts, or ``None`` for legacy line-cursor reads.
    :param agent_name: Agent/model name stamped on surfaced items.
    :param current_response_id: Response id for an in-progress shell
        command group, if the input record was parsed in an earlier
        line.
    :returns: Updated active response id and parsed slash-command or
        terminal-command items.
    """
    content = entry.get("content")
    if not isinstance(content, str) or not content:
        return current_response_id, []
    source_key = _transcript_source_key(entry, line_number, record_offset)
    # A ``/compact`` refusal ("Not enough messages to compact.") lands as a
    # standalone ``local_command`` stdout record, separate from the
    # ``/compact`` command echo. Surface it as a ``slash_command`` item
    # carrying the refusal as ``output`` — so the web shows the same message
    # Claude did — and flag it so the forwarder also dismisses the stranded
    # "Compacting…" spinner.
    compact_noop = _compact_noop_stdout(content)
    if compact_noop is not None:
        return current_response_id, [
            ClaudeTranscriptItem(
                source_id=_source_id(source_key, 0, "compact_noop"),
                item_type="slash_command",
                data={
                    "agent": agent_name,
                    "kind": "command",
                    "name": "compact",
                    "arguments": "",
                    "output": compact_noop,
                },
                response_id=current_response_id or _response_id_from_source(source_key),
                is_compact_noop=True,
            )
        ]
    fallback_response_id = _response_id_from_source(source_key)
    if _is_slash_command_echo(content):
        item = _slash_command_item_from_echo(
            content,
            source_key=source_key,
            agent_name=agent_name,
            response_id=fallback_response_id,
        )
        if item is None:
            return current_response_id, []
        return fallback_response_id, [item]
    response_id = (
        fallback_response_id
        if _BASH_INPUT_RE.search(content) is not None
        else current_response_id or fallback_response_id
    )
    items = _terminal_command_items_from_content(
        content,
        source_key=source_key,
        response_id=response_id,
    )
    if not items:
        return current_response_id, []
    return response_id, items


def _terminal_command_items_from_content(
    content: str,
    *,
    source_key: str,
    response_id: str,
) -> list[ClaudeTranscriptItem]:
    """
    Parse Claude shell-mode markup into terminal-command items.

    Claude may emit shell input and output as separate records or as
    one record containing multiple ``<bash-*>`` tags. This helper
    emits at most one input item and one output item, preserving their
    order in the source record and giving both the same response id so
    the server transcript groups an invocation with its result.

    :param content: Transcript markup, e.g.
        ``"<bash-input>pwd</bash-input><bash-stdout>/tmp</bash-stdout>"``.
    :param source_key: Base transcript record key used to construct
        source ids, e.g. ``"rec_abc123"``.
    :param response_id: Synthetic response id for this terminal
        command group, e.g. ``"resp_claude_abc123"``.
    :returns: Parsed ``terminal_command`` items. Empty when no shell
        markers are present.
    """
    if not any(marker in content for marker in ("<bash-input>", "<bash-stdout>", "<bash-stderr>")):
        return []
    input_match = _BASH_INPUT_RE.search(content)
    stdout_match = _BASH_STDOUT_RE.search(content)
    stderr_match = _BASH_STDERR_RE.search(content)
    items: list[ClaudeTranscriptItem] = []
    item_index = 0
    if input_match is not None:
        items.append(
            ClaudeTranscriptItem(
                source_id=_source_id(source_key, item_index, "terminal_command"),
                item_type="terminal_command",
                data={"kind": "input", "input": input_match.group(1)},
                response_id=response_id,
            )
        )
        item_index += 1
    if stdout_match is not None or stderr_match is not None:
        items.append(
            ClaudeTranscriptItem(
                source_id=_source_id(source_key, item_index, "terminal_command"),
                item_type="terminal_command",
                data={
                    "kind": "output",
                    "stdout": stdout_match.group(1) if stdout_match is not None else None,
                    "stderr": stderr_match.group(1) if stderr_match is not None else None,
                },
                response_id=response_id,
            )
        )
    return items


def _user_transcript_items_from_entry(
    entry: _JsonObject,
    *,
    line_number: int,
    record_offset: int | None,
    agent_name: str,
    current_response_id: str | None,
) -> tuple[str | None, list[ClaudeTranscriptItem]]:
    """
    Parse a Claude ``role=user`` transcript entry.

    :param entry: Decoded Claude transcript record.
    :param line_number: One-based transcript line number.
    :param record_offset: Byte offset where the transcript record
        starts, or ``None`` for legacy line-cursor reads.
    :param agent_name: Agent/model name attached to ``slash_command``
        items so the web UI can attribute the invocation.
    :param current_response_id: Response id for the active assistant
        turn; tool results keep this id.
    :returns: Updated active response id and parsed user/tool-result
        items.
    """
    message = entry["message"]
    content = message.get("content") if isinstance(message, dict) else None
    return_id = _subagent_handback_id(entry.get("origin"))
    notification_texts = (
        [content]
        if isinstance(content, str)
        else [
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        if isinstance(content, list)
        else []
    )
    # Keep hidden completion provenance so the parent can link the returned child.
    if (
        entry.get("isMeta") is True
        and return_id is None
        and not any(_is_task_completion_text(text) for text in notification_texts)
    ):
        return current_response_id, []
    source_key = _transcript_source_key(entry, line_number, record_offset)
    fallback_response_id = _response_id_from_source(source_key)

    # ``isCompactSummary: true`` is the continuation-summary user record
    # Claude writes right after it compacts its own context. It is the
    # reliable, always-present compaction signal (the post-compaction
    # ``SessionStart source=compact`` hook that normally persists the
    # boundary is flaky and sometimes never fires). Surface it as a
    # single flagged ``message`` item carrying the summary text so the
    # forwarder can persist a durable compaction boundary instead of
    # rendering the summary verbatim as a user bubble. Only the flag and
    # text matter downstream — skip the slash/terminal/scaffolding
    # detection the ordinary user path runs.
    if entry.get("isCompactSummary") is True:
        summary_text = content if isinstance(content, str) else _summary_text_from_blocks(content)
        return (
            current_response_id,
            [
                ClaudeTranscriptItem(
                    source_id=_source_id(source_key, 0, "compact_summary"),
                    item_type="message",
                    data={
                        "role": "user",
                        "content": [{"type": "input_text", "text": summary_text}],
                    },
                    response_id=fallback_response_id,
                    is_compact_summary=True,
                )
            ],
        )

    items: list[ClaudeTranscriptItem] = []

    if isinstance(content, str):
        if not content:
            return current_response_id, []
        if entry.get("isMeta") is True or _is_trusted_agent_notification_text(
            content, origin=entry.get("origin")
        ):
            items.append(
                ClaudeTranscriptItem(
                    source_id=_source_id(source_key, 0, "message"),
                    item_type="message",
                    data={
                        "role": "user",
                        "is_meta": True,
                        "content": [{"type": "input_text", "text": content}],
                    },
                    response_id=fallback_response_id,
                    subagent_return_id=return_id,
                )
            )
            return (
                None
                if content.lstrip().startswith("<task-notification>")
                else current_response_id,
                items,
            )
        if _is_system_reminder_text(content, origin=entry.get("origin")):
            return current_response_id, []
        stripped = content.lstrip()
        if _is_slash_command_echo(content):
            # Drop unparseable markup rather than letting it fall through
            # to the user-bubble path — that rendered the markup verbatim
            # in the original bug.
            item = _slash_command_item_from_echo(
                content,
                source_key=source_key,
                agent_name=agent_name,
                response_id=fallback_response_id,
            )
            if item is None:
                return current_response_id, []
            # Slash command opens a new logical turn; subsequent
            # assistant text must inherit this id so it clusters with
            # the indicator, not the prior bubble.
            return fallback_response_id, [item]
        # Legacy ``!cmd`` records start with ``<bash-*>`` (newer builds use top-level
        # ``local_command``) and get their own transcript group, not the prior response id.
        # A prompt that merely quotes the markup (a pasted log) stays the person's message.
        if stripped.startswith("<bash-"):
            terminal_response_id = (
                fallback_response_id
                if _BASH_INPUT_RE.search(content) is not None
                else current_response_id or fallback_response_id
            )
            terminal_items = _terminal_command_items_from_content(
                content,
                source_key=source_key,
                response_id=terminal_response_id,
            )
            if terminal_items:
                return terminal_response_id, terminal_items
        # Other CLI-scaffolding records (stdout/stderr from /effort, etc.)
        # arrive as standalone ``role=user`` records and must drop instead
        # of leaking as user bubbles.
        if any(stripped.startswith(m) for m in _CLI_SCAFFOLDING_MARKERS):
            return current_response_id, []
        items.append(
            ClaudeTranscriptItem(
                source_id=_source_id(source_key, 0, "message"),
                item_type="message",
                data={
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": _unwrap_pasted_content_markers(content)}
                    ],
                },
                response_id=fallback_response_id,
                agent_message_candidate=_is_agent_notification_text(
                    _unwrap_pasted_content_markers(content)
                ),
            )
        )
        return None, items

    if not isinstance(content, list):
        return current_response_id, []

    user_blocks: list[_JsonObject] = []
    saw_user_text = False
    item_index = 0
    for block in content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if not isinstance(text, str) or not text:
                continue
            if entry.get("isMeta") is True or _is_trusted_agent_notification_text(
                text, origin=entry.get("origin")
            ):
                items.append(
                    ClaudeTranscriptItem(
                        source_id=_source_id(source_key, item_index, "message"),
                        item_type="message",
                        data={
                            "role": "user",
                            "is_meta": True,
                            "content": [{"type": "input_text", "text": text}],
                        },
                        response_id=fallback_response_id,
                        subagent_return_id=return_id,
                    )
                )
                item_index += 1
                saw_user_text = saw_user_text or text.lstrip().startswith("<task-notification>")
                continue
            # Claude may emit CLI scaffolding as text blocks; never render it
            # as user input when the transcript shape changes.
            stripped = text.lstrip()
            if (
                "<command-name>" in stripped
                or any(stripped.startswith(m) for m in _CLI_SCAFFOLDING_MARKERS)
                or _is_system_reminder_text(text, origin=entry.get("origin"))
            ):
                continue
            user_blocks.append(
                {"type": "input_text", "text": _unwrap_pasted_content_markers(text)}
            )
            saw_user_text = True
            continue
        if block_type != "tool_result":
            continue
        call_id = block.get("tool_use_id")
        if not isinstance(call_id, str) or not call_id:
            continue
        response_id = current_response_id or _response_id_from_source(
            _parent_or_record_source_key(entry, line_number, record_offset)
        )
        items.append(
            ClaudeTranscriptItem(
                source_id=_source_id(source_key, item_index, "function_call_output"),
                item_type="function_call_output",
                data={
                    "call_id": call_id,
                    "output": _tool_result_output(entry, block),
                },
                response_id=response_id,
                subagent_return_id=_completed_subagent_tool_id(entry),
            )
        )
        item_index += 1

    if user_blocks:
        items.insert(
            0,
            ClaudeTranscriptItem(
                source_id=_source_id(source_key, item_index, "message"),
                item_type="message",
                data={
                    "role": "user",
                    "content": user_blocks,
                },
                response_id=fallback_response_id,
                agent_message_candidate=all(
                    isinstance(text := block.get("text"), str)
                    and _is_agent_notification_text(text)
                    for block in user_blocks
                ),
            ),
        )
    return (None if saw_user_text else current_response_id), items


def _assistant_transcript_items_from_entry(
    entry: _JsonObject,
    *,
    line_number: int,
    record_offset: int | None,
    agent_name: str,
    current_response_id: str | None,
    settled_response_id: str | None = None,
) -> tuple[str | None, list[ClaudeTranscriptItem]]:
    """
    Parse a Claude ``role=assistant`` transcript entry.

    :param entry: Decoded Claude transcript record.
    :param line_number: One-based transcript line number.
    :param record_offset: Byte offset where the transcript record
        starts, or ``None`` for legacy line-cursor reads.
    :param agent_name: Agent/model name for assistant/tool items.
    :param current_response_id: Response id for the active Claude
        assistant turn.
    :param settled_response_id: Response id of a turn whose terminal
        ``Stop`` edge has already been forwarded. Assistant output that
        would inherit it proves a scheduled/automatic prompt (cron
        firing, wakeup) started a NEW turn — those re-invocations write
        no user transcript entry, so without this the resumed output
        extends the finished turn forever. Such output gets a fresh
        response id plus a leading wake marker item.
    :returns: Updated active response id and parsed assistant/tool
        items.
    """
    message = entry["message"]
    if _is_no_response_placeholder(message):
        return current_response_id, []
    content = message.get("content") if isinstance(message, dict) else None
    source_key = _transcript_source_key(entry, line_number, record_offset)
    waking = current_response_id is not None and current_response_id == settled_response_id
    response_id = (
        _response_id_from_source(source_key)
        if waking
        else current_response_id or _response_id_from_source(source_key)
    )
    items: list[ClaudeTranscriptItem] = []
    is_api_error = _is_api_error_entry(entry)

    if isinstance(content, str):
        if content:
            items.append(
                _assistant_message_item(
                    source_key=source_key,
                    item_index=0,
                    agent_name=agent_name,
                    response_id=response_id,
                    text=content,
                    is_api_error=is_api_error,
                    failure_context=(
                        claude_failure_context(entry, error_text=content) if is_api_error else None
                    ),
                )
            )
        if waking:
            # Consume the wake only when the entry produced output — an
            # empty entry must not burn the fresh id on nothing.
            if not items:
                return current_response_id, items
            items.insert(0, _scheduled_wake_marker_item(source_key, response_id))
        return response_id, items

    if not isinstance(content, list):
        return current_response_id, []

    for item_index, block in enumerate(content):
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                items.append(
                    _assistant_message_item(
                        source_key=source_key,
                        item_index=item_index,
                        agent_name=agent_name,
                        response_id=response_id,
                        text=text,
                        is_api_error=is_api_error,
                        failure_context=(
                            claude_failure_context(entry, error_text=text)
                            if is_api_error
                            else None
                        ),
                    )
                )
            continue
        if block_type == "thinking":
            # Mirror the thought as a reasoning item so the chat offers the
            # same expandable reasoning context the TUI renders. Redacted
            # thinking carries no readable text anywhere, so it stays dropped.
            thinking = block.get("thinking")
            if isinstance(thinking, str) and thinking.strip():
                items.append(
                    ClaudeTranscriptItem(
                        source_id=_source_id(source_key, item_index, "reasoning"),
                        item_type="reasoning",
                        data={
                            "agent": agent_name,
                            "summary": [],
                            "content": [{"type": "reasoning_text", "text": thinking}],
                        },
                        response_id=response_id,
                    )
                )
            continue
        if block_type == "tool_use":
            tool_id = block.get("id")
            name = block.get("name")
            if not isinstance(tool_id, str) or not tool_id:
                continue
            if not isinstance(name, str) or not name:
                continue
            arguments = block.get("input")
            if not isinstance(arguments, dict):
                arguments = {}
            items.append(
                ClaudeTranscriptItem(
                    source_id=_source_id(source_key, item_index, "function_call"),
                    item_type="function_call",
                    data={
                        "agent": agent_name,
                        "name": name,
                        "arguments": json.dumps(arguments, separators=(",", ":")),
                        "call_id": tool_id,
                    },
                    response_id=response_id,
                )
            )
    if waking and items:
        items.insert(0, _scheduled_wake_marker_item(source_key, response_id))
    return response_id if items else current_response_id, items


_SCHEDULED_WAKE_MARKER_TEXT = "[System: scheduled prompt fired]"


def _scheduled_wake_marker_item(source_key: str, response_id: str) -> ClaudeTranscriptItem:
    """
    Build the turn-boundary marker for a scheduled/automatic wake.

    A plain (non-meta) user item on purpose: the web classifies
    ``[System: ...]`` text as a muted system row and splits assistant
    bubbles on it, giving each wake its own turn and "Worked for" fold.

    :param source_key: Source key of the waking assistant entry.
    :param response_id: Fresh response id minted for the new turn.
    :returns: The marker conversation item.
    """
    return ClaudeTranscriptItem(
        source_id=_source_id(source_key, 0, "scheduled_wake"),
        item_type="message",
        data={
            "role": "user",
            "content": [{"type": "input_text", "text": _SCHEDULED_WAKE_MARKER_TEXT}],
        },
        response_id=response_id,
    )


_CONTEXT_OVERFLOW_RE = re.compile(
    r"^prompt is too long",
    re.IGNORECASE,
)

_CONTEXT_OVERFLOW_REPLACEMENT = (
    "Context limit reached — the conversation has grown too long for "
    "the model’s context window. Use /compact to summarize and free up "
    "space, or /clear to start a new conversation."
)

# Claude Code's record for a response that ended with stop_reason "max_tokens";
# its remedy (CLAUDE_CODE_MAX_OUTPUT_TOKENS on the CLI process) is a dead end in
# the web chat. Loose on count, apostrophe and prefix so a CLI wording bump matches.
_OUTPUT_TOKEN_LIMIT_RE = re.compile(
    r"^(?:API Error: )?Claude['’]s response exceeded the [\d,]+ output token maximum\.",
    re.IGNORECASE,
)

# ``classify_native_turn_error`` keys on "exceeded the model’s maximum output length";
# keep that phrase if the wording changes.
_OUTPUT_TOKEN_LIMIT_REPLACEMENT = (
    "Output limit reached — the response exceeded the model’s maximum "
    "output length and was cut off. Ask for a shorter answer, or break "
    "the request into smaller pieces and continue step by step."
)

# Claude Code points its auth failures at ``/login`` — a dead end in the
# web chat, where ``/login`` is a dropped command: it is escaped into
# plain text and answered by the same expired session with the same
# line. These records get guidance APPENDED sending the user to
# ``omni setup`` on the host, which does re-authenticate — or, on a
# managed sandbox that cannot run it, to a new session.
#
# The strings are hardcoded constants in the CLI binary (read out of
# @anthropic-ai/claude-code 2.1.212), and there is more than one shape:
#
#     "Login expired · Please run /login"
#     "OAuth token revoked · Please run /login"
#     "...organization has disabled API key authentication · Run /login
#      to sign in with your claude.ai account"
#
# so the instruction is not always the trailing clause and is not always
# spelled "Please run". Rather than edit inside a sentence whose shape
# the next CLI release may change, the guidance is appended below the
# CLI's own text. Appending, not replacing: some variants carry a
# remedy beyond re-auth ("If CLAUDE_CODE_OAUTH_TOKEN is set, unset it
# or re-mint it ... then /logout and /login.", "Credit balance too low
# · Run /login to switch accounts") and wholesale replacement would
# delete the only instruction that fixes them, stranding the user with
# advice for a different problem.
#
# Matching the bare token anywhere in the message is only safe because
# it is paired with :func:`_is_api_error_entry`: a flagged record is not
# model output, so there is no prose to mislabel. An UNFLAGGED record is
# never touched, however much it looks like the error — appending
# remedy text to a real model turn that merely mentions /login would
# misdirect the user, which is worse than leaving the CLI's line alone.
#
# The lookbehind keeps paths and URLs out (``a/login``, ``//login``,
# ``https://host/login``); ``\b`` keeps ``/loginfoo`` out while still
# matching ``/login.`` and ``/login,``. A token-initial ``/login/...``
# still matches — acceptable, because only flagged CLI-authored
# constants ever reach this check.
#
# ``/logout`` is deliberately NOT matched. The CLI has auth errors that
# name it alone — "· unset it or /logout to clear the saved key",
# "Unset the ANTHROPIC_API_KEY environment variable, or claude /logout
# then say ...", "This background session shares credentials with other
# sessions; /logout here has no effect." Those describe a DIFFERENT
# failure (an env var or another session overriding the credential)
# whose remedy is unsetting that variable — something ``omni setup``
# does not do, so pointing at it there would only add noise. The one
# shape worth catching, "...then /logout and /login.", already matches
# on its ``/login``.
_LOGIN_COMMAND_RE = re.compile(r"(?<![\w/])/login\b")

_LOGIN_GUIDANCE = (
    "`/login` is not available from the Omnigent web chat — run "
    "`omni setup` on the host to sign in again."
)
# Shared with the executor's /login short-circuit so the two surfaces cannot
# drift apart; a new session is the only self-service step on a managed sandbox.
MANAGED_SANDBOX_SIGN_IN_REMEDY = (
    "This sandbox received its sign-in credentials at launch. Start a new "
    "session; if sign-in still fails, ask the sandbox administrator to refresh "
    "its credentials."
)
_LOGIN_GUIDANCE_MANAGED_SANDBOX = (
    "`/login` is not available from the Omnigent web chat. " + MANAGED_SANDBOX_SIGN_IN_REMEDY
)
_MODEL_ENDPOINT_DISABLED_GUIDANCE = (
    "This model endpoint is disabled because its configured rate limit is 0. "
    "Ask the endpoint administrator to enable it."
)


def _login_guidance() -> str:
    """Return the ``/login`` remedy the user can perform where the session runs."""
    return _LOGIN_GUIDANCE_MANAGED_SANDBOX if in_managed_sandbox() else _LOGIN_GUIDANCE


def _is_api_error_entry(entry: _JsonObject) -> bool:
    """
    Return whether Claude Code flagged this record as its own API error.

    ``isApiErrorMessage`` is the CLI's marker for a record it synthesized
    itself rather than received from the model — an expired login never
    reaches the API, so there is no model turn behind the text. The CLI
    writes the flag beside ``message`` (``{"type": "assistant",
    "isApiErrorMessage": true, "message": {...}}``) and reads it back
    from both there and from inside ``message``, so both are accepted.

    A flagged record cannot be model prose, which is what makes matching
    the bare ``/login`` token anywhere in it safe.

    :param entry: Decoded Claude transcript record.
    :returns: ``True`` when the record is a CLI-authored error.
    """
    if entry.get("isApiErrorMessage") is True:
        return True
    message = entry.get("message")
    return isinstance(message, dict) and message.get("isApiErrorMessage") is True


_NO_RESPONSE_PLACEHOLDER_TEXT = "No response requested."


def _is_no_response_placeholder(message: object) -> bool:
    """
    Return whether an assistant message is Claude Code's no-reply placeholder.

    The CLI writes it when it resumes an interrupted turn or a rate limit ends
    a turn without a message, and never renders it; this mirrors its own check.

    :param message: The transcript record's ``message`` value.
    :returns: ``True`` for the synthetic ``No response requested.`` message.
    """
    if not isinstance(message, dict) or message.get("model") != "<synthetic>":
        return False
    content = message.get("content")
    if isinstance(content, list) and len(content) == 1 and isinstance(content[0], dict):
        content = content[0].get("text") if content[0].get("type") == "text" else None
    return content == _NO_RESPONSE_PLACEHOLDER_TEXT


def _assistant_message_item(
    *,
    source_key: str,
    item_index: int,
    agent_name: str,
    response_id: str,
    text: str,
    is_api_error: bool = False,
    failure_context: FailureContext | None = None,
) -> ClaudeTranscriptItem:
    """
    Build an assistant message item from one Claude text block.

    :param source_key: Base transcript record key.
    :param item_index: Content block index inside the record.
    :param agent_name: Agent/model name for the assistant message.
    :param response_id: Response id grouping the Claude turn.
    :param text: Assistant text block.
    :param is_api_error: Whether Claude Code flagged the record as its
        own API error (see :func:`_is_api_error_entry`). Gates the
        output-limit rewrite and appended guidance, which are safe only
        on CLI-authored text.
    :param failure_context: Original error fields before display-text rewriting.
    :returns: Parsed transcript item.
    """
    return ClaudeTranscriptItem(
        source_id=_source_id(source_key, item_index, "message"),
        item_type="message",
        data={
            "role": "assistant",
            "agent": agent_name,
            "content": [
                {"type": "output_text", "text": _display_text(text, is_api_error=is_api_error)}
            ],
        },
        response_id=response_id,
        failure_context=failure_context,
    )


def _display_text(text: str, *, is_api_error: bool) -> str:
    """
    Rewrite Claude text whose own remedy is a dead end in the web chat.

    :param text: Assistant or CLI error text, e.g. ``"Prompt is too long"``.
    :param is_api_error: Whether Claude Code authored the text as its own
        error; gates the output-limit rewrite and appended guidance.
    :returns: The text to show, e.g. the context-overflow guidance.
    """
    stripped = text.strip()
    if _CONTEXT_OVERFLOW_RE.match(stripped):
        return _CONTEXT_OVERFLOW_REPLACEMENT
    if is_api_error and _OUTPUT_TOKEN_LIMIT_RE.match(stripped):
        return _OUTPUT_TOKEN_LIMIT_REPLACEMENT
    if is_api_error:
        from omnigent.runner.launch_failure import is_model_endpoint_disabled_error

        if is_model_endpoint_disabled_error(stripped):
            return f"{text.rstrip()}\n\n{_MODEL_ENDPOINT_DISABLED_GUIDANCE}"
    if is_api_error and _LOGIN_COMMAND_RE.search(stripped):
        return f"{text.rstrip()}\n\n{_login_guidance()}"
    return text


def program_status_turn_error(text: str) -> tuple[str, str]:
    """
    Name the error code and display text for an error Claude reported itself.

    Claude Code refuses a turn whose context is already full before calling
    the model: it ends the turn with "Prompt is too long" in its terminal
    status and fires no ``StopFailure`` hook, so that status is the only
    record of the cause. The text gets the same rewrite as a ``StopFailure``
    message, and recognized endpoint denials and overflows get specific codes
    for the failure card.

    :param text: Claude's error text, e.g. ``"Prompt is too long"``.
    :returns: ``(code, message)``, e.g. ``("context_length_exceeded",
        "Context limit reached — ...")``; unrecognized errors keep
        ``"native_turn_error"``.
    """
    if _CONTEXT_OVERFLOW_RE.match(text.strip()):
        return "context_length_exceeded", _CONTEXT_OVERFLOW_REPLACEMENT
    from omnigent.runner.launch_failure import is_model_endpoint_disabled_error

    code = (
        "model_endpoint_disabled"
        if is_model_endpoint_disabled_error(text)
        else "native_turn_error"
    )
    return code, _display_text(text, is_api_error=True)


def _stripped_image_placeholder(source: _JsonObject) -> str:
    """
    Build the placeholder text for a stripped inline image block.

    Names the media type when known and points the agent back at the
    originating tool call, so it can re-read the file to view the image
    again instead of the data being silently lost.

    :param source: The image block's ``source`` dict, e.g.
        ``{"type": "base64", "media_type": "image/png", "data": ...}``.
    :returns: Human/agent-readable placeholder string.
    """
    media_type = source.get("media_type")
    label = f"{media_type} image" if isinstance(media_type, str) and media_type else "image"
    return (
        f"[{label} omitted from history to save context — "
        "re-run the tool call above (e.g. Read the same path) to view it again]"
    )


def _strip_inline_image_data(value: object) -> object:
    """
    Replace base64 image payloads with a lightweight placeholder.

    Walks list/dict tool-result content and rewrites any Anthropic
    ``{"type": "image", "source": {"type": "base64", ...}}`` block to a
    short text block, dropping the base64 ``data``. A single Read of an
    image returns a full-resolution base64 PNG; serialized verbatim it
    costs hundreds of thousands of tokens and is replayed as prompt text
    on every resume, overflowing the context window and wedging
    compaction. The model cannot use raw base64 as text anyway, and the
    placeholder points back at the tool call so the image stays
    recoverable on demand. Non-image content is returned unchanged.

    :param value: Decoded tool-result content (list, dict, or scalar).
    :returns: The same structure with image base64 data removed.
    """
    if isinstance(value, list):
        return [_strip_inline_image_data(item) for item in value]
    if isinstance(value, dict):
        source = value.get("source")
        if value.get("type") == "image" and isinstance(source, dict):
            return {"type": "text", "text": _stripped_image_placeholder(source)}
        return {key: _strip_inline_image_data(val) for key, val in value.items()}
    return value


def _completed_subagent_tool_id(entry: _JsonObject) -> str | None:
    """Read a synchronous Agent result's native identity, excluding launch handles."""
    result = entry.get("toolUseResult")
    if not isinstance(result, dict) or result.get("status") != "completed":
        return None
    agent_id = result.get("agentId")
    return agent_id if isinstance(agent_id, str) and agent_id else None


def _tool_result_output(entry: _JsonObject, block: _JsonObject) -> str:
    """
    Return the UI-facing output string for a Claude tool result.

    Inline base64 image data (e.g. from reading an image file) is
    stripped to a placeholder so the stored output stays small and can
    be replayed on resume without overflowing the context window.

    :param entry: Decoded Claude transcript record containing
        optional ``toolUseResult`` metadata.
    :param block: ``tool_result`` content block from ``message``.
    :returns: String output for a ``function_call_output`` item.
    """
    content = block.get("content")
    if isinstance(content, str):
        return content
    if content is not None:
        return json.dumps(_strip_inline_image_data(content), separators=(",", ":"))
    tool_use_result = entry.get("toolUseResult")
    if isinstance(tool_use_result, str):
        return tool_use_result
    if tool_use_result is not None:
        return json.dumps(_strip_inline_image_data(tool_use_result), separators=(",", ":"))
    return ""


def _transcript_source_key(
    entry: _JsonObject,
    line_number: int,
    record_offset: int | None = None,
) -> str:
    """
    Return the stable key for a Claude transcript record.

    :param entry: Decoded Claude transcript record.
    :param line_number: One-based transcript line number.
    :param record_offset: Byte offset where the transcript record
        starts, or ``None`` when unavailable.
    :returns: Claude UUID/request id, byte-offset fallback, or a
        legacy line-number fallback.
    """
    for key in ("uuid", "requestId"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            return value
    if record_offset is not None:
        return f"byte-{record_offset}"
    return f"line-{line_number}"


def _parent_or_record_source_key(
    entry: _JsonObject,
    line_number: int,
    record_offset: int | None = None,
) -> str:
    """
    Return a parent key for tool results when Claude supplies one.

    :param entry: Decoded Claude transcript record.
    :param line_number: One-based transcript line number.
    :param record_offset: Byte offset where the transcript record
        starts, or ``None`` when unavailable.
    :returns: Parent UUID when present, otherwise the record key.
    """
    parent = entry.get("parentUuid")
    if isinstance(parent, str) and parent:
        return parent
    return _transcript_source_key(entry, line_number, record_offset)


def _response_id_from_source(source: str) -> str:
    """
    Derive a deterministic Omnigent response id from a Claude source key.

    :param source: Claude UUID/request id/line key.
    :returns: String id with the standard ``resp_`` prefix.
    """
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()[:32]
    return f"resp_claude_{digest}"


def _source_id(source_key: str, item_index: int, item_type: str) -> str:
    """
    Build a per-item idempotency key for a transcript-derived item.

    :param source_key: Base Claude record key.
    :param item_index: Content block index inside the record.
    :param item_type: Omnigent item type.
    :returns: Stable source id string.
    """
    return f"{source_key}:{item_index}:{item_type}"


def _summary_text_from_blocks(content: object) -> str:
    """
    Join the text of a compact-summary record's content blocks.

    A Claude ``isCompactSummary`` record usually carries its summary as
    a plain string, but the JSONL format may also ship list-form
    ``[{"type": "text", "text": ...}]`` blocks. This flattens the
    list case to a single string so the compaction summary is preserved
    regardless of shape.

    :param content: The record's ``message.content`` — a string, a list
        of content blocks, or anything else.
    :returns: The concatenated summary text, or ``""`` when no text is
        present.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
    return "\n".join(parts)


def _wait_for_server_info(
    bridge_dir: Path, *, timeout_s: float, cancelled: threading.Event | None = None
) -> _JsonObject:
    """
    Wait for the bridge control endpoint file.

    :param bridge_dir: Bridge directory path.
    :param timeout_s: Seconds to wait, e.g. ``30.0``.
    :param cancelled: Stops polling when the caller no longer needs the endpoint.
    :returns: Parsed server-info JSON object.
    :raises RuntimeError: If the server file never appears.
    """
    deadline = time.monotonic() + timeout_s
    path = bridge_dir / _SERVER_FILE
    while True:
        if cancelled is not None and cancelled.is_set():
            raise RuntimeError("Claude native bridge notification was cancelled")
        payload = _read_json_file(path)
        if (
            isinstance(payload, dict)
            and payload.get("token")
            and (payload.get("socket") or payload.get("url"))
        ):
            return payload
        if time.monotonic() >= deadline:
            break
        if cancelled is None:
            time.sleep(0.05)
        else:
            cancelled.wait(0.05)
    raise ClaudeBridgeNotReady(
        "Claude native bridge is not ready yet. Wait for Claude Code "
        "startup to finish before notifying tool list changes."
    )


def _read_json_file(path: Path) -> _JsonObject:
    """
    Read a JSON object file.

    :param path: JSON file path.
    :returns: Parsed object, or ``{}`` when missing/malformed.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_json_file(path: Path, payload: _JsonObject) -> None:
    """
    Atomically write a JSON object file with owner-only permissions.

    :param path: JSON file path.
    :param payload: JSON-compatible object.
    :returns: None.
    """
    _write_private_file(path, json.dumps(payload, separators=(",", ":")))


def _write_private_file(path: Path, text: str) -> None:
    """Atomically write *text* to *path* with owner-only permissions."""
    _ensure_secure_dir(path.parent)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None:
            with contextlib.suppress(FileNotFoundError):
                tmp_path.unlink()


if __name__ == "__main__":
    main()
