"""Idle reaper for native-harness terminal panes (issue #1349).

Native CLI sessions (``claude-native`` / ``codex-native`` / ``cursor-native`` /
...) run their vendor CLI plus a full MCP fleet inside a persistent tmux pane
held for the whole conversation lifetime. Unlike the SDK harness proxies — which
``HarnessProcessManager._idle_reaper_loop`` reaps after an idle window — these
panes have no idle reaper, so on a shared/multi-conversation runner memory grows
without bound as idle conversations accumulate, independent of how many are
actually active (#1349).

This reaps a single native pane only when it is genuinely unused. "Busy" is the
disjunction of three signals (any one spares the pane):

  * an in-flight runner turn (``has_active_turn``), OR
  * the pane's PTY watcher currently reports ``running`` — i.e. the vendor CLI is
    working autonomously *between* runner turns (native turns clear the runner's
    ``_active_turns`` right after the prompt is pasted, so this is the load-bearing
    signal for a long autonomous turn), OR
  * a human recently drove an attached viewer — a keypress on a tmux client, or
    any event on the web attach bridge. An idle attached viewer alone does not
    count, else a tab left open overnight pins the pane (and its MCP fleet).

A pane idle on all three for longer than the window is reaped, with a **second
busy re-check immediately before teardown** to close the select→reap race. The
tmux client probe is a blocking ``subprocess`` call, so it runs off the event
loop via ``asyncio.to_thread``.

Teardown is **pane-scoped** (``reap`` closes only the one native terminal, not
the conversation's other terminals), leaving the session's primary OSEnv +
server-side transcript intact — the next message re-creates the pane and the
vendor CLI resumes via its own ``--resume``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance

_logger = logging.getLogger(__name__)

# A pane whose window emitted output, or whose viewer took human input, this
# recently counts as busy. tmux's own clocks are evidence independent of the
# harness status pipeline, whose silent stall must not get a live, producing
# terminal reaped. Two reaper scan intervals, so activity between scans re-arms
# the idle clock.
_DEFAULT_PANE_OUTPUT_BUSY_WINDOW_S = 120.0
_BUSY_WINDOW_ENV = "OMNIGENT_TEST_NATIVE_PANE_OUTPUT_BUSY_WINDOW_S"
_REAPER_INTERVAL_ENV = "OMNIGENT_TEST_NATIVE_PANE_REAPER_INTERVAL_S"

# A background shell that outlives its turn emits nothing, so it alone spares the
# pane for at most this long after the pane's other work, as a human wait does
# for the runner: a long build survives, a forgotten server cannot pin the pane.
BACKGROUND_SHELL_PANE_HOLD_S = 24 * 60 * 60.0

# Native CLI panes are keyed (conversation_id, <harness short name>, "main") in
# the terminal registry. These short names match the ``terminal_name`` the
# per-harness ``_auto_create_<harness>_terminal`` paths launch with. This is the
# cheap name pre-filter; the wiring additionally confirms the registry resource
# ROLE is a native harness (so a user terminal that merely shares the name is not
# reaped — see ``create_runner_app``).
#
# "kimi" is deliberately absent: kimi records no resumable chat id, so a reaped
# pane cannot be re-created with its context — the next turn would silently
# start a fresh TUI. Keep kimi panes alive until the session is torn down.
NATIVE_PANE_TERMINAL_NAMES: frozenset[str] = frozenset(
    {
        "claude",
        "codex",
        "copilot",
        "cursor",
        "devin",
        "genie",
        "goose",
        "hermes",
        "kiro",
        "qwen",
        "pi",
        "antigravity",
        "opencode",
    }
)

# Default idle window before an unused native pane is reaped. Mirrors
# ``HarnessProcessManager``'s 1-hour SDK-proxy default for consistency.
_DEFAULT_IDLE_TIMEOUT_S = 60 * 60
_DEFAULT_REAPER_INTERVAL_S = 60.0
_IDLE_TIMEOUT_ENV = "OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S"


def _resolve_positive_seconds_env(env_name: str, default: float) -> float:
    """Read a positive seconds override, or keep *default* when it is unusable."""
    raw = os.environ.get(env_name)
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        _logger.warning("%s=%r is not a number; using default %ss", env_name, raw, default)
        return float(default)
    if not math.isfinite(value) or value <= 0:
        _logger.warning(
            "%s=%r is not a positive finite number; using default %ss", env_name, raw, default
        )
        return float(default)
    return value


def resolve_pane_output_busy_window_s() -> float:
    """Return how recently pane output or input still counts as busy.

    Honors :envvar:`OMNIGENT_TEST_NATIVE_PANE_OUTPUT_BUSY_WINDOW_S` when it is
    a positive finite number. Any other value keeps the 120 s default.
    """
    return _resolve_positive_seconds_env(_BUSY_WINDOW_ENV, _DEFAULT_PANE_OUTPUT_BUSY_WINDOW_S)


def resolve_native_pane_reaper_interval_s() -> float:
    """Return seconds between native-pane reaper scans.

    Honors :envvar:`OMNIGENT_TEST_NATIVE_PANE_REAPER_INTERVAL_S` when it is a
    positive finite number. Any other value keeps the 60 s default.
    """
    return _resolve_positive_seconds_env(_REAPER_INTERVAL_ENV, _DEFAULT_REAPER_INTERVAL_S)


# Resolved once per process so existing imports keep a float. The runner reads
# the environment at startup, which is when a test stack sets the override.
PANE_OUTPUT_BUSY_WINDOW_S = resolve_pane_output_busy_window_s()


class PaneRef(NamedTuple):
    """A live native CLI pane the reaper may reclaim.

    :param conversation_id: AP-allocated conversation id, e.g. ``"conv_abc123"``.
    :param terminal_id: Resource id of the native terminal, e.g.
        ``terminal_resource_id("claude", "main")`` — used for pane-scoped close.
    :param terminal_name: Harness short-name, e.g. ``"claude"``.
    :param socket_path: tmux socket for the attached-client probe.
    :param instance: The terminal the scan listed, so a reap leaves a pane that
        replaced it in the meantime alone. ``None`` when the caller has none.
    :param sub_agent: ``True`` when another session spawned this one, e.g. an
        orchestrator's child. Its idle window is capped at the native default.
    """

    conversation_id: str
    terminal_id: str
    terminal_name: str
    socket_path: Path
    instance: TerminalInstance | None = None
    sub_agent: bool = False


def resolve_native_pane_idle_timeout_s(
    default_timeout_s: float = _DEFAULT_IDLE_TIMEOUT_S,
) -> float:
    """Resolve the native-pane idle window in seconds.

    Honors :envvar:`OMNIGENT_NATIVE_PANE_IDLE_TIMEOUT_S` (``0`` disables pane
    reaping); otherwise the supplied default, normally the runner's configured
    idle timeout. An unparseable or negative value logs a warning and falls
    back to that default rather than failing the runner at boot.
    """
    raw = os.environ.get(_IDLE_TIMEOUT_ENV)
    if not raw:
        return float(default_timeout_s)
    try:
        value = float(raw)
    except ValueError:
        _logger.warning(
            "%s=%r is not a number; using default %ss",
            _IDLE_TIMEOUT_ENV,
            raw,
            default_timeout_s,
        )
        return float(default_timeout_s)
    if value < 0:
        _logger.warning(
            "%s=%r is negative; using default %ss",
            _IDLE_TIMEOUT_ENV,
            raw,
            default_timeout_s,
        )
        return float(default_timeout_s)
    return value


def resolve_sub_agent_pane_idle_timeout_s(session_timeout_s: float) -> float:
    """Resolve a sub-agent's native-pane idle window in seconds.

    Agent-spawned sessions are short-lived, so a positive ``session_timeout_s``
    is capped at the native-pane default; ``<= 0`` still disables reaping.
    """
    if session_timeout_s <= 0:
        return 0.0
    native_default_s = resolve_native_pane_idle_timeout_s()
    if native_default_s <= 0:
        return session_timeout_s
    return min(session_timeout_s, native_default_s)


class NativePaneReaper:
    """Background task that reaps idle, unattended native terminal panes.

    :param list_native_panes: Returns the currently-live native panes (already
        role-confirmed by the caller) as :class:`PaneRef` values.
    :param is_busy: ``async`` predicate — ``True`` if the pane has an in-flight
        turn, is reporting ``running``, or has an attached tmux client. Async so
        the (blocking) tmux probe runs off the event loop.
    :param reap: ``async`` pane-scoped teardown — closes only this one native
        terminal, leaving the session resumable.
    :param idle_timeout_s: Idle window before reaping. ``None`` resolves the env
        knob; ``<= 0`` disables reaping. Sub-agent panes use
        :func:`resolve_sub_agent_pane_idle_timeout_s` of this value.
    :param reaper_interval_s: Seconds between scans.
    """

    def __init__(
        self,
        *,
        list_native_panes: Callable[[], list[PaneRef]],
        is_busy: Callable[[PaneRef], Awaitable[bool]],
        reap: Callable[[PaneRef], Awaitable[None]],
        idle_timeout_s: float | None = None,
        reaper_interval_s: float | None = None,
    ) -> None:
        self._list_native_panes = list_native_panes
        self._is_busy = is_busy
        self._reap = reap
        self._idle_timeout_s = (
            idle_timeout_s if idle_timeout_s is not None else resolve_native_pane_idle_timeout_s()
        )
        self._sub_agent_idle_timeout_s = resolve_sub_agent_pane_idle_timeout_s(
            self._idle_timeout_s
        )
        self._reaper_interval_s = (
            reaper_interval_s
            if reaper_interval_s is not None
            else resolve_native_pane_reaper_interval_s()
        )
        # conversation_id -> monotonic time it was last observed busy.
        self._last_busy_at: dict[str, float] = {}
        self._task: asyncio.Task[None] | None = None
        self._started = False

    async def start(self) -> None:
        """Spawn the reaper loop (idempotent)."""
        if self._started:
            return
        self._started = True
        self._task = asyncio.create_task(self._reap_loop(), name="native-pane-idle-reaper")
        _logger.info(
            "native pane reaper started (idle_timeout=%ss, sub_agent_idle_timeout=%ss, "
            "interval=%ss%s)",
            self._idle_timeout_s,
            self._sub_agent_idle_timeout_s,
            self._reaper_interval_s,
            "; DISABLED" if self._idle_timeout_s <= 0 else "",
        )

    def _pane_idle_timeout_s(self, pane: PaneRef) -> float:
        return self._sub_agent_idle_timeout_s if pane.sub_agent else self._idle_timeout_s

    async def shutdown(self) -> None:
        """Cancel the reaper loop."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self._started = False

    def _classify(self, now: float, panes: list[PaneRef], busy_convs: set[str]) -> list[PaneRef]:
        """Pure idle-clock decision: which panes are reapable right now.

        Given the set of conversation ids observed busy this scan, maintain the
        per-conversation idle clock and return the panes idle for at least their
        idle window. A busy pane re-arms its clock; a newly-observed idle
        pane gets one full window of grace before it is eligible. No I/O, so it is
        unit-testable with an injected ``now`` and ``busy_convs``.
        """
        live: set[str] = set()
        reapable: list[PaneRef] = []
        for pane in panes:
            conv = pane.conversation_id
            live.add(conv)
            if conv in busy_convs:
                self._last_busy_at[conv] = now
                continue
            last = self._last_busy_at.get(conv)
            if last is None:
                self._last_busy_at[conv] = now
                continue
            if now - last >= self._pane_idle_timeout_s(pane):
                reapable.append(pane)
        # Forget conversations whose pane is gone so the clock map can't grow.
        for gone in self._last_busy_at.keys() - live:
            del self._last_busy_at[gone]
        return reapable

    async def _reap_loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self._reaper_interval_s)
            except asyncio.CancelledError:
                return
            # ``<= 0`` disables reaping entirely (mirrors the SDK reaper guard).
            if self._idle_timeout_s <= 0:
                continue
            try:
                await self._scan_once()
            except Exception:  # never let a scan error kill the loop
                _logger.exception("native pane reaper: scan failed")

    async def _scan_once(self) -> None:
        panes = self._list_native_panes()
        now = time.monotonic()
        busy_convs = {p.conversation_id for p in panes if await self._is_busy(p)}
        for pane in self._classify(now, panes, busy_convs):
            # Re-check immediately before teardown: selection happened above with
            # possibly-stale signals, and a turn / client / autonomous run may
            # have started since (the select→reap race). Re-arm and skip if so.
            if await self._is_busy(pane):
                self._last_busy_at[pane.conversation_id] = time.monotonic()
                continue
            _logger.info(
                "reaping idle native pane for conversation %s (%s; idle > %.0fs)",
                pane.conversation_id,
                pane.terminal_name,
                self._pane_idle_timeout_s(pane),
            )
            # Drop the clock entry up front: a reap failure then re-arms the grace
            # window next scan instead of permanently skipping the conversation.
            self._last_busy_at.pop(pane.conversation_id, None)
            try:
                await self._reap(pane)
            except Exception:
                _logger.exception(
                    "native pane reaper: reap failed for conversation %s", pane.conversation_id
                )
